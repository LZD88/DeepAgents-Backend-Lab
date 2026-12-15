"""Check the real sandbox adapter with fixed synthetic data and report safe evidence."""

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic, sleep
from uuid import uuid4

from dotenv import dotenv_values
from opensandbox import SandboxManagerSync
from opensandbox.exceptions import SandboxApiException
from opensandbox.transport import RetryPolicy

from opensandboxbackend import OpenSandboxBackend, create_sandbox
from sandbox_config import SandboxSettings, owned_sandbox
from evidence_signing import EvidenceSignatureError, load_private_key, publish_signed_bundle, seal_payload


FILE_PATH = '/tmp/lab-vm-check/paging.txt'
PAGE_BUDGET = 64 * 1024
LINE_COUNT = 1000
TIMEOUT_SECONDS = 1
UNINTERRUPTED_SECONDS = 6
API_FAILURE_CODES = {
    'DOCKER::SANDBOX_IMAGE_PULL_FAILED': 'sandbox_image_pull_failed',
    'DOCKER::EGRESS_IMAGE_PULL_FAILED': 'egress_image_pull_failed',
}
SANDBOX_CONFIG_NAMES = (
    'SANDBOX_DOMAIN', 'SANDBOX_API_KEY', 'SANDBOX_IMAGE',
    'SANDBOX_TIMEOUT_SECONDS', 'SANDBOX_COMMAND_TIMEOUT_SECONDS',
    'SANDBOX_OUTPUT_MAX_BYTES',
)


class CheckFailure(Exception):
    """A fixed failure code suitable for the report."""


def failure_code(error):
    if isinstance(error, CheckFailure):
        return str(error)
    if isinstance(error, SandboxApiException):
        return API_FAILURE_CODES.get(error.error.code, type(error).__name__)
    return type(error).__name__


def check_paging(backend):
    content = '\n'.join(f'{i:04d} 中文分页 {"x" * 90}' for i in range(LINE_COUNT))
    if backend.write(FILE_PATH, content).error:
        raise CheckFailure('file_write_failed')

    chunks, offset, version = [], 0, None
    while offset < LINE_COUNT:
        page = backend.read(FILE_PATH, offset=offset, expected_version=version)
        if (page.error or not page.file_data or not page.file_version
                or (version is not None and page.file_version != version)
                or page.total_lines != LINE_COUNT
                or page.start_line != offset + 1 or not isinstance(page.end_line, int)
                or not offset < page.end_line <= LINE_COUNT):
            raise CheckFailure('invalid_page')
        chunks.append(page.file_data['content'])
        version = page.file_version
        if page.next_offset is None:
            if page.end_line != LINE_COUNT:
                raise CheckFailure('incomplete_paging')
            break
        if page.next_offset != page.end_line or page.end_line == LINE_COUNT:
            raise CheckFailure('invalid_page_cursor')
        offset = page.next_offset

    if len(chunks) < 2 or ''.join(chunks) != content:
        raise CheckFailure('page_content_mismatch')
    if backend.edit(FILE_PATH, '0000 中文分页', '0000 更新分页').error:
        raise CheckFailure('page_version_edit_failed')
    stale = backend.read(FILE_PATH, offset=1, expected_version=version)
    if not stale.error or 'first page' not in stale.error or stale.file_data is not None:
        raise CheckFailure('stale_page_version_accepted')
    return {'bytes': len(content.encode('utf-8')), 'lines': LINE_COUNT,
            'pages': len(chunks), 'pageBudgetBytes': PAGE_BUDGET, 'stalePageRejected': True}


def check_timeout(backend):
    started = monotonic()
    result = backend.execute(
        "command -v sleep >/dev/null && command -v touch >/dev/null && "
        f"printf 'LAB_STARTED\\n' && sleep {UNINTERRUPTED_SECONDS} && touch /tmp/lab-vm-check/finished",
        timeout=TIMEOUT_SECONDS,
    )
    elapsed = monotonic() - started
    # Require a running command and early nonzero completion, not an API error.
    if (result.exit_code == 0 or 'LAB_STARTED' not in result.output.splitlines()
            or not TIMEOUT_SECONDS * 0.8 <= elapsed < UNINTERRUPTED_SECONDS):
        raise CheckFailure('command_timeout_not_observed')
    sleep(UNINTERRUPTED_SECONDS - elapsed + 0.5)
    control = backend.execute("test ! -e /tmp/lab-vm-check/finished && printf 'LAB_CONTROL_OK\\n'")
    if control.exit_code != 0 or 'LAB_CONTROL_OK' not in control.output:
        raise CheckFailure('timed_command_continued_or_control_failed')
    return {'limitSeconds': TIMEOUT_SECONDS, 'commandSeconds': round(elapsed, 3),
            'exitCode': result.exit_code}


def verify_termination(settings, sandbox_id):
    deadline = monotonic() + 15
    connection = settings.connection().model_copy(update={
        'request_timeout': timedelta(seconds=3), 'retry_policy': RetryPolicy.disabled(),
    })
    with closing(SandboxManagerSync.create(connection_config=connection)) as manager:
        while monotonic() < deadline:
            try:
                info = manager.get_sandbox_info(sandbox_id)
            except SandboxApiException as exc:
                if exc.status_code == 404:
                    return 'not_found'
                raise
            if info.status.state.casefold() == 'terminated':
                return 'terminated'
            sleep(0.5)
    raise CheckFailure('termination_unconfirmed')


def current_commit(root=None):
    root = Path(root or __file__).resolve().parent
    result = subprocess.run(
        ['git', '-C', str(root), 'rev-parse', '--verify', 'HEAD'], capture_output=True, text=True,
        encoding='utf-8', errors='replace', check=False, timeout=15,
    )
    value = result.stdout.strip().lower()
    if result.returncode != 0 or len(value) != 40 or any(char not in '0123456789abcdef' for char in value):
        raise RuntimeError('git commit unavailable')
    return value


def clean_commit():
    """Reject local changes without disclosing file names in the report."""
    root = Path(__file__).resolve().parent
    try:
        commit = current_commit()
        status = subprocess.run(
            ['git', '-C', str(root), 'status', '--porcelain=v1', '-z',
             '--untracked-files=all', '--ignore-submodules=none'],
            capture_output=True, check=False, timeout=15,
        )
        if status.returncode:
            raise CheckFailure('git_status_unavailable')
        if status.stdout:
            raise CheckFailure('git_worktree_dirty')
        if current_commit() != commit:
            raise CheckFailure('git_head_changed')
        return commit
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        raise CheckFailure('git_status_unavailable') from exc


def atomic_write_json(path, payload):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f'.{target.name}.{os.getpid()}.{uuid4().hex}.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as output:
            json.dump(payload, output, ensure_ascii=False, indent=2)
            output.write('\n')
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, target)
        # Windows does not expose directory handles for fsync; the file itself was
        # flushed before os.replace, which is atomic on NTFS. POSIX should also sync
        # the directory so the rename survives a host crash.
        if os.name != 'nt':
            directory = os.open(target.parent, os.O_RDONLY)
            try: os.fsync(directory)
            finally: os.close(directory)
    finally:
        try: temporary.unlink()
        except FileNotFoundError: pass


def write_signed_evidence(path, payload, private_key):
    if clean_commit() != payload.get('commitSha'):
        raise CheckFailure('git_head_changed')
    return publish_signed_bundle(Path(path), payload, private_key)


def run_vm_check(settings):
    report = {'schemaVersion': 'lab-vm-evidence/v2', 'version': 2,
              'commitSha': current_commit(),
              'createdAt': datetime.now(timezone.utc).isoformat(),
              'environment': 'real_opensandbox', 'status': 'failed',
              'steps': {}, 'cleanup': {'status': 'unconfirmed'}}
    sandbox_id = None
    phase = 'create'
    started = monotonic()
    phase_start = started
    try:
        with owned_sandbox(lambda: create_sandbox(settings)) as sandbox:
            sandbox_id = sandbox.id
            report['steps'][phase] = {'seconds': round(monotonic() - phase_start, 3)}
            backend = OpenSandboxBackend(sandbox=sandbox, timeout=settings.command_timeout_seconds,
                                         max_output_bytes=PAGE_BUDGET)
            for phase, check in (('paging', check_paging), ('timeout', check_timeout)):
                phase_start = monotonic()
                evidence = check(backend)
                report['steps'][phase] = {**evidence, 'seconds': round(monotonic() - phase_start, 3)}
            phase = 'delete'
    except (Exception, KeyboardInterrupt) as exc:
        report['failure'] = {'phase': phase, 'code': failure_code(exc)}

    if sandbox_id is not None:
        phase_start = monotonic()
        try:
            observed = verify_termination(settings, sandbox_id)
            report['cleanup'] = {'status': 'confirmed', 'observed': observed}
        except (Exception, KeyboardInterrupt) as exc:
            report['cleanup']['code'] = failure_code(exc)
        report['cleanup']['verificationSeconds'] = round(monotonic() - phase_start, 3)
    if 'failure' not in report and report['cleanup']['status'] == 'confirmed':
        report['status'] = 'passed'
    report['totalSeconds'] = round(monotonic() - started, 3)
    return report


def main():
    parser = argparse.ArgumentParser(description='Verify a configured real OpenSandbox VM with synthetic data.')
    parser.add_argument('--env-file', type=Path, help='Read only sandbox settings from this dotenv file.')
    parser.add_argument('--output', type=Path, help='Atomically publish the signed evidence bundle pointer here.')
    parser.add_argument('--signing-key', type=Path, help='Ed25519 private key used for detached evidence signing.')
    args = parser.parse_args()
    # The report is intentionally free of SDK logs, raw exceptions, and sandbox IDs.
    logging.disable(logging.CRITICAL)
    commit_sha = None
    try:
        commit_sha = clean_commit()
        if args.env_file:
            with args.env_file.open(encoding='utf-8-sig') as source:
                values = dotenv_values(stream=source, interpolate=False)
            for name in SANDBOX_CONFIG_NAMES:
                if values.get(name):
                    os.environ.setdefault(name, values[name])
        report = run_vm_check(SandboxSettings.from_env())
        if report.get('commitSha') != commit_sha:
            raise CheckFailure('git_head_changed')
    except Exception as exc:
        report = {'schemaVersion': 'lab-vm-evidence/v2', 'version': 2,
                  'commitSha': commit_sha or '', 'createdAt': datetime.now(timezone.utc).isoformat(),
                  'environment': 'real_opensandbox', 'status': 'failed',
                  'failure': {'phase': 'configuration', 'code': failure_code(exc)}}
        if isinstance(exc, CheckFailure):
            print(json.dumps(seal_payload(report), indent=2))
            return 1
    report = seal_payload(report)
    write_failed = False
    if args.output:
        try:
            if not report.get('commitSha'):
                raise OSError('commit unavailable')
            private_key = load_private_key(args.signing_key, os.getenv('VM_EVIDENCE_PRIVATE_KEY'))
            write_signed_evidence(args.output, report, private_key)
        except CheckFailure as error:
            write_failed = True
            failure_key = 'signingFailure' if 'failure' in report else 'failure'
            report = seal_payload({**report, 'status': 'failed',
                                   failure_key: {'phase': 'signing', 'code': failure_code(error)}})
        except (OSError, EvidenceSignatureError) as error:
            write_failed = True
            print(f'证据写入或签名失败：{error}。', file=sys.stderr)
    print(json.dumps(report, indent=2))
    return 0 if report['status'] == 'passed' and not write_failed else 1


if __name__ == '__main__':
    raise SystemExit(main())
