import asyncio
import hashlib
import sqlite3
from datetime import datetime
from threading import RLock
from typing import Optional

from deepagents.backends.protocol import (
    BackendProtocol, WriteResult, EditResult, FileInfo,
    LsResult, GrepResult, GlobResult,
)
from deepagents.backends.utils import (
    InvalidGlobPatternError,
    _normalize_path, _relative_to_root, compile_grep_include_glob,
    grep_matches_from_files, perform_string_replacement, slice_read_response,
)

from file_read import INVALID_FILE_VERSION, VersionedReadResult, valid_file_version


class SQLiteBackend(BackendProtocol):
    """将文件存储在 SQLite 数据库中的持久化后端。

    内容存为文本，支持按行号分页读取，适配 DeepAgents 0.7 的返回类型。
    默认使用内存数据库；传入数据库文件路径后可跨进程保留文件。
    同一个后端实例的文件由所有会话共享。
    """

    def __init__(self, db_path: str = ":memory:", *, metadata_batch_size: int = 256):
        if not isinstance(metadata_batch_size, int) or isinstance(metadata_batch_size, bool) or not 1 <= metadata_batch_size <= 4096:
            raise ValueError('metadata_batch_size must be between 1 and 4096')
        self._metadata_batch_size = metadata_batch_size
        self.db_path = db_path
        # LangGraph 会在线程池中调用文件工具。允许跨线程访问后，
        # 仍须用锁保护同一连接及完整的读取→修改→提交过程。
        self._lock = RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=5)
        self._conn.row_factory = sqlite3.Row
        self._closed = False
        self._conn.execute('PRAGMA busy_timeout=5000')
        if db_path != ':memory:':
            self._conn.execute('PRAGMA journal_mode=WAL')
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS files (
                path TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                size INTEGER NOT NULL,
                modified_at TEXT NOT NULL
            )
        """)
        self._conn.commit()

    # ---------- 内部工具 ----------
    def _get_file(self, path: str) -> Optional[sqlite3.Row]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM files WHERE path = ?", (path,)
            )
            return cur.fetchone()

    def _all_files(self, prefix: str = "/", *, content=False, skip_subtrees=False):
        """Yield exact-file and descendant metadata using indexed keyset pages.

        No cursor or connection lock is held while a caller reads a body.
        Searches are best effort across files, rather than a database snapshot.
        """
        base = prefix.rstrip("/")
        directory = base + "/"
        columns = '*' if content else 'path,size,modified_at'
        if base:
            with self._lock:
                exact = self._conn.execute('SELECT ' + columns + ' FROM files WHERE path = ?', (base,)).fetchone()
            if exact is not None:
                yield exact
        # The last character is always ASCII '/', so its successor is '0',
        # including for Unicode directories and the root range ['/', '0').
        upper = directory[:-1] + '0'
        lower, inclusive = directory, True
        while True:
            predicate = 'path >= ? AND path < ?' if inclusive else 'path > ? AND path < ?'
            with self._lock:
                rows = self._conn.execute(
                    'SELECT ' + columns + ' FROM files WHERE ' + predicate + ' ORDER BY path LIMIT ?',
                    (lower, upper, self._metadata_batch_size),
                ).fetchall()
            if not rows:
                return
            yield from rows
            if len(rows) < self._metadata_batch_size:
                return
            lower, inclusive = rows[-1]['path'], False
            if skip_subtrees:
                # All earlier children in this page are complete. If the page
                # ends inside a child, ls already knows that directory exists.
                slash = lower.find('/', len(directory))
                if slash >= 0:
                    # Include the immediate successor itself, e.g. /foo0 after /foo/.
                    lower, inclusive = lower[:slash] + '0', True

    def _selected_files(self, path, glob=None):
        normalized = _normalize_path(path)
        matcher = compile_grep_include_glob(glob) if glob else None
        return (row for row in self._all_files(normalized)
                if not matcher or matcher(_relative_to_root(row['path'], normalized)))

    # ---------- 文件系统操作 ----------
    def ls(self, path: str) -> LsResult:
        path = path.rstrip("/") + "/"
        result = []
        seen_dirs = set()
        for row in self._all_files(path, skip_subtrees=True):
            fp = row["path"]
            remaining = fp[len(path):]
            if "/" in remaining:
                dir_name = path + remaining.split("/")[0] + "/"
                if dir_name not in seen_dirs:
                    seen_dirs.add(dir_name)
                    result.append(FileInfo(path=dir_name, is_dir=True))
            else:
                result.append(FileInfo(
                    path=fp, is_dir=False,
                    size=row["size"],
                    modified_at=row["modified_at"],
                ))
        return LsResult(entries=sorted(result, key=lambda item: item["path"]))

    def read(
        self, file_path: str, offset: int = 0, limit: int = 2000, *, expected_version: str | None = None,
    ) -> VersionedReadResult:
        if not valid_file_version(expected_version):
            return VersionedReadResult(error=INVALID_FILE_VERSION)
        row = self._get_file(file_path)
        changed = 'File changed; restart reading from the first page.'
        if row is None:
            return VersionedReadResult(error=changed if expected_version is not None else f"File '{file_path}' not found")

        # Hash and paginate the same committed row, even if another connection edits it now.
        content = row["content"]
        version = None
        if limit > 0 or expected_version is not None:
            version = hashlib.sha256(content.encode("utf-8")).hexdigest()
            if expected_version is not None and version != expected_version:
                return VersionedReadResult(error=changed)

        page = slice_read_response(
            {"content": content, "encoding": "utf-8", "modified_at": row["modified_at"]},
            offset, limit,
        )
        if page.error is not None or page.no_lines_requested:
            version = None
        return VersionedReadResult(**vars(page), file_version=version)

    async def aread(
        self, file_path: str, offset: int = 0, limit: int = 2000, *, expected_version: str | None = None,
    ) -> VersionedReadResult:
        return await asyncio.to_thread(self.read, file_path, offset, limit, expected_version=expected_version)

    def write(self, file_path: str, content: str) -> WriteResult:
        with self._lock, self._conn:
            # A Python instance lock cannot protect another connection/process.
            # Acquire the SQLite writer lock before reading the old value.
            self._conn.execute('BEGIN IMMEDIATE')
            if self._get_file(file_path) is not None:
                return WriteResult(
                    error=f"File '{file_path}' already exists (create-only)."
                )
            now = datetime.now().isoformat()
            self._conn.execute(
                "INSERT INTO files (path, content, size, modified_at) VALUES (?, ?, ?, ?)",
                (file_path, content, len(content.encode("utf-8")), now),
            )
        return WriteResult(path=file_path)

    def edit(
        self, file_path: str, old_string: str,
        new_string: str, replace_all: bool = False,
    ) -> EditResult:
        with self._lock, self._conn:
            self._conn.execute('BEGIN IMMEDIATE')
            row = self._get_file(file_path)
            if row is None:
                return EditResult(error=f"File '{file_path}' not found")
            result = perform_string_replacement(row["content"], old_string, new_string, replace_all)
            if isinstance(result, str):
                return EditResult(error=result)
            new_content, occurrences = result
            now = datetime.now().isoformat()
            self._conn.execute(
                "UPDATE files SET content = ?, size = ?, modified_at = ? WHERE path = ?",
                (new_content, len(new_content.encode("utf-8")), now, file_path),
            )
        return EditResult(path=file_path, occurrences=occurrences)

    def _body_batch(self, paths):
        marks = ",".join("?" for _ in paths)
        with self._lock:
            return self._conn.execute(
                f"SELECT path,content FROM files WHERE path IN ({marks}) ORDER BY path", paths
            ).fetchall()

    def _grep_bodies(self, selected):
        """Bound prefetch by metadata size and SQLite variable count. Large files travel alone."""
        capacity = min(256, self._metadata_batch_size)
        byte_limit = 1024 * 1024
        paths, size = [], 0
        for entry in selected:
            if paths and size + entry["size"] > byte_limit:
                yield from self._body_batch(paths)
                paths, size = [], 0
            paths.append(entry["path"])
            size += entry["size"]
            if len(paths) >= capacity or size >= byte_limit:
                yield from self._body_batch(paths)
                paths, size = [], 0
        if paths:
            yield from self._body_batch(paths)

    def grep(
        self, pattern: str,
        path: Optional[str] = None,
        glob: Optional[str] = None,
        *, max_count: Optional[int] = None,
    ) -> GrepResult:
        try:
            selected = self._selected_files(path or '/', glob)
        except InvalidGlobPatternError as error:
            return GrepResult(error=str(error))
        except ValueError:
            return GrepResult(matches=[])
        matches = []
        for row in self._grep_bodies(selected):
            result = grep_matches_from_files({row['path']: {'content': row['content']}}, pattern,
                max_count=None if max_count is None else max_count - len(matches))
            matches.extend(result.matches or [])
            if result.truncated:
                return GrepResult(matches=matches, truncated=True)
        return GrepResult(matches=matches)

    def glob(self, pattern: str, path: Optional[str] = None) -> GlobResult:
        try:
            # Glob needs paths and metadata only, never file bodies.
            rows = list(self._selected_files(path or '/', pattern))
            rows.sort(key=lambda row: row['modified_at'], reverse=True)
        except InvalidGlobPatternError as error:
            return GlobResult(error=str(error))
        except ValueError:
            return GlobResult(matches=[])
        return GlobResult(matches=[
            FileInfo(path=row['path'], is_dir=False, size=row['size'], modified_at=row['modified_at'])
            for row in rows
        ])

    def close(self):
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def __enter__(self):
        if self._closed:
            raise RuntimeError('backend is closed')
        return self

    def __exit__(self, *_):
        self.close()
