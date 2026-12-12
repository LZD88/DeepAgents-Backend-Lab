from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

from scripts.verify_vm_evidence import verify_evidence


COMMIT = 'a' * 40
CREATED = datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc)
EVIDENCE = {
    'schemaVersion': 'lab-vm-evidence/v1',
    'version': 1,
    'commitSha': COMMIT,
    'createdAt': CREATED.isoformat(),
    'environment': 'real_opensandbox',
    'status': 'passed',
    'steps': {
        'paging': {'pages': 2, 'lines': 1000, 'stalePageRejected': True, 'bytes': 108999},
        'timeout': {'exitCode': -1, 'limitSeconds': 1},
    },
    'cleanup': {'status': 'confirmed', 'observed': 'not_found'},
}


class VmEvidenceTests(unittest.TestCase):
    def verify(self, evidence, *, now=CREATED + timedelta(minutes=5)):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'evidence.json'
            path.write_text(json.dumps(evidence, ensure_ascii=False), encoding='utf-8')
            return verify_evidence(path, now=now, head_commit=COMMIT)

    def test_valid_evidence_passes(self):
        self.assertEqual(self.verify(EVIDENCE), [])

    def test_commit_cleanup_expiry_and_schema_are_enforced(self):
        wrong_commit = deepcopy(EVIDENCE)
        wrong_commit['commitSha'] = 'b' * 40
        self.assertTrue(any('HEAD 不一致' in item for item in self.verify(wrong_commit)))

        unconfirmed = deepcopy(EVIDENCE)
        unconfirmed['cleanup']['status'] = 'unconfirmed'
        self.assertTrue(any('cleanup.status' in item for item in self.verify(unconfirmed)))

        expired = self.verify(EVIDENCE, now=CREATED + timedelta(days=2))
        self.assertTrue(any('已过期' in item for item in expired))

        wrong_schema = deepcopy(EVIDENCE)
        wrong_schema['schemaVersion'] = 'unknown/v1'
        self.assertTrue(any('schema/version' in item for item in self.verify(wrong_schema)))

    def test_missing_acceptance_steps_are_rejected(self):
        mismatch = deepcopy(EVIDENCE)
        mismatch['steps']['paging']['lines'] = 999
        self.assertTrue(any('分页验收证据' in item for item in self.verify(mismatch)))
        timeout = deepcopy(EVIDENCE)
        timeout['steps']['timeout']['exitCode'] = 0
        self.assertTrue(any('命令限时验收证据' in item for item in self.verify(timeout)))

    def test_sensitive_fields_and_obvious_secret_values_are_rejected(self):
        secret_field = deepcopy(EVIDENCE)
        secret_field['metadata'] = {'apiKey': 'must-not-be-here'}
        self.assertTrue(any('敏感字段' in item for item in self.verify(secret_field)))
        secret_value = deepcopy(EVIDENCE)
        secret_value['note'] = 'Authorization: Bearer abcdefghijk'
        self.assertTrue(any('疑似凭据值' in item for item in self.verify(secret_value)))
        secret_list = deepcopy(EVIDENCE)
        secret_list['logs'] = ['Bearer abcdefghijk']
        self.assertTrue(any('疑似凭据值' in item for item in self.verify(secret_list)))

    def test_booleans_failure_presence_and_duplicate_keys_are_rejected(self):
        boolean_pages = deepcopy(EVIDENCE)
        boolean_pages['steps']['paging']['pages'] = True
        self.assertTrue(any('分页验收证据' in item for item in self.verify(boolean_pages)))

        boolean_version = deepcopy(EVIDENCE)
        boolean_version['version'] = True
        self.assertTrue(any('schema/version' in item for item in self.verify(boolean_version)))

        infinite_timeout = deepcopy(EVIDENCE)
        infinite_timeout['steps']['timeout']['limitSeconds'] = float('inf')
        self.assertTrue(any('命令限时验收证据' in item for item in self.verify(infinite_timeout)))

        failure_field = deepcopy(EVIDENCE)
        failure_field['failure'] = None
        self.assertTrue(any('必须省略 failure' in item for item in self.verify(failure_field)))

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'duplicate.json'
            path.write_text(
                '{"version":1,"version":1,"token":"secret-value"}', encoding='utf-8')
            errors = verify_evidence(path, now=CREATED + timedelta(minutes=1), head_commit=COMMIT)
        self.assertTrue(any('有效的 UTF-8 JSON' in item for item in errors))

    def test_missing_repository_is_reported_without_traceback(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'evidence.json'
            path.write_text(json.dumps(EVIDENCE), encoding='utf-8')
            errors = verify_evidence(path, repo=Path(directory) / 'missing', now=CREATED + timedelta(minutes=1))
        self.assertTrue(any('无法读取当前代码 HEAD' in item for item in errors))


if __name__ == '__main__':
    unittest.main()
