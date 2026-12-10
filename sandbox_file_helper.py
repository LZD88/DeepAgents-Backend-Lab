"""Trusted stdlib-only remote file helper source; never accepts source code.

The adapter sends this module's source plus base64 JSON data to Python in the
sandbox. Results are complete JSON envelopes bounded *before* transmission.
"""
import base64
from contextlib import contextmanager
import errno
import hashlib
import json
import os
import re
import stat
import tempfile
from datetime import datetime, timezone

if os.name == 'nt':
    import msvcrt
else:
    import fcntl


FILE_CHANGED = 'File changed; restart reading from the first page.'
VERSION_PLACEHOLDER = '0' * 64


def version_stat(status):
    return (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)


def encode(result):
    return json.dumps({'version': 1, 'result': result}, ensure_ascii=False, separators=(',', ':'))


@contextmanager
def edit_lock(path):
    # The lock represents the directory entry, which survives os.replace.
    # Resolve aliases of the parent without following the final entry itself.
    directory = os.path.realpath(os.path.dirname(path))
    key = os.path.normcase(os.path.join(directory, os.path.basename(path)))
    user_suffix = '' if os.name == 'nt' else '-' + str(os.geteuid())
    lock_dir = os.path.join(tempfile.gettempdir(), 'deepagents-lab-edit-locks' + user_suffix)
    os.makedirs(lock_dir, mode=0o700, exist_ok=True)
    if os.path.islink(lock_dir):
        raise ValueError('Edit lock directory must not be a symbolic link.')
    directory_status = os.stat(lock_dir, follow_symlinks=False)
    if not stat.S_ISDIR(directory_status.st_mode):
        raise ValueError('Edit lock directory is not a usable directory.')
    if os.name != 'nt':
        if directory_status.st_uid != os.geteuid():
            raise ValueError('Edit lock directory must be owned by the current user.')
        if stat.S_IMODE(directory_status.st_mode) & 0o077:
            raise ValueError(f'Edit lock directory must not be accessible by other users: {lock_dir}')

    lock_path = os.path.join(lock_dir, hashlib.sha256(os.fsencode(key)).hexdigest())
    flags = (os.O_RDWR | os.O_CREAT | getattr(os, 'O_BINARY', 0) |
             getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0))
    descriptor = os.open(lock_path, flags, 0o600)
    try:
        lock_status = os.fstat(descriptor)
        if not stat.S_ISREG(lock_status.st_mode):
            raise ValueError('Edit lock path is not a regular file.')
        if os.name != 'nt':
            if lock_status.st_uid != os.geteuid():
                raise ValueError('Edit lock file must be owned by the current user.')
            os.fchmod(descriptor, 0o600)
    except Exception:
        os.close(descriptor)
        raise
    try:
        lock = os.fdopen(descriptor, 'a+b')
    except Exception:
        os.close(descriptor)
        raise
    # Keep the lock file in place so a waiter always opens the same inode.
    # Closing the descriptor releases the lock even if the process is stopped.
    with lock:
        try:
            if os.name == 'nt':
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                raise ValueError('Unable to acquire the edit lock; the file was not edited.') from error
            raise ValueError('Another edit is in progress; read the file again before retrying.') from None
        yield


def main(request):
    budget = request['budget']
    file_limit = request['file_limit']
    path = request['path']
    operation = request['operation']

    def fits(result):
        return len(encode(result).encode('utf-8')) <= budget

    def fail(message):
        raise ValueError(message)

    def info(name):
        status = os.stat(name, follow_symlinks=False)
        return {'path': name.replace(os.sep, '/'), 'is_dir': os.path.isdir(name),
                'size': status.st_size,
                'modified_at': datetime.fromtimestamp(status.st_mtime, timezone.utc).isoformat()}

    def lines(name, *, digest=None):
        consumed = 0
        # Preserve physical line endings for the digest and the file byte limit.
        with open(name, 'r', encoding='utf-8', newline='' if digest is not None else None) as source:
            initial = os.fstat(source.fileno())
            if initial.st_size > file_limit:
                fail('File exceeds file byte limit; narrow the search or transfer a smaller file.')
            while line := source.readline(budget + 1):
                raw = line.encode('utf-8')
                consumed += len(raw)
                if consumed > file_limit:
                    fail('File exceeds file byte limit; narrow the search or transfer a smaller file.')
                if digest is not None:
                    digest.update(raw)
                if line.endswith(('\r\n', '\r')):
                    line = line.rstrip('\r\n') + '\n'
                    output_bytes = len(raw) - int(raw.endswith(b'\r\n'))
                else:
                    output_bytes = len(raw)
                if output_bytes > budget:
                    fail('One source line exceeds the file response byte limit; shorten the line.')
                yield line
            if digest is not None:
                initial_version = version_stat(initial)
                updated = os.fstat(source.fileno())
                # Windows stat() and fstat() can report different ctime for the same file.
                if (version_stat(updated) != initial_version or updated.st_ctime_ns != initial.st_ctime_ns
                        or version_stat(os.stat(name)) != initial_version):
                    fail(FILE_CHANGED)

    def files(root, depth=0):
        if depth > 128:
            fail('Directory depth exceeds 128; narrow the search root.')
        if os.path.isfile(root):
            yield root
        elif os.path.isdir(root):
            with os.scandir(root) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        yield from files(entry.path, depth + 1)
                    elif entry.is_file(follow_symlinks=False):
                        yield entry.path

    def included(name):
        patterns = request.get('include')
        if patterns is None:
            return True
        relative = os.path.basename(name) if request['basename'] else (
            os.path.basename(name) if os.path.isfile(path) else os.path.relpath(name, path).replace(os.sep, '/'))
        return any(re.match(pattern, relative) for pattern in patterns)

    if operation == 'mkdir':
        result = {'path': path.replace(os.sep, '/')}
        if not fits(result):
            fail('Write acknowledgement exceeds response byte limit.')
        os.makedirs(os.path.dirname(path), exist_ok=True)
        return result

    if operation == 'read':
        offset, limit = max(0, request['offset']), max(0, request['limit'])
        if limit == 0:
            return {'file_data': {'content': '', 'encoding': 'utf-8'}, 'no_lines_requested': True}
        page, total, stopped = [], 0, False
        digest = hashlib.sha256()
        expected_version = request.get('expected_version')
        try:
            for line in lines(path, digest=digest):
                total += 1
                if total <= offset or stopped:
                    continue
                # The final page uses JSON null for next_offset (four bytes).
                candidate = {'file_data': {'content': ''.join(page) + line, 'encoding': 'utf-8'},
                             'start_line': offset + 1, 'end_line': total,
                             'total_lines': file_limit, 'next_offset': max(total, 1000),
                             'file_version': VERSION_PLACEHOLDER}
                if len(page) >= limit or not fits(candidate):
                    stopped = True
                else:
                    page.append(line)
        except FileNotFoundError:
            if expected_version is not None:
                fail(FILE_CHANGED)
            raise

        version = digest.hexdigest()
        if expected_version is not None and version != expected_version:
            fail(FILE_CHANGED)
        if total == 0:
            return {'file_data': {'content': '', 'encoding': 'utf-8'}, 'file_version': version}
        if offset >= total:
            fail('Line offset exceeds file length (' + str(total) + ' lines).')
        if not page:
            fail('One source line exceeds the available response budget; shorten the line.')
        end = offset + len(page)
        return {'file_data': {'content': ''.join(page), 'encoding': 'utf-8'},
                'total_lines': total, 'start_line': offset + 1, 'end_line': end,
                'next_offset': end if end < total else None, 'file_version': version}

    if operation in ('ls', 'glob'):
        result = {'entries' if operation == 'ls' else 'matches': []}
        key = next(iter(result))
        if operation == 'ls':
            def children():
                with os.scandir(path) as entries:
                    for entry in entries:
                        yield entry.path
            candidates = children()
        else:
            candidates = files(path)
        for name in candidates:
            if operation == 'glob' and not included(name):
                continue
            entry = info(name)
            if entry['is_dir']:
                entry['path'] += '/'
            result[key].append(entry)
            if not fits(result):
                fail('Listing exceeds file response byte limit; narrow the directory or glob pattern.')
        result[key].sort(key=(lambda item: item['path']) if operation == 'ls' else
                         (lambda item: item['modified_at']), reverse=operation == 'glob')
        return result

    if operation == 'grep':
        result = {'matches': [], 'truncated': False}
        for name in files(path):
            if not included(name):
                continue
            try:
                for number, line in enumerate(lines(name), 1):
                    text = line.removesuffix('\n')
                    if request['pattern'] not in text:
                        continue
                    maximum = request['max_count']
                    if maximum is not None and len(result['matches']) >= maximum:
                        result['truncated'] = True
                        return result
                    result['matches'].append({'path': name.replace(os.sep, '/'), 'line': number, 'text': text})
                    if not fits(result):
                        result['matches'].pop()
                        if not result['matches']:
                            fail('One matching line exceeds the available response budget; narrow the search.')
                        result['truncated'] = True
                        return result
            except UnicodeDecodeError:
                continue  # Binary files are outside the text grep contract.
        return result

    if operation == 'edit':
        old, new = request['old'], request['new']
        if not old:
            fail('old_string must not be empty.')
        with edit_lock(path):
            if os.path.getsize(path) > file_limit:
                fail('File exceeds file byte limit.')
            with open(path, 'rb') as source:
                original = source.read(file_limit + 1)
            if len(original) > file_limit:
                fail('File exceeds file byte limit.')
            content = original.decode('utf-8')
            variants = [(old, new), (old.replace('\r\n', '\n').replace('\n', '\r\n'), new.replace('\r\n', '\n').replace('\n', '\r\n')),
                        (old.replace('\r\n', '\n'), new.replace('\r\n', '\n'))]
            for before, after in variants:
                occurrences = content.count(before)
                if occurrences:
                    break
            if not occurrences:
                fail('String not found in file; check exact content and EOF newline.')
            if occurrences > 1 and not request['replace_all']:
                fail('String appears multiple times; use replace_all=True or provide unique context.')
            result = {'path': path.replace(os.sep, '/'), 'occurrences': occurrences}
            if not fits(result):
                fail('Edit acknowledgement exceeds response limit; file was not edited.')
            projected_bytes = (len(content.encode('utf-8')) + occurrences *
                               (len(after.encode('utf-8')) - len(before.encode('utf-8'))))
            if projected_bytes > file_limit:
                fail('Edited file exceeds file byte limit; file was not edited.')
            updated = content.replace(before, after)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', newline='',
                                                 dir=os.path.dirname(path), delete=False) as target:
                    temporary = target.name
                    target.write(updated)
                os.chmod(temporary, os.stat(path).st_mode & 0o777)
                os.replace(temporary, path)
                temporary = None
            finally:
                if temporary is not None:
                    os.unlink(temporary)
            return result
    fail('Unsupported file operation.')


def run(request):
    try:
        result = main(request)
    except Exception as error:
        # Do not echo arbitrary paths/content into an unbounded error.
        message = str(error) if isinstance(error, ValueError) else type(error).__name__
        result = {'error': 'File operation failed: ' + message[:120]}
    output = encode(result)
    if len(output.encode('utf-8')) > request['budget']:
        output = encode({'error': 'File response exceeds byte limit; narrow the request.'})
    print(output, end='')
