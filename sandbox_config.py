"""Environment-only sandbox configuration and owned resource lifetime."""
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from opensandbox.config import ConnectionConfigSync

from file_transfer import FileTransferPolicy

ROOT = Path(__file__).resolve().parent


def load_environment():
    load_dotenv(ROOT / '.env', override=False, encoding='utf-8')


@dataclass(frozen=True)
class SandboxSettings:
    domain: str
    api_key: str = field(repr=False)
    image: str
    timeout_seconds: int
    command_timeout_seconds: int
    output_max_bytes: int

    @classmethod
    def from_env(cls):
        load_environment()
        domain = os.getenv('SANDBOX_DOMAIN', 'http://127.0.0.1:18080').rstrip('/')
        parsed = urlsplit(domain)
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError('SANDBOX_DOMAIN must be a plain HTTP(S) server URL')
        api_key = os.getenv('SANDBOX_API_KEY', '')
        if not api_key:
            raise ValueError('SANDBOX_API_KEY is required')
        def bounded(name, default, low, high):
            value = int(os.getenv(name, str(default)))
            if not low <= value <= high:
                raise ValueError(name + ' is outside its allowed range')
            return value
        return cls(domain, api_key, os.getenv('SANDBOX_IMAGE', 'sandbox-registry.cn-zhangjiakou.cr.aliyuncs.com/opensandbox/code-interpreter:v1.0.2'),
                   bounded('SANDBOX_TIMEOUT_SECONDS', 600, 30, 7200), bounded('SANDBOX_COMMAND_TIMEOUT_SECONDS', 120, 1, 1800),
                   bounded('SANDBOX_OUTPUT_MAX_BYTES', 65536, 256, 1048576))

    def connection(self):
        return ConnectionConfigSync(domain=self.domain, api_key=self.api_key, use_server_proxy=True, request_timeout=timedelta(seconds=60))


def transfer_policy():
    load_environment()
    overwrite = os.getenv('LAB_ALLOW_OVERWRITE', 'false').lower()
    if overwrite not in {'true', 'false'}:
        raise ValueError('LAB_ALLOW_OVERWRITE must be true or false')
    return FileTransferPolicy(os.getenv('LAB_IMPORT_ROOT') or str(ROOT / 'agent_workspace/imports'),
                              os.getenv('LAB_EXPORT_ROOT') or str(ROOT / 'agent_workspace/exports'),
                              max_bytes=int(os.getenv('LAB_TRANSFER_MAX_BYTES', str(5 * 1024 * 1024))), allow_overwrite=overwrite == 'true')


@contextmanager
def owned_sandbox(factory):
    """Kill only the sandbox this call created, then close its local transport."""
    sandbox = factory()
    primary = False
    try:
        yield sandbox
    except BaseException:
        primary = True
        raise
    finally:
        failure = None
        try:
            sandbox.kill()
        except Exception as error:
            failure = error
        try:
            sandbox.close()
        except Exception as error:
            failure = failure or error
        if failure:
            if primary:
                logging.getLogger(__name__).warning('Owned sandbox cleanup failed: %s', type(failure).__name__)
            else:
                raise RuntimeError('Owned sandbox cleanup failed; server TTL still applies') from failure
