"""Common file contract; no model/server. Sandbox transport executes SDK fixture scripts locally."""
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from typing import Annotated, TypedDict
import unittest

from deepagents.backends import StateBackend
from langgraph.graph import StateGraph
from opensandboxbackend import OpenSandboxBackend
from sqlitebackend import SQLiteBackend


class Files(TypedDict):
    files: Annotated[dict, lambda a, b: {**a, **b}]


class FakeSandbox:
    """Only trusted SDK-generated Python commands are supported; not an arbitrary shell."""
    id = 'contract-fixture'
    def __init__(self, root):
        self.root = Path(root)
        self.files = self
        self.commands = self
        self.raw_outputs = []

    def target(self, path):
        target = self.root / path.lstrip('/')
        if not target.resolve().is_relative_to(self.root.resolve()): raise ValueError('fixture path escape')
        return target

    def write_files(self, entries):
        for entry in entries:
            path = self.target(entry.path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(entry.data if isinstance(entry.data, bytes) else entry.data.encode())

    def read_bytes_stream(self, path, **_):
        with self.target(path).open('rb') as source:
            while chunk := source.read(8192): yield chunk

    def run(self, command, opts=None):
        args = shlex.split(command)
        if args[:2] != ['python3', '-c']:
            raise AssertionError('contract fixture supports SDK Python helpers only')
        script = args[2]
        # This fake executes trusted Python helper payloads directly, not a
        # POSIX shell. Keep embedded comment quotes in the glob-grep helper.
        if command.endswith('" 2>/dev/null'):
            script = command[len('python3 -c "'):-len('" 2>/dev/null')]
            script = script.replace('\\\\', '\\').replace('\\"', '"')
        def remap(match):
            data = base64.b64decode(match.group(1)).decode()
            if data.startswith('/'):
                return "b64decode('" + base64.b64encode(str(self.target(data)).encode()).decode() + "')"
            return match.group(0)
        script = re.sub(r"b64decode\('([^']*)'\)", remap, script)
        stdin = None
        if "__DEEPAGENTS_EDIT_EOF__" in command:
            encoded = command.split("'__DEEPAGENTS_EDIT_EOF__'\n", 1)[1].split('\n', 1)[0]
            payload = json.loads(base64.b64decode(encoded))
            payload['path'] = str(self.target(payload['path']))
            stdin = base64.b64encode(json.dumps(payload).encode())
        result = subprocess.run([sys.executable, '-c', script], cwd=self.root, capture_output=True, timeout=5,
                                input=stdin, env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
        output = result.stdout.decode('utf-8')
        self.raw_outputs.append(output)
        def virtual(value):
            if isinstance(value, str) and value.replace('\\', '/').startswith(str(self.root).replace('\\', '/')):
                return value[len(str(self.root)):].replace('\\', '/')
            if isinstance(value, dict): return {k: virtual(v) for k, v in value.items()}
            if isinstance(value, list): return [virtual(v) for v in value]
            return value
        try: output = json.dumps(virtual(json.loads(output)), ensure_ascii=False, separators=(',', ':'))
        except ValueError:
            output = output.replace(str(self.root), '')
            output = re.sub(r'(?m)^([^\x00\n]*)\x00', lambda m: m.group(1).replace('\\', '/') + '\x00', output)
        return SimpleNamespace(exit_code=result.returncode, logs=SimpleNamespace(stdout=[SimpleNamespace(text=output)], stderr=[SimpleNamespace(text=result.stderr.decode('utf-8'))]))


def common_contract(test, backend):
    test.assertIsNotNone(backend.read('/notes/missing.txt').error)
    test.assertIsNone(backend.write('/notes/plan.txt', 'alpha\nbeta\nbeta').error)
    read = backend.read('/notes/plan.txt', offset=1, limit=1)
    test.assertIsNone(read.error)
    test.assertEqual(read.file_data['content'].splitlines(), ['beta'])
    test.assertIsNotNone(backend.edit('/notes/plan.txt', 'missing', 'gamma').error)
    test.assertIsNotNone(backend.edit('/notes/plan.txt', 'beta', 'gamma').error)
    edited = backend.edit('/notes/plan.txt', 'beta', 'gamma', replace_all=True)
    test.assertIsNone(edited.error)
    test.assertEqual(edited.occurrences, 2)
    test.assertIn('gamma', backend.read('/notes/plan.txt').file_data['content'])
    test.assertEqual([f['path'] for f in backend.ls('/notes').entries], ['/notes/plan.txt'])
    test.assertEqual([f['path'] for f in backend.glob('*.txt', '/notes').matches], ['/notes/plan.txt'])
    found = backend.grep('gamma', '/notes', '**/*.txt', max_count=1)
    test.assertIsNone(found.error)
    test.assertEqual(len(found.matches), 1)
    test.assertEqual(found.matches[0]['path'], '/notes/plan.txt')
    test.assertTrue(found.truncated)


class BackendContractTests(unittest.TestCase):
    def test_state_backend_inside_real_graph(self):
        backend = StateBackend()
        graph = StateGraph(Files)
        def check(_):
            common_contract(self, backend)
            return {}
        graph.add_node('check', check)
        graph.set_entry_point('check')
        graph.set_finish_point('check')
        graph.compile().invoke({'files': {}})

    def test_sqlite_contract_and_durable_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / 'files.db')
            with SQLiteBackend(database) as backend: common_contract(self, backend)
            with SQLiteBackend(database) as backend:
                self.assertIn('gamma', backend.read('/notes/plan.txt').file_data['content'])
                self.assertIsNotNone(backend.write('/notes/plan.txt', 'overwrite').error)

    def test_sqlite_continuation_detects_edits_from_another_connection(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / 'files.db')
            with SQLiteBackend(database) as reader, SQLiteBackend(database) as writer:
                path = '/notes/paged.txt'
                self.assertIsNone(writer.write(path, 'old\nsecond\nthird').error)
                first = reader.read(path, limit=1)
                self.assertIsNone(first.error)
                self.assertRegex(first.file_version, r'^[0-9a-f]{64}$')
                self.assertEqual(first.next_offset, 1)

                second = asyncio.run(reader.aread(
                    path, offset=first.next_offset, limit=1, expected_version=first.file_version,
                ))
                self.assertIsNone(second.error)
                self.assertEqual(second.file_version, first.file_version)
                self.assertEqual(second.file_data['content'], 'second\n')

                self.assertIsNone(writer.edit(path, 'old', 'new').error)
                stale = reader.read(
                    path, offset=first.next_offset, limit=1, expected_version=first.file_version,
                )
                self.assertIn('File changed', stale.error)
                self.assertIn('first page', stale.error)
                self.assertIsNone(stale.file_data)
                self.assertIsNone(stale.next_offset)

                restarted = reader.read(path, limit=1)
                self.assertIsNone(restarted.error)
                self.assertNotEqual(restarted.file_version, first.file_version)
                self.assertEqual(restarted.file_data['content'], 'new\n')

    def test_file_contract_preserves_binary_content_and_result_order(self):
        root = Path(__file__).resolve().parents[1]
        manifest = json.loads((root / "contracts/platform.json").read_text(encoding="utf-8"))
        operations = manifest["provides"]["sandbox.files"]["operations"]
        with tempfile.TemporaryDirectory() as directory:
            backend = OpenSandboxBackend(sandbox=FakeSandbox(directory))
            paths = ["/part.bin", "relative", "/empty"]
            payload = b"\xff\x00\x8a"
            supported = {name: getattr(backend, name) for name in operations}
            upload, download = supported["upload_files"], supported["download_files"]
            uploads = upload(list(zip(paths, [payload, b"a", b""], strict=True)))
            downloads = download(paths)
            for results in (uploads, downloads):
                self.assertEqual([r.path for r in results], paths)
                self.assertEqual([r.error for r in results], [None, "invalid_path", None])
            self.assertEqual([r.content for r in downloads], [payload, None, b""])

    def test_opensandbox_adapter_against_fake_transport(self):
        with tempfile.TemporaryDirectory() as directory:
            common_contract(self, OpenSandboxBackend(sandbox=FakeSandbox(directory)))

    def test_sqlite_prefilters_path_and_glob_before_reading_bodies(self):
        with SQLiteBackend() as backend:
            backend.write('/notes/a.txt', 'needle\nneedle')
            backend.write('/notes/skip.bin', 'excluded binary')
            backend.write('/unrelated/b.txt', 'excluded directory')
            bodies = []

            def track_text(value):
                text = value.decode('utf-8')
                if text in {'needle\nneedle', 'excluded binary', 'excluded directory'}:
                    bodies.append(text)
                return text

            backend._conn.text_factory = track_text
            result = backend.grep('needle', '/notes', '*.txt', max_count=1)
            self.assertEqual(len(result.matches), 1)
            self.assertTrue(result.truncated)
            self.assertEqual(bodies, ['needle\nneedle'])
            bodies.clear()
            self.assertEqual(len(backend.glob('*.txt', '/notes').matches), 1)
            self.assertEqual(bodies, [])
            self.assertIsNotNone(backend.grep('x', '/', '../*').error)

    def test_multiple_sqlite_connections_do_not_lose_edits_or_create_twice(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / 'files.db')
            a, b = SQLiteBackend(database), SQLiteBackend(database)
            try:
                with ThreadPoolExecutor(2) as pool:
                    results = list(pool.map(lambda backend: backend.write('/shared.txt', 'A B'), [a, b]))
                self.assertEqual(sum(r.error is None for r in results), 1)
                with ThreadPoolExecutor(2) as pool:
                    first = pool.submit(a.edit, '/shared.txt', 'A', 'alpha')
                    second = pool.submit(b.edit, '/shared.txt', 'B', 'beta')
                    self.assertIsNone(first.result().error)
                    self.assertIsNone(second.result().error)
                self.assertEqual(a.read('/shared.txt').file_data['content'], 'alpha beta')
            finally:
                a.close(); b.close(); a.close()
            with self.assertRaises(sqlite3.ProgrammingError): a.read('/shared.txt')


if __name__ == '__main__': unittest.main()
