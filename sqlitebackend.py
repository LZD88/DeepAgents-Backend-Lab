import asyncio
from bisect import bisect_right
import codecs
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import sqlite3
from datetime import datetime
from threading import RLock
from typing import Optional

from deepagents.backends.protocol import (
    BackendProtocol, WriteResult, EditResult, FileInfo,
    LsResult, GrepMatch, GrepResult, GlobResult,
)
from deepagents.backends.utils import (
    InvalidGlobPatternError,
    _normalize_path, _relative_to_root, compile_grep_include_glob,
    perform_string_replacement, normalize_read_bounds,
)

from file_read import INVALID_FILE_VERSION, VersionedReadResult, valid_file_version


_BLOCK_BYTES = 32 * 1024
_GREP_STREAM_BYTES = 256 * 1024
_GREP_RESULT_BYTES = 1024 * 1024
_GREP_PREVIEW_BYTES = 8 * 1024
_LINE_ENDS = tuple('\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029')

# The SDK uses platform glob semantics, while SQLite orders paths bytewise.
_IGNORE_CASE = compile_grep_include_glob('a/b')('A/b')
_SEPARATOR = r'[/\]' if compile_grep_include_glob('a/b')('a\\b') else '/'


def _directory_globs(root, pattern):
    """Conservative SQL prefilters for anchored, literal directory components."""
    if not pattern or len(root) > 4096 or any(c in root for c in '*?[\0'):
        return []
    masks = [root.rstrip('/') + '/']
    # Bound the number of wildcards and case combinations even for long input.
    for part in pattern.lstrip('/').split('/', 4)[:-1]:
        if not part or len(part) > 255 or any(c in part for c in '*?[{\\:\0'):
            break
        if _IGNORE_CASE and any(not c.isascii() and c.lower() != c.upper() for c in part):
            break
        for c in part:
            if _IGNORE_CASE and c.isascii() and c.isalpha():
                # Python's Unicode IGNORECASE also matches these four letters.
                choices = c.lower() + c.upper() + {'i': 'İı', 'k': 'K', 's': 'ſ'}.get(c.lower(), '')
                if '*' in masks[0] or '[' in masks[0] or len(masks) * len(choices) > 8:
                    choices = ['[' + choices + ']']
            else:
                choices = [c]
            masks = [mask + choice for mask in masks for choice in choices]
        # Separators may repeat. The SDK matcher rejects extra levels afterwards.
        masks = [mask + _SEPARATOR + '*' for mask in masks]
    return masks if '*' in masks[0] else []


def _blocks(blob, encoding, block_bytes=_BLOCK_BYTES):
    """Yield decoded blocks without separating the two characters in CRLF."""
    decoder = codecs.getincrementaldecoder(encoding)()
    carry = ''
    while raw := blob.read(block_bytes):
        final = blob.tell() == len(blob)
        text = carry + decoder.decode(raw, final=final)
        carry = ''
        if not final and text.endswith('\r'):
            text, carry = text[:-1], '\r'
        if text:
            yield text


def _grep_preview(blob, encoding, start, end, hit, pattern):
    """Read only the context around a verified match, on whole code point boundaries."""
    # A UTF-16 SQLite database can use two storage bytes for one UTF-8 byte.
    span = _GREP_PREVIEW_BYTES * (1 if encoding == "UTF-8" else 2)
    left = max(start, hit - span)
    resume = blob.tell()
    try:
        blob.seek(left)
        before = blob.read(hit - left).decode(encoding, errors="ignore").encode("utf-8")
        after = blob.read(min(end - hit, span)).decode(encoding, errors="ignore").encode("utf-8")
    finally:
        blob.seek(resume)
    width = min(_GREP_PREVIEW_BYTES, len(pattern[:_GREP_PREVIEW_BYTES].encode("utf-8")))
    prefix = max((_GREP_PREVIEW_BYTES - width) // 2, _GREP_PREVIEW_BYTES - len(after))
    left_bytes = before[len(before) - min(prefix, len(before)):]
    # Only the outermost characters can be split by the byte cuts.
    return (left_bytes + after[:_GREP_PREVIEW_BYTES - len(left_bytes)]).decode("utf-8", errors="ignore")


@dataclass
class _GrepOutput:
    limit: int | None
    matches: list[GrepMatch] = field(default_factory=list)
    remaining: int = _GREP_RESULT_BYTES
    truncated: bool = False

    def full(self):
        return self.limit is not None and len(self.matches) >= self.limit

    def append(self, path, line, text):
        size = len(text.encode("utf-8"))
        if self.full() or size > self.remaining:
            return False
        self.matches.append({"path": path, "line": line, "text": text})
        self.remaining -= size
        return True


@dataclass
class _LineIndex:
    version: str
    total: int
    blank: bool
    # One (completed line count, next byte) checkpoint per block with a line break.
    anchors: list[tuple[int, int]]

    @classmethod
    def scan(cls, blob, encoding):
        digest = hashlib.sha256()
        anchors = [(0, 0)]
        count = position = 0
        blank, partial = True, False
        for text in _blocks(blob, encoding):
            digest.update(text.encode('utf-8'))
            blank = blank and text.isspace()
            lines = text.splitlines(keepends=True)
            partial = not text.endswith(_LINE_ENDS)
            complete = len(lines) - int(partial)
            position += len(text.encode(encoding))
            if complete:
                count += complete
                tail = len(lines[-1].encode(encoding)) if partial else 0
                anchors.append((count, position - tail))
        return cls(digest.hexdigest(), count + int(partial), blank, anchors)

    def window(self, blob, encoding, start, end):
        checkpoint = bisect_right(self.anchors, (start, len(blob))) - 1
        count, position = self.anchors[checkpoint]
        blob.seek(position)
        parts = []
        for text in _blocks(blob, encoding):
            lines = text.splitlines(keepends=True)
            parts.extend(lines[max(0, start-count):end-count])
            count += len(lines) - int(not text.endswith(_LINE_ENDS))
            if count >= end:
                break
        return ''.join(parts).replace('\r\n', '\n').replace('\r', '\n')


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
        # Existing files keep their four-column layout. A missing revision means
        # the file predates these triggers and hasn't changed since installation.
        self._conn.executescript("""
            BEGIN;
            CREATE TABLE IF NOT EXISTS file_revisions (
                path TEXT PRIMARY KEY, revision BLOB NOT NULL
            ) WITHOUT ROWID;
            CREATE TRIGGER IF NOT EXISTS files_revision_insert AFTER INSERT ON files
            BEGIN
                INSERT INTO file_revisions VALUES (NEW.path, randomblob(16))
                ON CONFLICT(path) DO UPDATE SET revision = excluded.revision;
            END;
            CREATE TRIGGER IF NOT EXISTS files_revision_update AFTER UPDATE OF content, path ON files
            BEGIN
                DELETE FROM file_revisions WHERE path = OLD.path AND OLD.path <> NEW.path;
                INSERT INTO file_revisions VALUES (NEW.path, randomblob(16))
                ON CONFLICT(path) DO UPDATE SET revision = excluded.revision;
            END;
            CREATE TRIGGER IF NOT EXISTS files_revision_delete AFTER DELETE ON files
            BEGIN
                DELETE FROM file_revisions WHERE path = OLD.path;
            END;
            COMMIT;
        """)
        self._encoding = self._conn.execute("PRAGMA encoding").fetchone()[0]
        self._indexes = OrderedDict()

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

    def _glob_files(self, masks):
        """Merge disjoint index ranges in path order without buffering whole directories."""
        ranges = []
        for mask in masks:
            # Only increment a code point with a valid Unicode successor.
            prefix = mask.partition('[')[0].partition('*')[0].rstrip('\ud7ff\U0010ffff')
            upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
            ranges.append((prefix, upper, mask[:-1]))
        after = ''
        while True:
            # Keep the cursor as the lower bound. A plain GLOB ? can make SQLite
            # restart at the beginning of the directory on every page.
            branches, args = [], []
            for prefix, upper, mask in ranges:
                if after >= upper:
                    continue
                lower = max(prefix, after)
                op = '>' if lower == after else '>='
                branches.append(f"SELECT path,size,modified_at FROM files WHERE path {op} ? "
                                "AND path < ? AND path GLOB (? || '*')")
                args.extend((lower, upper, mask))
            if not branches:
                return
            with self._lock:
                rows = self._conn.execute(' UNION ALL '.join(branches) + ' ORDER BY path LIMIT ?',
                                          (*args, self._metadata_batch_size)).fetchall()
            yield from rows
            if len(rows) < self._metadata_batch_size:
                return
            after = rows[-1]['path']

    def _selected_files(self, path, glob=None):
        normalized = _normalize_path(path)
        matcher = compile_grep_include_glob(glob) if glob else None
        # Python's text order agrees with SQLite BINARY for UTF-8, not UTF-16.
        masks = _directory_globs(normalized, glob) if self._encoding == 'UTF-8' else []
        candidates = self._glob_files(masks) if masks else self._all_files(normalized)
        return (row for row in candidates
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

    @contextmanager
    def _read_snapshot(self):
        """Pin the row, file revision and blob to one SQLite snapshot."""
        with self._lock:
            if self._conn.in_transaction:
                # Never cache uncommitted bytes or commit a caller's pending writes.
                yield False
                return
            self._conn.execute("BEGIN")
            try:
                yield True
            finally:
                self._conn.rollback()

    def _line_index(self, path, revision, blob, cacheable):
        if not cacheable:
            return _LineIndex.scan(blob, self._encoding)
        cached = self._indexes.get(path)
        if cached is None or cached[0] != revision:
            self._indexes[path] = (revision, _LineIndex.scan(blob, self._encoding))
            if len(self._indexes) > 16:
                self._indexes.popitem(last=False)
        self._indexes.move_to_end(path)
        return self._indexes[path][1]

    def read(
        self, file_path: str, offset: int = 0, limit: int = 2000, *, expected_version: str | None = None,
    ) -> VersionedReadResult:
        if not valid_file_version(expected_version):
            return VersionedReadResult(error=INVALID_FILE_VERSION)
        changed = 'File changed; restart reading from the first page.'
        offset, limit = normalize_read_bounds(offset, limit)
        with self._read_snapshot() as cacheable:
            row = self._conn.execute(
                "SELECT f.rowid, f.modified_at, r.revision FROM files f "
                "LEFT JOIN file_revisions r ON r.path = f.path WHERE f.path = ?", (file_path,)
            ).fetchone()
            if row is None:
                return VersionedReadResult(error=changed if expected_version else f"File '{file_path}' not found")
            with self._conn.blobopen("files", "content", row["rowid"], readonly=True) as blob:
                index = self._line_index(file_path, row["revision"], blob, cacheable)
                if expected_version and expected_version != index.version:
                    return VersionedReadResult(error=changed)
                data = {"content": "", "encoding": "utf-8", "modified_at": row["modified_at"]}
                if index.blank:
                    # DeepAgents preserves whitespace even for zero-limit requests.
                    blob.seek(0)
                    data["content"] = blob.read().decode(self._encoding)
                    return VersionedReadResult(file_data=data,
                        file_version=index.version if limit or expected_version else None)
                if not limit:
                    return VersionedReadResult(file_data=data, no_lines_requested=True)
                if offset >= index.total:
                    return VersionedReadResult(error=f"Line offset {offset} exceeds file length ({index.total} lines)")
                end = min(offset + limit, index.total)
                data["content"] = index.window(blob, self._encoding, offset, end)
                return VersionedReadResult(file_data=data, file_version=index.version, total_lines=index.total,
                    start_line=offset + 1, end_line=end, next_offset=end if end < index.total else None)

    async def aread(
        self, file_path: str, offset: int = 0, limit: int = 2000, *, expected_version: str | None = None,
    ) -> VersionedReadResult:
        return await asyncio.to_thread(self.read, file_path, offset, limit, expected_version=expected_version)

    def write(self, file_path: str, content: str) -> WriteResult:
        with self._lock, self._conn:
            # A Python instance lock cannot protect another connection/process.
            # Acquire the SQLite writer lock before reading the old value.
            self._conn.execute('BEGIN IMMEDIATE')
            if self._conn.execute('SELECT 1 FROM files WHERE path=?', (file_path,)).fetchone() is not None:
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
            meta = self._conn.execute(
                "SELECT rowid, size FROM files WHERE path=?", (file_path,)
            ).fetchone()
            if meta is None:
                return EditResult(error=f"File '{file_path}' not found")
            if meta['size'] >= _GREP_STREAM_BYTES:
                return self._edit_large(meta, file_path, old_string, new_string, replace_all)
            row = self._get_file(file_path)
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

    def _edit_blocks(self, source, needle):
        """Count left-to-right matches in C, carrying only an unmatched suffix."""
        carry = ""
        width = len(needle)
        # Allow for a decoded block, an unfinished suffix and replacement data at once.
        for block in _blocks(source, self._encoding, _BLOCK_BYTES // 2):
            text = carry + block
            if width == 1:
                yield text, text.count(needle)
                continue
            # The last split field starts after the last non-overlapping hit.
            # rfind alone picks the wrong boundary for repeated prefixes (aaa / aa).
            first = text.find(needle)
            if first < 0:
                count, tail = 0, len(text)
            elif text.find(needle, first + width) < 0:
                count, tail = 1, len(text) - first - width
            else:
                fields = text.split(needle)
                count, tail = len(fields) - 1, len(fields[-1])
                del fields
            keep = min(width - 1, tail)
            stop = len(text) - keep
            carry = text[stop:]
            if stop:
                yield text[:stop], count
        if carry:
            yield carry, 0

    def _write_replaced(self, target, text, hits, old, new, replacement):
        if not hits:
            target.write(text.encode(self._encoding))
        elif hits * len(replacement) <= _BLOCK_BYTES * 2:
            target.write(text.replace(old, new).encode(self._encoding))
        else:
            # Bound memory even when a short needle expands to a large value.
            fields = text.split(old)
            step = max(1, _BLOCK_BYTES // len(replacement))
            for start in range(0, len(fields), step):
                if start:
                    target.write(replacement)
                merged = new.join(fields[start:start+step])
                if merged:
                    target.write(merged.encode(self._encoding))

    def _edit_large(self, meta, path, old, new, replace_all):
        if not old:
            return EditResult(error=perform_string_replacement("", old, new, replace_all))
        with self._conn.blobopen("files", "content", meta["rowid"], readonly=True) as source:
            hits = sum(n for _, n in self._edit_blocks(source, old))
            if not hits:
                if len(old) > 1 and old.endswith("\n"):
                    key = old[:-1]
                    suffix = key.encode(self._encoding)
                    source.seek(max(0, len(source) - len(suffix)))
                    if source.read() == suffix:
                        source.seek(0)
                        count = sum(n for _, n in self._edit_blocks(source, key))
                        if count > 1:
                            return EditResult(error=(
                                "Error: old_string ends with a newline, but the file does not end with a newline. "
                                f"With the trailing newline removed, old_string would appear {count} times in the file. "
                                "Retry with the trailing newline removed and add surrounding context so the match is unique."
                            ))
                        return EditResult(error=perform_string_replacement(key, old, new, replace_all))
                return EditResult(error=perform_string_replacement("", old, new, replace_all))
            if hits > 1 and not replace_all:
                return EditResult(error=(
                    f"Error: String '{old}' appears {hits} times in file. "
                    "Use replace_all=True to replace all instances, or provide a more specific string with surrounding context."
                ))
            replacement = new.encode(self._encoding)
            length = len(source) + hits * (len(replacement) - len(old.encode(self._encoding)))
            # Do not overwrite the source while expanding or shrinking the replacement.
            self._conn.execute("CREATE TEMP TABLE IF NOT EXISTS edit_buffer(body BLOB)")
            self._conn.execute("INSERT INTO edit_buffer(rowid,body) VALUES(1,zeroblob(?))", (length,))
            source.seek(0)
            with self._conn.blobopen("edit_buffer", "body", 1, name="temp") as target:
                for text, count in self._edit_blocks(source, old):
                    self._write_replaced(target, text, count, old, new, replacement)
                if target.tell() != length:
                    raise RuntimeError("Incomplete SQLite edit")
        size = meta["size"] + hits * (len(new.encode("utf-8")) - len(old.encode("utf-8")))
        # A BLOB read from overflow pages can be tagged UTF-8 by SQLite even
        # in a UTF-16 DB. Materialize a native BLOB expression before casting.
        body = "body" if self._encoding == "UTF-8" else "coalesce(substr(body,1),zeroblob(0))"
        self._conn.execute(
            f"UPDATE files SET content=(SELECT CAST({body} AS TEXT) FROM edit_buffer WHERE rowid=1), "
            "size=?, modified_at=? WHERE rowid=?", (size, datetime.now().isoformat(), meta["rowid"])
        )
        self._conn.execute("DELETE FROM edit_buffer WHERE rowid=1")
        return EditResult(path=path, occurrences=hits)

    def _body_batch(self, paths):
        marks = ",".join("?" for _ in paths)
        with self._lock:
            return self._conn.execute(
                f"SELECT path,CASE WHEN size < ? THEN content END AS content "
                f"FROM files WHERE path IN ({marks}) ORDER BY path", (_GREP_STREAM_BYTES, *paths)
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

    def _grep_large(self, path, pattern, output):
        """Return False when an actual hit would exceed the shared result budget."""
        with self._read_snapshot():
            row = self._conn.execute("SELECT rowid FROM files WHERE path = ?", (path,)).fetchone()
            if row is None:
                return True
            with self._conn.blobopen("files", "content", row["rowid"], readonly=True) as blob:
                newline_bytes = len("\n".encode(self._encoding))
                overlap = max(0, len(pattern) - 1)
                tail = ""
                hit = None
                line_bytes = 0
                line, start, position = 1, 0, 0
                # grep uses literal LF, including an empty final line after a trailing LF.
                for block in _blocks(blob, self._encoding):
                    pieces = block.split("\n")
                    for i, piece in enumerate(pieces):
                        if hit is None:
                            window = tail + piece
                            offset = window.find(pattern)
                            if offset >= 0:
                                if output.full():
                                    return False
                                hit = position - len(tail.encode(self._encoding)) + len(window[:offset].encode(self._encoding))
                            tail = window[-overlap:] if overlap else ""
                        continued = position > start
                        size = len(piece.encode(self._encoding))
                        position += size
                        line_bytes += size if self._encoding == "UTF-8" else len(piece.encode("utf-8"))
                        if i == len(pieces) - 1 and blob.tell() < len(blob):
                            continue
                        if hit is not None:
                            if line_bytes > _GREP_RESULT_BYTES:
                                piece = _grep_preview(blob, self._encoding, start, position, hit, pattern)
                                output.truncated = True
                            elif line_bytes > output.remaining:
                                return False
                            elif continued:
                                resume = blob.tell()
                                blob.seek(start)
                                piece = blob.read(position - start).decode(self._encoding)
                                blob.seek(resume)
                            if not output.append(path, line, piece):
                                return False
                        start = position = position + newline_bytes
                        line += 1
                        tail, hit, line_bytes = "", None, 0
        return True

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
        output = _GrepOutput(max_count)
        for row in self._grep_bodies(selected):
            if row['content'] is None:
                if not self._grep_large(row['path'], pattern, output):
                    return GrepResult(matches=output.matches, truncated=True)
            else:
                for line, text in enumerate(row['content'].split("\n"), 1):
                    if pattern in text and not output.append(row['path'], line, text):
                        return GrepResult(matches=output.matches, truncated=True)
        return GrepResult(matches=output.matches, truncated=output.truncated)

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
                self._indexes.clear()
                self._conn.close()
                self._closed = True

    def __enter__(self):
        if self._closed:
            raise RuntimeError('backend is closed')
        return self

    def __exit__(self, *_):
        self.close()
