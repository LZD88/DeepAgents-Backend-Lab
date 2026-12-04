"""OpenSandbox sandbox backend implementation."""

from contextlib import closing
from dataclasses import dataclass
from datetime import timedelta
import asyncio
import base64
import inspect
import json
import os
from pathlib import PurePosixPath
import re
import shlex
from uuid import uuid4

from deepagents import create_deep_agent
from langchain.chat_models import init_chat_model
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from opensandbox import SandboxSync

from deepagents.backends.protocol import (
    ExecuteResponse,
    FileDownloadResponse,
    FileUploadResponse,
    LsResult, ReadResult, GrepResult, GlobResult, WriteResult, EditResult,
)
from deepagents.backends.utils import compile_grep_include_glob, InvalidGlobPatternError
from wcmatch import glob as wcglob
import sandbox_file_helper
from deepagents.backends.sandbox import BaseSandbox, ASYNC_GREP_TIMEOUT, ASYNC_GLOB_TIMEOUT
from opensandbox.config import ConnectionConfigSync
from opensandbox.models import NetworkPolicy, NetworkRule, WriteEntry
from opensandbox.models.execd import RunCommandOpts

from langchain_core.tools import tool
from file_transfer import TransferDenied
from sandbox_config import SandboxSettings, owned_sandbox, transfer_policy

@dataclass
class VersionedReadResult(ReadResult):
    file_version: str | None = None


class OpenSandboxBackend(BaseSandbox):
    """OpenSandbox implementation conforming to SandboxBackendProtocol.

    File operations use a trusted bounded JSON helper. Ordinary shell command
    logs keep their independent truncation semantics.
    """

    def __init__(
        self,
        *,
        sandbox: SandboxSync,
        timeout: int = 120,
        max_output_bytes: int = 65536,
        max_file_bytes: int = 5 * 1024 * 1024,
    ) -> None:
        """Wrap an existing OpenSandbox sandbox.

        Args:
            sandbox: Existing OpenSandbox synchronous sandbox instance.
            timeout: Default command timeout in seconds used when execute()
                is called without an explicit timeout.
        """
        self._sandbox = sandbox
        if not 1 <= timeout <= 1800 or not 256 <= max_output_bytes <= 1048576 or not 1 <= max_file_bytes <= 100 * 1024 * 1024:
            raise ValueError('backend resource limits are outside their allowed ranges')
        self._default_timeout = timeout
        self._max_output_bytes = max_output_bytes
        self._max_file_bytes = max_file_bytes

    @property
    def id(self) -> str:
        """Return the OpenSandbox sandbox id."""
        return self._sandbox.id

    # ------------------------------------------------------------------
    # Primitive 1: execute
    # ------------------------------------------------------------------

    def execute(
        self,
        command: str,
        *,
        timeout: int | None = None,
    ) -> ExecuteResponse:
        """Execute a shell command inside the sandbox.

        Args:
            command: Shell command string to execute.
            timeout: Maximum time in seconds to wait for completion.
                If None, uses the backend's default timeout.
                Must be between 1 and 1800 seconds; unlimited waits are refused.

        Returns:
            ExecuteResponse with combined stdout/stderr output and exit code.
        """
        effective_timeout = (
            timeout if timeout is not None else self._default_timeout
        )
        if not isinstance(effective_timeout, int) or isinstance(effective_timeout, bool) or not 1 <= effective_timeout <= 1800:
            return ExecuteResponse(output='Command timeout must be between 1 and 1800 seconds', exit_code=1, truncated=False)
        return self._execute(command, timeout=effective_timeout)

    def _execute(
        self,
        command: str,
        *,
        timeout: int,
    ) -> ExecuteResponse:
        """Run a command and wait for it to complete.

        OpenSandbox's synchronous ``commands.run`` blocks until a foreground
        command finishes and returns an ``Execution`` with ``exit_code`` set.
        The finite timeout is enforced server-side.
        """
        opts = RunCommandOpts(timeout=timedelta(seconds=timeout))

        try:
            execution = self._sandbox.commands.run(command, opts=opts)
        except Exception as exc:
            return ExecuteResponse(
                output=f"Command execution failed: {type(exc).__name__}",
                exit_code=1,
                truncated=False,
            )

        return self._build_execute_response(execution, self._max_output_bytes)

    @staticmethod
    def _build_execute_response(execution, max_bytes=65536) -> ExecuteResponse:
        """Convert an OpenSandbox execution result to ExecuteResponse."""
        output = bytearray()
        truncated = False
        logs = execution.logs
        for channel in ('stdout', 'stderr'):
            for entry in getattr(logs, channel, None) or []:
                text = str(entry.text)
                # Bound conversion as well as the returned text.
                remaining = max_bytes - len(output)
                encoded = text[:remaining + 1].encode('utf-8')
                output.extend(encoded[:remaining])
                if len(encoded) > remaining:
                    truncated = True
                    break
            if truncated:
                break
        exit_code = execution.exit_code
        if exit_code is None:
            exit_code = 1
            suffix = b'\nCommand completion status is unknown.'
            remaining = max_bytes - len(output)
            output.extend(suffix[:remaining])
            truncated = truncated or len(suffix) > remaining
        return ExecuteResponse(output=bytes(output).decode('utf-8', errors='ignore'), exit_code=exit_code, truncated=truncated)

    @staticmethod
    def _valid_path(path):
        return (isinstance(path, str) and path.startswith('/') and '\\' not in path and '\x00' not in path
                and '..' not in PurePosixPath(path).parts)

    def _file_operation(self, operation, path, result_type, **arguments):
        if not self._valid_path(path):
            return result_type(error='Invalid absolute file path.')
        request = {'operation': operation, 'path': path, 'budget': self._max_output_bytes,
                   'file_limit': self._max_file_bytes, **arguments}
        request_bytes = json.dumps(request, ensure_ascii=False).encode('utf-8')
        if len(request_bytes) > 32768:
            return result_type(error='File helper request exceeds 32 KiB; narrow the pattern or replacement.')
        encoded = base64.b64encode(request_bytes).decode()
        encoded_path = base64.b64encode(path.encode()).decode()
        # Only base64 data enters the shell; source is a checked-in trusted
        # helper and no model-provided string is evaluated as Python or shell.
        source = (inspect.getsource(sandbox_file_helper) +
                  "\nrequest=json.loads(base64.b64decode('" + encoded + "'))\n" +
                  "request['path']=base64.b64decode('" + encoded_path + "').decode('utf-8')\nrun(request)")
        command = 'python3 -c ' + shlex.quote(source)
        response = self._execute(command, timeout=self._default_timeout)
        if response.truncated or response.exit_code != 0:
            suffix = ' Edit outcome is unknown; inspect the file before retrying.' if operation == 'edit' else ''
            return result_type(error='File protocol transport failed or was truncated.' + suffix)
        try:
            envelope = json.loads(response.output)
            if envelope.get('version') != 1 or not isinstance(envelope.get('result'), dict):
                raise ValueError('invalid envelope')
            return result_type(**envelope['result'])
        except (ValueError, TypeError, AttributeError):
            suffix = ' Edit outcome is unknown; inspect the file before retrying.' if operation == 'edit' else ''
            return result_type(error='Invalid or incomplete file protocol response.' + suffix)

    @staticmethod
    def _glob_arguments(pattern):
        if pattern is None:
            return {'include': None}
        compile_grep_include_glob(pattern)  # shared validation and syntax
        include, _ = wcglob.translate(pattern.lstrip('/'), flags=wcglob.BRACE | wcglob.GLOBSTAR)
        return {'include': include, 'basename': '/' not in pattern}

    def ls(self, path: str) -> LsResult:
        return self._file_operation('ls', path, LsResult)

    def read(
        self, file_path: str, offset: int = 0, limit: int = 2000, *, expected_version: str | None = None,
    ) -> VersionedReadResult:
        if not isinstance(offset, int) or not isinstance(limit, int):
            return VersionedReadResult(error='Read offset and limit must be integers.')
        if expected_version is not None and (
            not isinstance(expected_version, str) or re.fullmatch(r'[0-9a-f]{64}', expected_version) is None
        ):
            return VersionedReadResult(error='Invalid file version; pass the version from the previous page.')
        return self._file_operation(
            'read', file_path, VersionedReadResult, offset=offset, limit=limit, expected_version=expected_version,
        )

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        try:
            arguments = self._glob_arguments(pattern)
        except InvalidGlobPatternError as error:
            return GlobResult(error=str(error)[:160])
        return self._file_operation('glob', path or '/', GlobResult, **arguments)

    def grep(self, pattern: str, path: str | None = None, glob: str | None = None,
             *, max_count: int | None = None) -> GrepResult:
        try:
            arguments = self._glob_arguments(glob)
        except InvalidGlobPatternError as error:
            return GrepResult(error=str(error)[:160])
        if not isinstance(pattern, str) or (max_count is not None and
                (not isinstance(max_count, int) or isinstance(max_count, bool) or max_count < 0)):
            return GrepResult(error='Search requires text and a nonnegative integer max_count.')
        if len(pattern.encode('utf-8')) > self._max_file_bytes:
            return GrepResult(error='Search pattern exceeds file byte limit.')
        return self._file_operation('grep', path or '/', GrepResult,
                                    pattern=pattern, max_count=max_count, **arguments)

    def write(self, file_path: str, content: str) -> WriteResult:
        if not self._valid_path(file_path):
            return WriteResult(error='Invalid absolute file path.')
        if not isinstance(content, str) or len(content.encode('utf-8')) > self._max_file_bytes:
            return WriteResult(error='File exceeds file byte limit.')
        if len(json.dumps({'path': file_path}, ensure_ascii=False).encode('utf-8')) + 64 > self._max_output_bytes:
            return WriteResult(error='Write acknowledgement exceeds response limit; file was not written.')
        preflight = self._file_operation('mkdir', file_path, WriteResult)
        if preflight.error:
            return preflight
        response = self.upload_files([(file_path, content.encode('utf-8'))])[0]
        if response.error:
            return WriteResult(error='Write transport failed; inspect the file before retrying: ' + str(response.error))
        return WriteResult(path=file_path)

    def edit(self, file_path: str, old_string: str, new_string: str,
             replace_all: bool = False) -> EditResult:
        if not isinstance(old_string, str) or not isinstance(new_string, str):
            return EditResult(error='Edit strings must be text.')
        if len(old_string.encode('utf-8')) + len(new_string.encode('utf-8')) > self._max_file_bytes:
            return EditResult(error='Edit payload exceeds file byte limit.')
        return self._file_operation('edit', file_path, EditResult,
                                    old=old_string, new=new_string, replace_all=replace_all)

    async def _async_file(self, method, result_type, *args, timeout=None, mutation=False, **kwargs):
        try:
            return await asyncio.wait_for(asyncio.to_thread(method, *args, **kwargs),
                                          timeout=timeout or self._default_timeout + 5)
        except TimeoutError:
            suffix = ' Mutation outcome is unknown; inspect the file before retrying.' if mutation else ''
            return result_type(error='File operation timed out.' + suffix)

    # BaseSandbox async methods build their own shell helpers rather than
    # calling sync overrides, so they must explicitly share this protocol.
    async def als(self, path: str) -> LsResult:
        return await self._async_file(self.ls, LsResult, path)

    async def aread(
        self, file_path: str, offset: int = 0, limit: int = 2000, *, expected_version: str | None = None,
    ) -> VersionedReadResult:
        return await self._async_file(
            self.read, VersionedReadResult, file_path, offset, limit, expected_version=expected_version,
        )

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        return await self._async_file(self.write, WriteResult, file_path, content, mutation=True)

    async def aedit(self, file_path: str, old_string: str, new_string: str,
                    replace_all: bool = False) -> EditResult:
        return await self._async_file(self.edit, EditResult, file_path, old_string,
                                      new_string, replace_all, mutation=True)

    async def agrep(self, pattern: str, path: str | None = None, glob: str | None = None,
                    *, max_count: int | None = None) -> GrepResult:
        return await self._async_file(self.grep, GrepResult, pattern, path, glob,
                                      max_count=max_count, timeout=min(ASYNC_GREP_TIMEOUT, self._default_timeout + 5))

    async def aglob(self, pattern: str, path: str | None = None) -> GlobResult:
        return await self._async_file(self.glob, GlobResult, pattern, path,
                                      timeout=min(ASYNC_GLOB_TIMEOUT, self._default_timeout + 5))

    # ------------------------------------------------------------------
    # Primitive 2: download_files
    # ------------------------------------------------------------------

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """Download files from the sandbox as bytes.

        Args:
            paths: List of absolute file paths inside the sandbox.

        Returns:
            One FileDownloadResponse per requested path, preserving order.
            Invalid paths return error="invalid_path"; missing files
            return error="file_not_found".
        """
        responses: list[FileDownloadResponse] = []

        for path in paths:
            if not self._valid_path(path):
                responses.append(
                    FileDownloadResponse(
                        path=path, content=None, error="invalid_path"
                    )
                )
                continue

            try:
                parts = bytearray()
                stream = self._sandbox.files.read_bytes_stream(path, chunk_size=min(65536, self._max_file_bytes + 1))
                with closing(stream):
                    for part in stream:
                        if len(parts) + len(part) > self._max_file_bytes:
                            raise TransferDenied('file exceeds transfer byte limit')
                        parts.extend(part)
                content = bytes(parts)
            except Exception as exc:
                error = (
                    "file_not_found"
                    if getattr(exc, "status_code", None) == 404
                    else 'file_too_large' if isinstance(exc, TransferDenied) else f"download_failed: {type(exc).__name__}"
                )
                responses.append(
                    FileDownloadResponse(path=path, content=None, error=error)
                )
            else:
                responses.append(
                    FileDownloadResponse(path=path, content=content, error=None)
                )

        return responses

    # ------------------------------------------------------------------
    # Primitive 3: upload_files
    # ------------------------------------------------------------------

    def upload_files(
        self, files: list[tuple[str, bytes]]
    ) -> list[FileUploadResponse]:
        """Upload files into the sandbox.

        Args:
            files: List of (absolute_path, content_bytes) tuples.

        Returns:
            One FileUploadResponse per requested file, preserving order.
            Invalid paths return error="invalid_path".
        """
        responses: list[FileUploadResponse] = []
        write_entries: list[WriteEntry] = []
        valid_indices: list[int] = []

        for i, (path, content) in enumerate(files):
            if not self._valid_path(path):
                responses.append(
                    FileUploadResponse(path=path, error="invalid_path")
                )
                continue

            if not isinstance(content, bytes) or len(content) > self._max_file_bytes:
                responses.append(FileUploadResponse(path=path, error='file_too_large'))
                continue

            write_entries.append(
                WriteEntry(path=path, data=content, mode=0o644)
            )
            valid_indices.append(i)
            responses.append(FileUploadResponse(path=path, error=None))

        if not write_entries:
            return responses

        try:
            self._sandbox.files.write_files(write_entries)
        except Exception as exc:
            # Mark all pending uploads as failed.
            for idx in valid_indices:
                responses[idx] = FileUploadResponse(
                    path=responses[idx].path,
                    error=f"upload_failed: {type(exc).__name__}",
                )

        return responses

def run_chat(agent):
    """循环读取输入，仅将主模型的正文增量输出到控制台。"""
    config = {"configurable": {"thread_id": uuid4().hex}}
    print("OpenSandBoxBackend 聊天已启动。输入 exit / quit / 退出结束，/new 开启新会话。")
    print("聊天按会话保存；虚拟文件在本次运行的所有会话间共享，退出程序后清空。\n")

    try:
        while True:
            user_input = input("你：").strip()
            if not user_input:
                continue
            if user_input.lower() in {"exit", "quit", "/exit", "/quit", "退出"}:
                break
            if user_input.lower() == "/new":
                config = {"configurable": {"thread_id": uuid4().hex}}
                print("已开启新会话。\n")
                continue

            print("助手：", end="", flush=True)
            try:
                # 每轮只提交新消息，历史由相同 thread_id 的检查点自动恢复。
                with closing(agent.stream(
                        {"messages": [{"role": "user", "content": user_input}]},
                        config=config,
                        stream_mode="messages",
                )) as stream:
                    for message, metadata in stream:
                        # messages 流还可能包含工具结果及中间件消息。
                        if isinstance(message, AIMessage) and metadata.get("langgraph_node") == "model":
                            if message.text:
                                print(message.text, end="", flush=True)
                print("\n")
            except Exception as error:
                print(f"\n本轮调用失败：{error}")
                print("可继续输入；如需清除本轮状态，请输入 /new。\n")
    except (EOFError, KeyboardInterrupt):
        print()

    print("聊天已结束。")


def build_file_transfer_tools(backend: "OpenSandboxBackend", policy=None):
    """把后端的 download_files / upload_files 原语暴露成智能体工具。"""

    policy = policy or transfer_policy()

    @tool
    def download_file_to_local(sandbox_path: str, local_path: str) -> str:
        """将沙箱内的文件下载到本地文件系统。

        Args:
            sandbox_path: 沙箱内文件的绝对路径，例如 /tmp/result.csv
            local_path: 本地目标路径，例如 ./output/result.csv
        """
        try:
            policy.path(local_path, export=True)  # Reject host escapes before even reading the sandbox.
            resp = backend.download_files([sandbox_path])[0]
            if resp.error:
                return f"下载失败：{resp.error}"
            if resp.content is None:
                return "下载失败：内容为空"
            policy.write(local_path, resp.content)
            return f"已保存到导出目录（{len(resp.content)} 字节）"
        except (ValueError, OSError) as error:
            return f"下载被拒绝：{type(error).__name__}"

    @tool
    def upload_file_from_local(local_path: str, sandbox_path: str) -> str:
        """将本地文件上传到沙箱。

        Args:
            local_path: 本地文件路径，例如 ./data/input.csv
            sandbox_path: 沙箱内目标绝对路径，例如 /tmp/input.csv
        """
        try:
            content = policy.read(local_path)
            resp = backend.upload_files([(sandbox_path, content)])[0]
            if resp.error:
                return f"上传失败：{resp.error}"
            return f"已从导入目录上传（{len(content)} 字节）"
        except (ValueError, OSError) as error:
            return f"上传被拒绝：{type(error).__name__}"

    return [download_file_to_local, upload_file_from_local]


def create_sandbox(settings):
    return SandboxSync.create(
        settings.image,
        entrypoint=["/opt/opensandbox/code-interpreter.sh"],
        env={"PYTHON_VERSION": "3.11"},
        resource={"cpu": "2", "memory": "4Gi"},
        timeout=timedelta(seconds=settings.timeout_seconds),
        connection_config=settings.connection(),
        network_policy=NetworkPolicy(  # 沙箱网络路由限制策略
            default_action="deny",
            egress=[
                NetworkRule(action="allow", target="pypi.org"),
                NetworkRule(action="allow", target="*.github.com"),
                NetworkRule(action="allow", target="pypi.tuna.tsinghua.edu.cn"),
            ]
        )
    )


def main():
    settings = SandboxSettings.from_env()
    policy = transfer_policy()
    with owned_sandbox(lambda: create_sandbox(settings)) as sandbox:
        backend = OpenSandboxBackend(sandbox=sandbox, timeout=settings.command_timeout_seconds,
                                     max_output_bytes=settings.output_max_bytes, max_file_bytes=policy.max_bytes)
        model = init_chat_model(os.getenv('GLM_MODEL', 'glm-4-flash'), api_key=os.getenv('GLM_API_KEY', ''), base_url=os.getenv('GLM_BASE_URL', ''))
        agent = create_deep_agent(model=model, checkpointer=InMemorySaver(), backend=backend,
            system_prompt='你是一个中文助手。文件仅从配置导入目录上传，下载仅写配置导出目录，默认不能覆盖。',
            tools=build_file_transfer_tools(backend, policy))
        run_chat(agent)


if __name__ == '__main__':
    main()
