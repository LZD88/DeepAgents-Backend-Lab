import asyncio
from datetime import timedelta
from pathlib import Path

from dotenv import load_dotenv

from code_interpreter import CodeInterpreter, SupportedLanguage
from opensandbox import Sandbox
from opensandbox.config import ConnectionConfig
from opensandbox.models import WriteEntry
from sandbox_config import SandboxSettings

# 加载项目根目录的 .env；连接设置由 SandboxSettings 统一校验。
load_dotenv(Path(__file__).resolve().parent / ".env", encoding="utf-8")

async def main() -> None:
    settings = SandboxSettings.from_env()
    config = ConnectionConfig(
        domain=settings.domain,
        api_key=settings.api_key,
        use_server_proxy=True,
        request_timeout=timedelta(seconds=60), # 请求超时时间，默认30秒
    )

    # 1. Create a sandbox
    sandbox = await Sandbox.create(
        settings.image,
        entrypoint= ["/opt/opensandbox/code-interpreter.sh"],
        env={"PYTHON_VERSION": "3.11"},
        timeout=timedelta(seconds=settings.timeout_seconds),
        connection_config=config,
    )

    try:

        # 2. Execute a shell command
        execution = await sandbox.commands.run("echo 'Hello OpenSandbox!'")
        print(execution.logs.stdout[0].text)

        # 3. Write a file
        await sandbox.files.write_files([
            WriteEntry(path="/tmp/hello.txt", data="Hello World", mode=0o644)
        ])

        # 4. Read a file
        content = await sandbox.files.read_file("/tmp/hello.txt")
        print(f"Content: {content}") # Content: Hello World

        # 5. Create a code interpreter
        interpreter = await CodeInterpreter.create(sandbox)

        # 6. 执行 Python 代码（单次执行：直接传 language）
        result = await interpreter.codes.run(
              """
                  import sys
                  print(sys.version)
                  result = 2 + 2
                  result
              """,
              language=SupportedLanguage.PYTHON,
        )

        print(result.result[0].text) # 4
        print(result.logs.stdout[0].text) # 3.11.14

    finally:
        # __aexit__ only closes local resources; it does not terminate the sandbox.
        import sys
        import logging
        primary = sys.exc_info()[0] is not None
        try:
            await sandbox.kill()
        except Exception as error:
            if not primary:
                raise
            logging.getLogger(__name__).warning('Owned sandbox cleanup failed: %s', type(error).__name__)
        finally:
            await sandbox.close()

if __name__ == "__main__":
    asyncio.run(main())
