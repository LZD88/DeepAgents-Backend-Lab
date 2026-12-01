"""Confined host file exchange. Roots must be private, trusted host directories."""
import os
from pathlib import Path, PureWindowsPath
import stat
import tempfile


class TransferDenied(ValueError):
    """A transfer does not satisfy the configured host boundary."""


def _reject_links(path):
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400):
            raise TransferDenied('links and reparse points are not allowed')


def _sensitive(part):
    value = part.casefold()
    return (value.startswith('.env') or value in {'.ssh', '.aws', '.azure', '.git', '.codex', '.gnupg', '.netrc', '.npmrc', '.pypirc', '.git-credentials', 'credentials', 'credentials.json', 'secrets.json', 'id_rsa', 'id_ed25519'}
            or value.endswith(('.pem', '.key', '.pfx', '.p12', '.kdbx')))


class FileTransferPolicy:
    def __init__(self, import_root, export_root, *, max_bytes=5 * 1024 * 1024, allow_overwrite=False):
        if not 1 <= max_bytes <= 100 * 1024 * 1024:
            raise ValueError('transfer byte limit must be between 1 and 100 MiB')
        self.max_bytes = max_bytes
        self.allow_overwrite = allow_overwrite
        self.import_root = self._root(import_root)
        self.export_root = self._root(export_root)

    @staticmethod
    def _root(value):
        path = Path(value).absolute()
        _reject_links(path)
        if '..' in path.parts:
            raise TransferDenied('root must not contain parent traversal')
        path.mkdir(parents=True, exist_ok=True)
        if not path.is_dir():
            raise TransferDenied('root must be a directory')
        return path.resolve(strict=True)

    def path(self, value, *, export=False):
        if not isinstance(value, str) or not value or any(ord(char) < 32 for char in value):
            raise TransferDenied('invalid transfer path')
        root = self.export_root if export else self.import_root
        supplied = Path(value)
        # Reject Windows drive-relative paths, alternate streams, and traversal
        # consistently even when the same tests run on Linux.
        windows = PureWindowsPath(value)
        if '..' in supplied.parts or '..' in windows.parts or (windows.drive and not supplied.is_absolute()):
            raise TransferDenied('parent or drive-relative paths are not allowed')
        candidate = supplied if supplied.is_absolute() else root / supplied
        try:
            relative = candidate.relative_to(root)
        except ValueError:
            raise TransferDenied('path is outside the configured directory') from None
        devices = {'con', 'prn', 'aux', 'nul', *(f'com{i}' for i in range(1, 10)), *(f'lpt{i}' for i in range(1, 10))}
        if not relative.parts or any(':' in part or '\\' in part or part.endswith(('.', ' ')) or part.split('.')[0].casefold() in devices or _sensitive(part) for part in relative.parts):
            raise TransferDenied('sensitive or invalid file path')
        _reject_links(candidate)
        if not candidate.resolve(strict=False).is_relative_to(root):
            raise TransferDenied('path is outside the configured directory')
        if candidate.exists():
            info = candidate.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise TransferDenied('transfer target must be a single regular file')
        return candidate

    def read(self, value):
        path = self.path(value)
        flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
        with os.fdopen(os.open(path, flags), 'rb') as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode) or os.fstat(source.fileno()).st_nlink != 1:
                raise TransferDenied('transfer source must be a single regular file')
            if os.fstat(source.fileno()).st_size > self.max_bytes:
                raise TransferDenied('file exceeds transfer byte limit')
            content = source.read(self.max_bytes + 1)
        if len(content) > self.max_bytes:
            raise TransferDenied('file exceeds transfer byte limit')
        return content

    def write(self, value, content):
        if not isinstance(content, bytes) or len(content) > self.max_bytes:
            raise TransferDenied('file exceeds transfer byte limit')
        path = self.path(value, export=True)
        if path.exists() and not self.allow_overwrite:
            raise TransferDenied('overwriting existing files is disabled')
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path(value, export=True)
        if not self.allow_overwrite:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0)
            with os.fdopen(os.open(path, flags, 0o600), 'wb') as target:
                target.write(content)
        else:
            descriptor, temporary = tempfile.mkstemp(prefix='.transfer-', dir=path.parent)
            try:
                with os.fdopen(descriptor, 'wb') as target:
                    target.write(content)
                self.path(value, export=True)
                os.replace(temporary, path)
            finally:
                Path(temporary).unlink(missing_ok=True)
        return path
