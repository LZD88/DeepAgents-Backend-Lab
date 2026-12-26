"""Index range and bounded candidate regressions on isolated SQLite data."""
import sqlite3
import time
import tracemalloc
import unittest

from deepagents.backends.utils import compile_grep_include_glob
from sqlitebackend import SQLiteBackend


class SQLiteIndexedSearchTests(unittest.TestCase):
    def test_100000_unrelated_paths_use_ranges_and_bounded_memory(self):
        with SQLiteBackend() as backend:
            backend._conn.executemany('INSERT INTO files VALUES (?,?,?,?)',
                (('/unrelated/%06d.txt' % i, 'unrelated', 9, '2026-01-01') for i in range(100000)))
            backend._conn.executemany('INSERT INTO files VALUES (?,?,?,?)',
                (('/notes/%03d.txt' % i, 'needle', 6, '2026-01-01') for i in range(12)))
            backend._conn.commit()
            baseline = backend._conn.execute('EXPLAIN QUERY PLAN SELECT path,size,modified_at FROM files '
                'WHERE path = ? OR substr(path,1,?) = ? ORDER BY path', ('/notes', 7, '/notes/')).fetchall()
            improved = backend._conn.execute('EXPLAIN QUERY PLAN SELECT path,size,modified_at FROM files '
                'WHERE path >= ? AND path < ? ORDER BY path LIMIT ?', ('/notes/', '/notes0', 256)).fetchall()
            self.assertTrue(any('SCAN' in row['detail'] for row in baseline))
            self.assertTrue(all('SEARCH' in row['detail'] for row in improved))
            statements = []
            backend._conn.set_trace_callback(statements.append)
            tracemalloc.start()
            started = time.perf_counter()
            result = backend.grep('needle', '/notes', '*.txt')
            elapsed = time.perf_counter() - started
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            self.assertEqual(len(result.matches), 12)
            self.assertFalse(result.truncated)
            self.assertLessEqual(len(statements), 3)
            self.assertLess(peak, 1024 * 1024)
            print('\nSQLite 100000 unrelated / 12 target: baseline=%s; range=%s; '
                  'queries=%d; peak_bytes=%d; seconds=%.6f' % (
                      [row['detail'] for row in baseline], [row['detail'] for row in improved], len(statements), peak, elapsed))
            statements.clear()
            inferred = backend.grep('needle', '/', 'notes/*.txt')
            self.assertEqual(result.matches, inferred.matches)
            self.assertLessEqual(len(statements), 3)
            statements.clear()
            paths = backend.glob('/notes/*.txt').matches
            self.assertEqual([item['path'] for item in result.matches], [item['path'] for item in paths])
            self.assertLessEqual(len(statements), 2)

    def test_directory_globs_keep_sdk_semantics_and_keyset_order(self):
        with SQLiteBackend(metadata_batch_size=2) as backend:
            names = ['notes', 'notes/01.txt', 'NOTES/02.TXT', 'noteſ/03.txt', 'notes/04.txt',
                     'notes/05.txt', 'notes/06.txt', 'notes2/07.txt', 'notes/.hidden.txt',
                     'notes/deep/08.txt', 'notes//deep/09.txt', r'notes\deep\10.txt',
                     '中文/芯片/规格.txt', 'other/notes/11.txt']
            for name in names:
                backend.write('/work/' + name, 'needle')
            backend.write('/notes/elsewhere.txt', 'needle')
            for pattern in ('notes/*.txt', '/notes/**', 'notes/deep/*.txt', '中文/芯片/*.txt',
                            '{notes,notes2}/*.txt', '*/notes/*.txt', '*.txt'):
                with self.subTest(pattern=pattern):
                    include = compile_grep_include_glob(pattern)
                    expected = sorted('/work/' + name for name in names if include(name))
                    result = backend.grep('needle', '/work/', pattern)
                    self.assertEqual([m['path'] for m in result.matches], expected)
                    self.assertEqual(sorted(m['path'] for m in backend.glob(pattern, 'work').matches), expected)
            limited = backend.grep('needle', '/work', 'notes/*.txt', max_count=2)
            self.assertTrue(limited.truncated)
            self.assertEqual(len(limited.matches), 2)

    def test_keyset_batches_and_early_exit_read_only_needed_bodies(self):
        with SQLiteBackend(metadata_batch_size=4) as backend:
            for number in range(18):
                backend.write('/notes/%02d.txt' % number, 'needle' if number < 3 else 'no')
            statements = []
            backend._conn.set_trace_callback(statements.append)
            result = backend.grep('needle', '/notes', max_count=2)
            self.assertTrue(result.truncated)
            self.assertEqual(len(result.matches), 2)
            self.assertLessEqual(len(statements), 3)
            statements.clear()
            exact = backend.grep('needle', '/notes', max_count=3)
            self.assertFalse(exact.truncated)
            self.assertEqual(len(exact.matches), 3)
            self.assertLessEqual(len(statements), 11)

    def test_list_skips_deep_descendants_and_preserves_neighboring_paths(self):
        with SQLiteBackend() as backend:
            backend._conn.executemany("INSERT INTO files VALUES (?,?,?,?)",
                (("/目录/芯片/板卡/%04d.txt" % i, "abc", 3, "2026-01-01") for i in range(5000)))
            backend._conn.commit()
            for path in ("/目录/芯片", "/目录/芯片0", "/目录/芯片0/规格.txt", "/目录2/其他.txt"):
                backend.write(path, "x")
            queries = []
            backend._conn.set_trace_callback(queries.append)
            entries = backend.ls("/目录").entries
            backend._conn.set_trace_callback(None)
            self.assertEqual([(item["path"], item["is_dir"]) for item in entries], [
                ("/目录/芯片", False), ("/目录/芯片/", True),
                ("/目录/芯片0", False), ("/目录/芯片0/", True)])
            self.assertEqual(entries[2]["size"], 1)
            print("SQLite ls 5000 descendants, queries:", len(queries))
            self.assertLessEqual(len(queries), 3)
            self.assertEqual(len(backend.glob("**/*.txt", "/目录/芯片").matches), 5000)

    def test_grep_batches_5000_small_files_and_keeps_path_order(self):
        with SQLiteBackend() as backend:
            backend._conn.executemany("INSERT INTO files VALUES (?,?,?,?)",
                (("/notes/%04d.txt" % i, "hit" if i % 251 == 0 else "abc", 3, "2026-01-01")
                 for i in reversed(range(5000))))
            backend._conn.commit()
            queries = 0

            def count(_):
                nonlocal queries
                queries += 1

            backend._conn.set_trace_callback(count)
            self.assertEqual(backend.grep("absent", "/notes").matches, [])
            backend._conn.set_trace_callback(None)
            print("SQLite 5000 small files, no hit, queries:", queries)
            self.assertLessEqual(queries, 50)
            result = backend.grep("hit", "/notes", "*.txt", max_count=5)
            self.assertEqual([item["path"] for item in result.matches],
                             ["/notes/%04d.txt" % (i * 251) for i in range(5)])
            self.assertTrue(result.truncated)

    def test_grep_stops_before_next_large_file_batch(self):
        with SQLiteBackend() as backend:
            backend.write("/a.txt", "needle\nneedle")
            backend.write("/b.txt", "b" * (1024 * 1024))
            sizes = []

            def observe(value):
                sizes.append(len(value))
                return value.decode("utf-8")

            backend._conn.text_factory = observe
            result = backend.grep("needle", "/", max_count=1)
            self.assertTrue(result.truncated)
            self.assertLess(max(sizes), 1024 * 1024)
            self.assertEqual(backend.grep("absent", "/").matches, [])
            self.assertLess(max(sizes), 1024 * 1024)

    def test_root_unicode_exact_file_and_similar_prefix_glob_contract(self):
        with SQLiteBackend(metadata_batch_size=2) as backend:
            for path in ['/notes/a.txt', '/notes/deep/b.txt', '/notes2/c.txt', '/中文/文件.txt', '/notes']:
                backend.write(path, 'needle')
            self.assertEqual({m['path'] for m in backend.grep('needle', '/notes').matches},
                             {'/notes', '/notes/a.txt', '/notes/deep/b.txt'})
            self.assertEqual([m['path'] for m in backend.grep('needle', '/中文').matches], ['/中文/文件.txt'])
            self.assertEqual(len(backend.grep('needle', '/').matches), 5)
            self.assertEqual(len(backend.grep('needle', '/notes/a.txt', '*.txt').matches), 1)
            self.assertEqual({m['path'] for m in backend.glob('**/*.txt', '/notes').matches},
                             {'/notes/a.txt', '/notes/deep/b.txt'})
            self.assertIsNotNone(backend.glob('../*.txt', '/notes').error)
            self.assertIsNotNone(backend.grep('needle', '/notes', '../*.txt').error)
            self.assertEqual(backend.grep('needle', '/absent').matches, [])


if __name__ == '__main__':
    unittest.main()
