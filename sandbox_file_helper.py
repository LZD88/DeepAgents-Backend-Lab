"""Trusted stdlib-only remote file helper source; never accepts source code.

The adapter sends this module's source plus base64 JSON data to Python in the
sandbox. Results are complete JSON envelopes bounded *before* transmission.
"""
import base64
import json
import os
import re
import tempfile
from datetime import datetime, timezone


def encode(result):
    return json.dumps({'version': 1, 'result': result}, ensure_ascii=False, separators=(',', ':'))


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

    def lines(name):
        if os.path.getsize(name) > file_limit:
            fail('File exceeds file byte limit; narrow the search or transfer a smaller file.')
        consumed = 0
        with open(name, 'r', encoding='utf-8', newline=None) as source:
            while True:
                # Bound allocation even for a file consisting of one huge line.
                line = source.readline(budget + 1)
                if not line:
                    return
                line_bytes = len(line.encode('utf-8'))
                consumed += line_bytes
                if consumed > file_limit:
                    fail('File exceeds file byte limit; narrow the search or transfer a smaller file.')
                if line_bytes > budget:
                    fail('One source line exceeds the file response byte limit; shorten the line.')
                yield line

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
        for line in lines(path):
            total += 1
            if total <= offset or stopped:
                continue
            candidate = {'file_data': {'content': ''.join(page) + line, 'encoding': 'utf-8'},
                         'start_line': offset + 1, 'end_line': total,
                         'total_lines': file_limit, 'next_offset': total}
            if len(page) >= limit or not fits(candidate):
                if not page:
                    fail('One source line exceeds the available response budget; shorten the line.')
                stopped = True
            else:
                page.append(line)
        if total == 0:
            return {'file_data': {'content': '', 'encoding': 'utf-8'}}
        if offset >= total:
            fail('Line offset exceeds file length (' + str(total) + ' lines).')
        end = offset + len(page)
        return {'file_data': {'content': ''.join(page), 'encoding': 'utf-8'},
                'total_lines': total, 'start_line': offset + 1, 'end_line': end,
                'next_offset': end if end < total else None}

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
