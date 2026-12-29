import tracemalloc
import unittest

from deepagents.backends.utils import grep_matches_from_files
from sqlitebackend import SQLiteBackend


class StreamingGrepTests(unittest.TestCase):
    def test_long_line_previews_cross_block_hit_without_materializing_the_line(self):
        with SQLiteBackend() as db:
            # The first character of the match straddles a 32 KiB block boundary.
            before = "x" * (2 * 1024 * 1024 - 1)
            db.write("/long", before + "采购比价" + "尾" * 700000 + "\n采购比价")
            tracemalloc.start()
            try:
                result = db.grep("采购比价")
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertTrue(result.truncated)
            first, second = result.matches
            self.assertIn("x采购比价尾", first["text"])
            self.assertLessEqual(len(first["text"].encode("utf-8")), 8192)
            self.assertEqual(second, {"path": "/long", "line": 2, "text": "采购比价"})
            self.assertLess(peak, 1024 * 1024)

    def test_utf8_budget_spans_files_and_exact_fit_does_not_truncate(self):
        with SQLiteBackend() as db:
            db.write("/a", "芯" * 300000)
            db.write("/b", "芯" + "b" * (1024 * 1024 - 900003))
            exact = db.grep("芯")
            self.assertFalse(exact.truncated)
            self.assertEqual(sum(len(m["text"].encode()) for m in exact.matches), 1024 * 1024)
            db.write("/c", "芯")
            limited = db.grep("芯")
            self.assertTrue(limited.truncated)
            self.assertEqual(limited.matches, exact.matches)

    def test_first_match_only_keeps_memory_bounded_even_without_an_extra_hit(self):
        with SQLiteBackend() as db:
            db.write('/large.txt', 'MATCH\n' + ('x' * 63 + '\n') * 100000)
            tracemalloc.start()
            try:
                result = db.grep('MATCH', glob='large.txt', max_count=1)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertFalse(result.truncated)
            self.assertEqual(result.matches, [{'path': '/large.txt', 'line': 1, 'text': 'MATCH'}])
            self.assertLess(peak, 1024 * 1024)
            print('6.4 MB grep peak Python bytes:', peak)

    def test_large_file_matches_public_contract_for_boundaries_and_limits(self):
        with SQLiteBackend() as db:
            text = 'a' * 32766 + '芯片\r\n' + 'b' * 300000 + '芯片\nend\n'
            files = {'/a': {'content': '芯片'}, '/b': {'content': text}, '/c': {'content': '芯片'}}
            for path, file in files.items():
                db.write(path, file['content'])
            for query, limit in [('芯片', 1), ('芯片', 3), ('芯片', 4), ('片\r', 0), ('a芯片', 1), ('', None)]:
                expected = grep_matches_from_files(files, query, max_count=limit)
                result = db.grep(query, max_count=limit)
                self.assertEqual(result.truncated, expected.truncated)
                self.assertEqual(result.matches, expected.matches)
