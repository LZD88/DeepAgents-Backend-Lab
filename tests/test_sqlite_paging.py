"""Exercise paginated reads against real SQLite storage and the DeepAgents contract."""
import hashlib
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import tracemalloc
import unittest

from deepagents.backends.utils import slice_read_response
from sqlitebackend import SQLiteBackend


class SQLitePagingTests(unittest.TestCase):
    def test_large_pages_have_bounded_memory_and_keep_the_content_hash(self):
        content = ('x' * 63 + '\n') * 100000
        with SQLiteBackend() as db:
            db.write('/large', content)
            # Measure physical API reads on real SQLite without replacing the backend.
            reads = []
            def observe(frame, event, method):
                if (event == "c_call" and method.__name__ == "read"
                        and isinstance(getattr(method, "__self__", None), sqlite3.Blob)):
                    reads.append(method.__self__.tell())

            previous = sys.getprofile()
            tracemalloc.start()
            try:
                first = db.read('/large', limit=10)
                self.assertIsNone(db.write('/other', 'old').error)
                self.assertIsNone(db.edit('/other', 'old', 'new').error)
                sys.setprofile(observe)
                last = db.read('/large', 99990, 10, expected_version=first.file_version)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                sys.setprofile(previous)
                tracemalloc.stop()
            self.assertTrue(reads)
            self.assertGreater(min(reads), len(content) // 2, 'a continuation must not rescan the prefix')
            self.assertLess(peak, 2 * 1024 * 1024)
            self.assertEqual(first.file_version, hashlib.sha256(content.encode()).hexdigest())
            self.assertEqual(first.total_lines, 100000)
            self.assertEqual(first.next_offset, 10)
            self.assertEqual(last.file_data['content'], content[-640:])
            self.assertIsNone(last.next_offset)
            print(f'6.4 MB, first and last 10 lines: {peak} peak Python bytes')

    def test_split_unicode_and_line_endings_match_public_read_contract(self):
        samples = ['', ' \t\r\n', 'a\nb\rc\r\nd\x85e\u2028f\u2029g\v\f\x1c\x1d\x1e',
                   'x' * 32767 + '\r\n甲\n' + '🙂' * 20000 + '\r尾',
                   ('中文🙂\r\n' * 7000) + 'end']
        with SQLiteBackend() as db:
            for number, content in enumerate(samples):
                path = '/' + str(number)
                db.write(path, content)
                for offset, limit in [(-1, 1), (0, 0), (1, 2), (2, 1), (3, 20), (6999, 3), (8000, 1)]:
                    with self.subTest(number=number, offset=offset, limit=limit):
                        expected = slice_read_response({'content': content, 'encoding': 'utf-8'}, offset, limit)
                        actual = db.read(path, offset, limit)
                        self.assertEqual(actual.error, expected.error)
                        if not expected.error:
                            self.assertEqual(actual.file_data['content'], expected.file_data['content'])
                            self.assertEqual(actual.total_lines, expected.total_lines)
                            self.assertEqual(actual.next_offset, expected.next_offset)
                            self.assertEqual(actual.no_lines_requested, expected.no_lines_requested)

    def test_local_same_length_edit_rejects_old_version(self):
        with SQLiteBackend() as db:
            db.write('/a', 'first\nold')
            first = db.read('/a', limit=1)
            self.assertIsNone(db.edit('/a', 'old', 'new').error)
            stale = db.read('/a', 1, 1, expected_version=first.file_version)
            self.assertIsNotNone(stale.error)
            self.assertEqual(db.read('/a', 1, 1).file_data['content'], 'new')

    def test_legacy_file_detects_external_change_even_when_metadata_matches(self):
        with TemporaryDirectory() as directory, closing(sqlite3.connect(Path(directory, 'old.db'))) as writer:
            writer.execute('CREATE TABLE files(path TEXT PRIMARY KEY, content TEXT NOT NULL, '
                           'size INTEGER NOT NULL, modified_at TEXT NOT NULL)')
            with writer:
                writer.execute('INSERT INTO files VALUES (?,?,?,?)', ('/a', 'one\ntwo', 7, '2026-01-01'))
            with SQLiteBackend(str(Path(directory, 'old.db'))) as db:
                for tail in ('new', 'end'):
                    first = db.read('/a', limit=1)
                    with writer:
                        writer.execute('UPDATE OR IGNORE files SET content=? WHERE path=?', ('one\n' + tail, '/a'))
                    stale = db.read('/a', 1, 1, expected_version=first.file_version)
                    self.assertIsNotNone(stale.error)
                    self.assertEqual(db.read('/a', 1, 1).file_data['content'], tail)
