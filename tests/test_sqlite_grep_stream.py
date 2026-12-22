import tracemalloc
import unittest

from deepagents.backends.utils import grep_matches_from_files
from sqlitebackend import SQLiteBackend


class StreamingGrepTests(unittest.TestCase):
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
