"""Version metadata shared by the lab's file backends."""

from dataclasses import dataclass
import re

from deepagents.backends.protocol import ReadResult


INVALID_FILE_VERSION = 'Invalid file version; pass the version from the previous page.'


@dataclass
class VersionedReadResult(ReadResult):
    file_version: str | None = None


def valid_file_version(version: str | None) -> bool:
    return version is None or (isinstance(version, str) and re.fullmatch(r'[0-9a-f]{64}', version) is not None)
