import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import tracemalloc
import unittest

from deepagents.backends.utils import perform_string_replacement
from sqlitebackend import SQLiteBackend


class LargeEditTests(unittest.TestCase):
    def test_edit_first_line_bounds_peak_and_keeps_tail(self):
        with SQLiteBackend() as db:
            db.write("/large", "MATCH\n" + ("x" * 63 + "\n") * 100000 + "末行")
            db.read("/large", offset=0, limit=1)
            tracemalloc.start()
            try:
                result = db.edit("/large", "MATCH", "改完了")
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertEqual(result.occurrences, 1)
            self.assertLess(peak, 1024 * 1024)
            self.assertIn("改完了", db.read("/large", offset=0, limit=1).file_data["content"])
            self.assertEqual(db.grep("末行").matches[0]["line"], 100002)
            print("6.4 MB edit peak Python bytes:", peak)

    def test_block_boundaries_and_atomic_rejection_match_replacement_contract(self):
        text = "a" * 32766 + "芯片\r\n" + "b" * 270000 + "芯片\r\n末末末"
        with SQLiteBackend() as db:
            db.write("/file", text)
            for key, value, all_hits in [("芯片", "", False), ("末\n", "", False), ("", "Z", True),
                                         ("芯片\r\n", "X", True), ("末末", "🌍", True), ("Xb", "", False)]:
                expected = perform_string_replacement(text, key, value, all_hits)
                result = db.edit("/file", key, value, replace_all=all_hits)
                if isinstance(expected, str):
                    self.assertEqual(result.error, expected)
                else:
                    text, count = expected
                    self.assertEqual(result.occurrences, count)
                self.assertEqual(db.grep("",max_count=None).matches[-1]["text"], text.split("\n")[-1])
                self.assertEqual(db.ls("/").entries[0]["size"], len(text.encode("utf-8")))

    def test_utf16_database_retains_text_across_overflow_pages(self):
        with TemporaryDirectory() as directory:
            path = str(Path(directory, "test.sqlite"))
            connection = sqlite3.connect(path)
            try:
                connection.execute("PRAGMA encoding='UTF-16le'")
                connection.execute("CREATE TABLE seed(id INTEGER)")
            finally:
                connection.close()
            with SQLiteBackend(path) as db:
                db.write("/large", "旧" + "a" * 300000)
                self.assertEqual(db.edit("/large", "旧", "采购").occurrences, 1)
                self.assertEqual(db.grep("采购").matches[0]["text"], "采购" + "a" * 300000)

    def test_dense_overlapping_prefixes_across_blocks_keep_leftmost_nonoverlapping_matches(self):
        text = "芯" + "a" * 300001 + "末"
        with SQLiteBackend() as db:
            db.write("/dense", text)
            result = db.edit("/dense", "aaa", "箱", replace_all=True)
            self.assertEqual(result.occurrences, 100000)
            self.assertEqual(db.grep("末").matches[0]["text"], text.replace("aaa", "箱"))
