"""Exercise check orchestration offline without counting it as VM evidence."""

from datetime import timedelta
from io import StringIO
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from opensandbox.exceptions import SandboxApiException

from opensandbox_vm_check import (
    CheckFailure, atomic_write_json, check_paging, check_timeout, main, run_vm_check, verify_termination,
    write_signed_evidence,
)
from evidence_signing import generate_keypair, load_private_key, resolve_signed_bundle
from opensandboxbackend import OpenSandboxBackend
from sandbox_config import SandboxSettings
from test_backend_contract import FakeSandbox


class VmCheckTests(unittest.TestCase):
    def setUp(self):
        self.settings = SandboxSettings('http://127.0.0.1:9', 'fixture-key', 'fixture-image', 60, 30, 65536)

    def evidence_repo(self, root):
        repo = root / 'repo'
        repo.mkdir()
        def git(*args):
            return subprocess.run(
                ['git', '-C', str(repo), '-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                 '-c', 'commit.gpgsign=false', *args], check=True, capture_output=True, text=True,
            ).stdout.strip()
        git('init', '-q')
        source = repo / 'opensandbox_vm_check.py'
        source.write_text('version = 1\n', encoding='utf-8')
        git('add', source.name)
        git('commit', '-qm', 'initial')
        self.enterContext(patch('opensandbox_vm_check.__file__', str(source)))
        return source, git

    def test_paging_check_exercises_the_real_file_protocol(self):
        with tempfile.TemporaryDirectory() as root:
            evidence = check_paging(OpenSandboxBackend(sandbox=FakeSandbox(root)))
        self.assertEqual(evidence['lines'], 1000)
        self.assertGreater(evidence['bytes'], 64 * 1024)
        self.assertGreater(evidence['pages'], 1)

    def test_failed_check_still_cleans_up_and_does_not_publish_raw_error(self):
        sandbox = SimpleNamespace(id='private-sandbox-id', kill=Mock(), close=Mock())
        with patch('opensandbox_vm_check.create_sandbox', return_value=sandbox), \
                patch('opensandbox_vm_check.check_paging', side_effect=RuntimeError('private detail')), \
                patch('opensandbox_vm_check.verify_termination', return_value='not_found') as verify:
            report = run_vm_check(self.settings)
        self.assertEqual(report['status'], 'failed')
        self.assertEqual(report['failure'], {'phase': 'paging', 'code': 'RuntimeError'})
        self.assertEqual(report['cleanup']['status'], 'confirmed')
        self.assertNotIn('private', str(report))
        sandbox.kill.assert_called_once_with()
        sandbox.close.assert_called_once_with()
        verify.assert_called_once_with(self.settings, sandbox.id)

    def test_termination_requires_gone_or_terminal_api_state(self):
        manager = Mock()
        manager.get_sandbox_info.side_effect = [
            SimpleNamespace(status=SimpleNamespace(state='Terminating')),
            SandboxApiException('removed', status_code=404),
        ]
        with patch('opensandbox_vm_check.SandboxManagerSync.create', return_value=manager) as create, \
                patch('opensandbox_vm_check.sleep'):
            self.assertEqual(verify_termination(self.settings, 'owned'), 'not_found')
        self.assertEqual(manager.get_sandbox_info.call_count, 2)
        manager.close.assert_called_once_with()
        self.assertEqual(create.call_args.kwargs['connection_config'].request_timeout, timedelta(seconds=3))

    def test_transport_failure_is_not_counted_as_a_server_timeout(self):
        backend = Mock()
        backend.execute.return_value = SimpleNamespace(exit_code=1, output='Command execution failed: ConnectionError')
        with self.assertRaisesRegex(CheckFailure, 'command_timeout_not_observed'):
            check_timeout(backend)
        self.assertEqual(backend.execute.call_count, 1)

    def test_atomic_evidence_write_leaves_no_partial_file_on_replace_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'vm-evidence.json'
            with patch('opensandbox_vm_check.os.replace', side_effect=OSError('disk full')):
                with self.assertRaises(OSError):
                    atomic_write_json(target, {'status': 'passed'})
            self.assertFalse(target.exists())
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_pointer_failure_keeps_previous_signed_bundle(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            private = root / 'private.pem'
            public = root / 'public.pem'
            generate_keypair(private, public)
            pointer = root / 'vm-evidence.current.json'
            private_key = load_private_key(private)
            _, git = self.evidence_repo(root)
            commit = git('rev-parse', 'HEAD')
            write_signed_evidence(pointer, {'version': 1, 'commitSha': commit}, private_key)
            previous_pointer = pointer.read_bytes()
            with patch('evidence_signing.atomic_write_bytes', side_effect=OSError('pointer failed')):
                with self.assertRaises(OSError):
                    write_signed_evidence(pointer, {'version': 2, 'commitSha': commit}, private_key)
            self.assertEqual(pointer.read_bytes(), previous_pointer)
            evidence, signature = resolve_signed_bundle(pointer, json.loads(pointer.read_text(encoding='utf-8')))
            self.assertTrue(evidence.is_file())
            self.assertTrue(signature.is_file())

    def test_dirty_checkout_rejected_before_vm_start(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, git = self.evidence_repo(root)
            pointer = root / 'vm-evidence.current.json'
            for kind in ('untracked', 'modified', 'staged'):
                with self.subTest(kind=kind):
                    if kind == 'untracked':
                        extra = source.with_name('extra.py')
                        extra.write_text('temporary', encoding='utf-8')
                    elif kind == 'modified':
                        extra.unlink()
                        source.write_text('version = 2\n', encoding='utf-8')
                    else:
                        git('add', source.name)
                    with patch('sys.argv', ['check', '--output', str(pointer)]), \
                            patch.object(SandboxSettings, 'from_env', return_value=self.settings), \
                            patch('opensandbox_vm_check.create_sandbox', side_effect=AssertionError) as create, \
                            patch('sys.stdout', new_callable=StringIO) as output, patch('sys.stderr', new_callable=StringIO):
                        self.assertEqual(main(), 1)
                    create.assert_not_called()
                    self.assertEqual(json.loads(output.getvalue())['failure']['code'], 'git_worktree_dirty')
                    self.assertFalse(pointer.exists())

    def test_workspace_changes_before_signing_preserve_previous_pointer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, git = self.evidence_repo(root)
            private = root / 'private.pem'
            generate_keypair(private, root / 'public.pem')
            pointer = root / 'vm-evidence.current.json'
            key = load_private_key(private)
            payload = {'commitSha': git('rev-parse', 'HEAD'), 'status': 'passed'}
            write_signed_evidence(pointer, payload, key)
            previous = pointer.read_bytes()
            source.write_text('version = 2\n', encoding='utf-8')
            with self.assertRaisesRegex(CheckFailure, 'git_worktree_dirty'):
                write_signed_evidence(pointer, payload, key)
            git('commit', '-qam', 'next')
            with self.assertRaisesRegex(CheckFailure, 'git_head_changed'):
                write_signed_evidence(pointer, payload, key)
            self.assertEqual(pointer.read_bytes(), previous)

    def test_failed_vm_and_dirty_checkout_keep_both_failure_codes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, _ = self.evidence_repo(root)
            private = root / 'private.pem'
            generate_keypair(private, root / 'public.pem')
            pointer = root / 'vm-evidence.current.json'

            def offline(_settings):
                source.write_text('version = 2\n', encoding='utf-8')
                raise ConnectionError()

            argv = ['check', '--output', str(pointer), '--signing-key', str(private)]
            with patch('sys.argv', argv), patch('sys.stdout', new_callable=StringIO) as output, \
                    patch.object(SandboxSettings, 'from_env', return_value=self.settings), \
                    patch('opensandbox_vm_check.create_sandbox', side_effect=offline):
                self.assertEqual(main(), 1)
            report = json.loads(output.getvalue())
            self.assertEqual(report['failure']['code'], 'ConnectionError')
            self.assertEqual(report['signingFailure']['code'], 'git_worktree_dirty')
            self.assertFalse(pointer.exists())

    def test_main_seals_and_publishes_signed_report(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            private = root / 'private.pem'
            public = root / 'public.pem'
            generate_keypair(private, public)
            pointer = root / 'vm-evidence.current.json'
            _, git = self.evidence_repo(root)
            report = {
                'schemaVersion': 'lab-vm-evidence/v2', 'version': 2, 'commitSha': git('rev-parse', 'HEAD'),
                'status': 'passed', 'steps': {}, 'cleanup': {'status': 'confirmed'},
            }
            argv = ['opensandbox_vm_check.py', '--output', str(pointer), '--signing-key', str(private)]
            with patch.object(SandboxSettings, 'from_env', return_value=self.settings), \
                    patch('opensandbox_vm_check.run_vm_check', return_value=report), \
                    patch('sys.argv', argv), patch('sys.stdout', new_callable=StringIO):
                self.assertEqual(main(), 0)
            evidence, _ = resolve_signed_bundle(pointer, json.loads(pointer.read_text(encoding='utf-8')))
            self.assertIn('evidenceSha256', json.loads(evidence.read_text(encoding='utf-8')))


if __name__ == '__main__':
    unittest.main()
