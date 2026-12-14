from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

import evidence_signing
from evidence_signing import (
    EvidenceSignatureError, generate_keypair, load_private_key, publish_signed_bundle,
    resolve_signed_bundle, seal_payload, sign_file, signature_path,
)
from scripts.verify_vm_evidence import verify_evidence


COMMIT = 'a' * 40
CREATED = datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc)
EVIDENCE = {
    'schemaVersion': 'lab-vm-evidence/v2',
    'version': 2,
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
    def setUp(self):
        self.keys = tempfile.TemporaryDirectory()
        self.addCleanup(self.keys.cleanup)
        self.private_key = Path(self.keys.name) / 'private.pem'
        self.public_key = Path(self.keys.name) / 'public.pem'
        generate_keypair(self.private_key, self.public_key)

    def signed_path(self, evidence):
        path = Path(self.keys.name) / 'evidence.json'
        path.write_text(json.dumps(seal_payload(evidence), ensure_ascii=False), encoding='utf-8')
        sign_file(path, load_private_key(self.private_key))
        return path

    def verify(self, evidence, *, now=CREATED + timedelta(minutes=5)):
        path = self.signed_path(evidence)
        return verify_evidence(path, now=now, head_commit=COMMIT, public_key_path=self.public_key)

    def test_valid_evidence_passes(self):
        self.assertEqual(self.verify(EVIDENCE), [])

    def test_versioned_bundle_pointer_verifies_one_complete_pair(self):
        pointer = Path(self.keys.name) / 'vm-evidence.current.json'
        publish_signed_bundle(pointer, EVIDENCE, load_private_key(self.private_key))
        errors = verify_evidence(
            pointer, now=CREATED + timedelta(minutes=5), head_commit=COMMIT,
            public_key_path=self.public_key,
        )
        self.assertEqual(errors, [])
        evidence, signature = resolve_signed_bundle(pointer, json.loads(pointer.read_text(encoding='utf-8')))
        self.assertEqual(evidence.parent, signature.parent)

    def test_generated_private_key_is_not_group_or_world_readable(self):
        if os.name == 'nt':
            self.skipTest('POSIX mode bits are not authoritative on Windows')
        self.assertEqual(stat.S_IMODE(self.private_key.stat().st_mode), 0o600)

    def test_existing_keys_require_explicit_rotation(self):
        with self.assertRaises(EvidenceSignatureError):
            generate_keypair(self.private_key, self.public_key)

    def test_public_key_collision_does_not_leave_a_new_private_key(self):
        with tempfile.TemporaryDirectory() as directory:
            private = Path(directory) / 'private.pem'
            public = Path(directory) / 'public.pem'
            public.write_text('existing', encoding='utf-8')
            with self.assertRaises(EvidenceSignatureError):
                generate_keypair(private, public)
            self.assertFalse(private.exists())
            self.assertEqual(public.read_text(encoding='utf-8'), 'existing')

    def test_failed_force_rotation_restores_previous_private_key(self):
        previous_private = self.private_key.read_bytes()
        previous_public = self.public_key.read_bytes()
        original = evidence_signing.atomic_write_bytes

        def fail_public(path, value, *, mode=0o644):
            if Path(path) == self.public_key:
                raise OSError('public write failed')
            return original(path, value, mode=mode)

        with patch('evidence_signing.atomic_write_bytes', side_effect=fail_public):
            with self.assertRaises(OSError):
                generate_keypair(self.private_key, self.public_key, force=True)
        self.assertEqual(self.private_key.read_bytes(), previous_private)
        self.assertEqual(self.public_key.read_bytes(), previous_public)

    def test_tampering_wrong_key_and_missing_signature_are_rejected(self):
        path = self.signed_path(EVIDENCE)
        tampered = json.loads(path.read_text(encoding='utf-8'))
        tampered['steps']['paging']['lines'] = 999
        path.write_text(json.dumps(tampered, ensure_ascii=False), encoding='utf-8')
        errors = verify_evidence(path, now=CREATED + timedelta(minutes=5), head_commit=COMMIT,
                                 public_key_path=self.public_key)
        self.assertTrue(any('SHA-256' in item for item in errors))

        path = self.signed_path(EVIDENCE)
        wrong_private = Path(self.keys.name) / 'wrong-private.pem'
        wrong_public = Path(self.keys.name) / 'wrong-public.pem'
        generate_keypair(wrong_private, wrong_public)
        errors = verify_evidence(path, now=CREATED + timedelta(minutes=5), head_commit=COMMIT,
                                 public_key_path=wrong_public)
        self.assertTrue(any('数字签名无效' in item for item in errors))

        signature_path(path).unlink()
        errors = verify_evidence(path, now=CREATED + timedelta(minutes=5), head_commit=COMMIT,
                                 public_key_path=self.public_key)
        self.assertTrue(any('缺少 detached' in item for item in errors))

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
        path = self.signed_path(EVIDENCE)
        errors = verify_evidence(path, repo=Path(self.keys.name) / 'missing', now=CREATED + timedelta(minutes=1),
                                 public_key_path=self.public_key)
        self.assertTrue(any('无法读取当前代码 HEAD' in item for item in errors))


if __name__ == '__main__':
    unittest.main()
