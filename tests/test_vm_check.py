"""Exercise check orchestration offline without counting it as VM evidence."""

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from opensandbox.exceptions import SandboxApiException

from opensandbox_vm_check import CheckFailure, atomic_write_json, check_paging, check_timeout, run_vm_check, verify_termination
from opensandboxbackend import OpenSandboxBackend
from sandbox_config import SandboxSettings
from test_backend_contract import FakeSandbox


class VmCheckTests(unittest.TestCase):
    def setUp(self):
        self.settings = SandboxSettings('http://127.0.0.1:9', 'fixture-key', 'fixture-image', 60, 30, 65536)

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


if __name__ == '__main__':
    unittest.main()
