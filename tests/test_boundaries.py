import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from file_transfer import FileTransferPolicy, TransferDenied
from opensandboxbackend import OpenSandboxBackend, build_file_transfer_tools, main
from sandbox_config import SandboxSettings, owned_sandbox


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.policy = FileTransferPolicy(self.root / 'in', self.root / 'out', max_bytes=16)

    def test_confined_exchange_size_and_no_overwrite(self):
        (self.root / 'in/a.txt').write_bytes(b'hello')
        self.assertEqual(self.policy.read('a.txt'), b'hello')
        path = self.policy.write('nested/a.txt', b'hello')
        self.assertEqual(path.read_bytes(), b'hello')
        with self.assertRaises(TransferDenied): self.policy.write('nested/a.txt', b'changed')
        self.assertEqual(path.read_bytes(), b'hello')
        with self.assertRaises(TransferDenied): self.policy.write('large.txt', b'a' * 17)
        (self.root / 'in/large.txt').write_bytes(b'a' * 17)
        with self.assertRaises(TransferDenied): self.policy.read('large.txt')
        with self.assertRaises(TransferDenied): self.policy.write('a.txt', 'not bytes')

    def test_traversal_sensitive_names_drives_and_outside_paths(self):
        for value in ('../escape.txt', 'nested/../escape.txt', '..\\escape.txt', 'C:relative.txt', 'file.txt:stream',
                      '.env', '.env.local', '.ssh/key', '.ssh /key', '.netrc', 'credentials.json', 'server.pem', 'NUL.txt', str(self.root / 'outside.txt')):
            with self.subTest(value=value), self.assertRaises(TransferDenied): self.policy.path(value, export=True)
        self.assertFalse((self.root / 'escape.txt').exists())

    def test_symlink_denied(self):
        outside = self.root / 'private'
        outside.mkdir()
        (outside / 'secret.txt').write_text('fixture')
        try:
            (self.root / 'in/link').symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest('OS account cannot create symlinks; reparse check tested separately')
        with self.assertRaises(TransferDenied): self.policy.read('link/secret.txt')

    def test_hardlink_denied(self):
        original = self.root / 'original.txt'
        original.write_text('fixture')
        os.link(original, self.root / 'in/hard.txt')
        with self.assertRaises(TransferDenied): self.policy.read('hard.txt')

    def test_reparse_point_denied_without_requiring_windows_privileges(self):
        original = Path.lstat
        # The policy resolves its roots (including Windows 8.3 aliases).
        # Inject against that canonical target, not tempfile's original spelling.
        target = self.policy.import_root / 'junction'
        injected = []
        def lstat(path, *args, **kwargs):
            if path == target:
                injected.append(path)
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
            return original(path, *args, **kwargs)
        with patch.object(Path, 'lstat', lstat), self.assertRaises(TransferDenied):
            self.policy.path('junction/a.txt')
        self.assertTrue(injected, 'reparse fixture must intercept the actual canonical target')

    def test_override_requires_host_configuration_and_is_atomic(self):
        policy = FileTransferPolicy(self.root / 'in', self.root / 'out', max_bytes=16, allow_overwrite=True)
        path = policy.write('a.txt', b'one')
        policy.write('a.txt', b'two')
        self.assertEqual(path.read_bytes(), b'two')
        self.assertEqual(list(path.parent.glob('.transfer-*')), [])

    def test_model_tools_reject_before_reading_remote_and_do_not_leak_exception(self):
        backend = Mock()
        tools = build_file_transfer_tools(backend, self.policy)
        denied = tools[0].invoke({'sandbox_path': '/tmp/a', 'local_path': '../escape'})
        self.assertIn('拒绝', denied)
        backend.download_files.assert_not_called()
        (self.root / 'in/a.txt').write_bytes(b'hello')
        backend.upload_files.return_value = [SimpleNamespace(error=None)]
        self.assertIn('5 字节', tools[1].invoke({'local_path': 'a.txt', 'sandbox_path': '/tmp/a'}))
        backend.upload_files.assert_called_once_with([('/tmp/a', b'hello')])


class SandboxTests(unittest.TestCase):
    def test_environment_and_owned_lifetime(self):
        with patch.dict(os.environ, {'SANDBOX_API_KEY': 'fixture-only', 'SANDBOX_DOMAIN': 'http://127.0.0.1:18080'}, clear=True):
            with patch('sandbox_config.load_environment'):
                settings = SandboxSettings.from_env()
            self.assertEqual(settings.command_timeout_seconds, 120)
            self.assertEqual(settings.connection().domain, settings.domain)
            self.assertNotIn('fixture-only', repr(settings))
        sandbox = Mock()
        with owned_sandbox(lambda: sandbox): pass
        sandbox.kill.assert_called_once()
        sandbox.close.assert_called_once()

    def test_init_failure_cleanup_preserves_primary_error_even_if_kill_fails(self):
        sandbox = Mock()
        sandbox.kill.side_effect = RuntimeError('cleanup fixture')
        with self.assertLogs('sandbox_config', level='WARNING'):
            with self.assertRaisesRegex(ValueError, 'model initialization'):
                with owned_sandbox(lambda: sandbox): raise ValueError('model initialization')
        sandbox.close.assert_called_once()
        with patch('opensandboxbackend.SandboxSettings.from_env', return_value=SimpleNamespace(command_timeout_seconds=10, output_max_bytes=1024)), \
             patch('opensandboxbackend.transfer_policy', return_value=SimpleNamespace(max_bytes=16)), \
             patch('opensandboxbackend.create_sandbox', return_value=sandbox), \
             patch('opensandboxbackend.init_chat_model', side_effect=ValueError('model initialization')):
            with self.assertLogs('sandbox_config', level='WARNING'), self.assertRaisesRegex(ValueError, 'model initialization'): main()
        self.assertEqual(sandbox.close.call_count, 2)

    def test_unknown_exit_timeout_errors_and_bounded_unicode_output(self):
        sandbox = Mock()
        backend = OpenSandboxBackend(sandbox=sandbox, max_output_bytes=256)
        sandbox.commands.run.return_value = SimpleNamespace(exit_code=None, logs=SimpleNamespace(stdout=[SimpleNamespace(text='中文' * 200)], stderr=[]))
        result = backend.execute('fixture')
        self.assertNotEqual(result.exit_code, 0)
        self.assertLessEqual(len(result.output.encode()), 256)
        self.assertTrue(result.truncated)
        self.assertEqual(backend.execute('fixture', timeout=0).exit_code, 1)
        self.assertEqual(sandbox.commands.run.call_count, 1)
        sandbox.commands.run.side_effect = TimeoutError('sensitive fixture detail')
        result = backend.execute('fixture', timeout=1)
        self.assertIn('TimeoutError', result.output)
        self.assertNotIn('sensitive', result.output)

    def test_streamed_download_stops_on_limit_and_batch_errors_preserve_order(self):
        sandbox = Mock()
        closed = []
        def stream(*args, **kwargs):
            try:
                yield b'a' * 12
                yield b'b' * 12
                raise AssertionError('must stop reading')
            finally: closed.append(True)
        sandbox.files.read_bytes_stream.side_effect = stream
        backend = OpenSandboxBackend(sandbox=sandbox, max_file_bytes=16)
        result = backend.download_files(['relative', '/large'])
        self.assertEqual([r.error for r in result], ['invalid_path', 'file_too_large'])
        self.assertEqual(closed, [True])
        result = backend.upload_files([('relative', b'a'), ('/ok', b'ok'), ('/large', b'x' * 17)])
        self.assertEqual([r.error for r in result], ['invalid_path', None, 'file_too_large'])
        entries = sandbox.files.write_files.call_args.args[0]
        self.assertEqual([(e.path, e.data) for e in entries], [('/ok', b'ok')])


if __name__ == '__main__': unittest.main()
