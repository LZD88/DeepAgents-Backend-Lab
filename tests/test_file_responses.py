"""Structured file transport regressions; executes the real trusted helper."""
import json
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from opensandboxbackend import OpenSandboxBackend
from sandbox_file_helper import main as file_operation
from test_backend_contract import FakeSandbox


class FileResponseTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.sandbox = FakeSandbox(self.directory.name)
        self.backend = OpenSandboxBackend(sandbox=self.sandbox)

    def assert_wire_bounded(self, maximum=65536):
        for output in self.sandbox.raw_outputs:
            self.assertLessEqual(len(output.encode('utf-8')), maximum)
            self.assertEqual(json.loads(output)['version'], 1)

    def test_107999_bytes_1000_lines_read_all_pages_without_loss(self):
        content = '\n'.join(['x' * 107] * 1000)
        self.assertEqual(len(content.encode()), 107999)
        self.assertIsNone(self.backend.write('/large.txt', content).error)
        offset, pages, version = 0, [], None
        while True:
            result = self.backend.read('/large.txt', offset, 2000, expected_version=version)
            self.assertIsNone(result.error)
            if version is None:
                self.assertRegex(result.file_version, r'^[0-9a-f]{64}$')
                version = result.file_version
            self.assertEqual(result.file_version, version)
            self.assertEqual(result.total_lines, 1000)
            self.assertEqual(result.start_line, offset + 1)
            pages.append(result.file_data['content'])
            if result.next_offset is None:
                break
            self.assertGreater(result.next_offset, offset)
            offset = result.next_offset
        self.assertGreater(len(pages), 1)
        self.assertEqual(''.join(pages), content)
        self.assert_wire_bounded()

    def test_async_continuation_rejects_a_file_edited_after_the_first_page(self):
        path = '/changing.txt'
        self.assertIsNone(self.backend.write(path, 'old\nsecond\nthird').error)
        first = self.backend.read(path, limit=1)
        self.assertIsNone(first.error)
        self.assertIsNotNone(first.file_version)
        self.assertEqual(first.next_offset, 1)

        # Change content without changing the file size or the number of lines.
        self.assertIsNone(self.backend.edit(path, 'old', 'new').error)
        stale = asyncio.run(self.backend.aread(
            path, offset=first.next_offset, limit=1, expected_version=first.file_version,
        ))
        self.assertIn('File changed', stale.error)
        self.assertIn('first page', stale.error)
        self.assertIsNone(stale.file_data)
        self.assertIsNone(stale.next_offset)

        restarted = self.backend.read(path, limit=1)
        self.assertIsNone(restarted.error)
        self.assertNotEqual(first.file_version, restarted.file_version)
        self.assertEqual(restarted.file_data['content'], 'new\n')
        self.assert_wire_bounded()

    def test_grep_original_505_of_1000_counterexample_reports_truncation(self):
        self.backend.write('/large.txt', '\n'.join(['needle ' + 'x' * 100] * 1000))
        result = self.backend.grep('needle', '/large.txt')
        self.assertIsNone(result.error)
        self.assertGreater(len(result.matches), 0)
        self.assertLess(len(result.matches), 1000)
        self.assertTrue(result.truncated)
        self.assert_wire_bounded()

    def test_multibyte_pages_and_overlong_line_return_valid_results(self):
        content = ('中文🙂' * 40 + '\n') * 800
        self.backend.write('/中文.txt', content)
        result = self.backend.read('/中文.txt')
        self.assertIsNone(result.error)
        self.assertIsNotNone(result.next_offset)
        self.assertTrue(result.file_data['content'].startswith('中文🙂'))
        self.backend.write('/line.txt', '中' * 30000)
        self.assertIn('line', self.backend.read('/line.txt').error)
        self.assertIn('line', self.backend.grep('中', '/line.txt').error)
        self.assert_wire_bounded()

    def test_grep_count_exact_extra_and_zero(self):
        self.backend.write('/small.txt', '中\n中')
        exact = self.backend.grep('中', '/small.txt', max_count=2)
        self.assertEqual(len(exact.matches), 2)
        self.assertFalse(exact.truncated)
        self.assertTrue(self.backend.grep('中', '/small.txt', max_count=1).truncated)
        zero = self.backend.grep('中', '/small.txt', max_count=0)
        self.assertEqual(zero.matches, [])
        self.assertTrue(zero.truncated)

    def test_exact_serialized_response_budget_is_allowed(self):
        self.backend.write('/small.txt', 'needle')
        self.backend.grep('needle', '/small.txt')
        exact_size = len(self.sandbox.raw_outputs[-1].encode('utf-8'))
        # Use enough path characters to make the envelope exceed minimum 256.
        path = '/' + 'a' * 180 + '.txt'
        self.backend.write(path, 'needle')
        self.backend.grep('needle', path)
        exact_size = len(self.sandbox.raw_outputs[-1].encode('utf-8'))
        self.assertGreaterEqual(exact_size, 256)
        exact = OpenSandboxBackend(sandbox=self.sandbox, max_output_bytes=exact_size)
        self.assertFalse(exact.grep('needle', path).truncated)
        below = OpenSandboxBackend(sandbox=self.sandbox, max_output_bytes=exact_size - 1)
        self.assertIsNotNone(below.grep('needle', path).error)
        self.assertLessEqual(len(self.sandbox.raw_outputs[-1].encode()), exact_size - 1)

    def test_large_listing_and_glob_are_explicit_errors(self):
        for number in range(700):
            target = self.sandbox.target('/many/' + str(number) + '-' + '文' * 30 + '.txt')
            target.parent.mkdir(exist_ok=True)
            target.write_text('a', encoding='utf-8')
        self.assertIn('narrow', self.backend.ls('/many').error)
        self.assertIn('narrow', self.backend.glob('*.txt', '/many').error)
        self.assert_wire_bounded()

    def test_one_large_entry_and_inline_request_limits_are_explicit(self):
        target = self.sandbox.target('/' + 'a' * 180 + '.txt')
        target.write_text('a', encoding='utf-8')
        small = OpenSandboxBackend(sandbox=self.sandbox, max_output_bytes=256)
        self.assertIsNotNone(small.ls('/').error)
        self.assertLessEqual(len(self.sandbox.raw_outputs[-1].encode('utf-8')), 256)
        self.backend.write('/small.txt', 'alpha')
        calls = len(self.sandbox.raw_outputs)
        self.assertIn('32 KiB', self.backend.edit('/small.txt', 'alpha', 'x' * 32768).error)
        self.assertEqual(len(self.sandbox.raw_outputs), calls)
        self.assertEqual(self.sandbox.target('/small.txt').read_text(), 'alpha')

    def test_accidental_transport_truncation_is_never_complete_success(self):
        self.backend.write('/small.txt', 'alpha')
        original = self.sandbox.run
        def truncated(command, opts=None):
            result = original(command, opts)
            result.logs.stdout[0].text = result.logs.stdout[0].text[:30]
            return result
        self.sandbox.run = truncated
        for result in (self.backend.read('/small.txt'), self.backend.grep('alpha', '/small.txt'),
                       self.backend.glob('*.txt'), self.backend.ls('/')):
            self.assertIsNotNone(result.error)
        edited = self.backend.edit('/small.txt', 'alpha', 'beta')
        self.assertIn('outcome is unknown', edited.error)
        self.assertEqual(self.sandbox.target('/small.txt').read_text(), 'beta')

    def test_payload_is_data_and_large_edit_is_refused_before_mutation(self):
        content = "a'\"; $(echo injected)\n中文"
        path = "/quoted'file.txt"
        self.assertIsNone(self.backend.write(path, content).error)
        self.assertEqual(self.backend.read(path).file_data['content'], content)
        self.assertIsNone(self.backend.edit(path, '中文', '结果').error)
        self.assertIsNotNone(self.backend.glob('../*').error)
        small = OpenSandboxBackend(sandbox=self.sandbox, max_file_bytes=100)
        small.write('/repeat.txt', 'a' * 100)
        self.assertIsNotNone(small.edit('/repeat.txt', 'a', 'b' * 50, True).error)
        self.assertEqual(self.sandbox.target('/repeat.txt').read_text(), 'a' * 100)

    def test_async_methods_share_bounded_protocol_and_parent_creation(self):
        async def exercise():
            self.assertIsNone((await self.backend.awrite('/nested/large.txt', ('needle ' + '中' * 40 + '\n') * 1000)).error)
            read = await self.backend.aread('/nested/large.txt')
            self.assertIsNone(read.error)
            self.assertIsNotNone(read.next_offset)
            self.assertTrue((await self.backend.agrep('needle', '/nested')).truncated)
            self.assertIsNone((await self.backend.aedit('/nested/large.txt', 'needle', 'found', True)).error)
            self.assertEqual(len((await self.backend.als('/nested')).entries), 1)
            self.assertEqual(len((await self.backend.aglob('*.txt', '/nested')).matches), 1)
        asyncio.run(exercise())
        self.assert_wire_bounded()

    def test_edit_contention_is_reported_across_helper_processes(self):
        self.assertIsNone(self.backend.write('/shared.txt', 'A B').error)
        target = self.sandbox.target('/shared.txt')
        independent = OpenSandboxBackend(sandbox=FakeSandbox(self.directory.name))
        replacing, release = Event(), Event()
        replace = os.replace

        def delayed_replace(source, destination):
            replacing.set()
            if not release.wait(timeout=10):
                raise TimeoutError('fixture did not resume the edit')
            return replace(source, destination)

        request = {'operation': 'edit', 'path': str(target), 'budget': 65536,
                   'file_limit': 1024, 'old': 'A', 'new': 'alpha', 'replace_all': False}
        # Pause an actual edit before its atomic replacement. The sync and
        # async calls each start their own process against that same entry.
        with ThreadPoolExecutor(max_workers=1) as executor, patch('sandbox_file_helper.os.replace', delayed_replace):
            first = executor.submit(file_operation, request)
            try:
                self.assertTrue(replacing.wait(timeout=5))
                sync_result = self.backend.edit('/shared.txt', 'A', 'lost')
                async_result = asyncio.run(independent.aedit('/./shared.txt', 'B', 'beta'))
                self.assertIn('Another edit is in progress', sync_result.error)
                self.assertIn('Another edit is in progress', async_result.error)
                self.assertEqual(target.read_text(encoding='utf-8'), 'A B')
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5)['occurrences'], 1)
        self.assertIsNone(asyncio.run(independent.aedit('/shared.txt', 'B', 'beta')).error)
        self.assertEqual(target.read_text(encoding='utf-8'), 'alpha beta')


if __name__ == '__main__':
    unittest.main()
