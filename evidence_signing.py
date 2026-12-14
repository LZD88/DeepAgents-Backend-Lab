"""Canonical hashing and detached Ed25519 signatures for VM evidence."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey


class EvidenceSignatureError(ValueError):
    pass


BUNDLE_POINTER_SCHEMA = 'lab-vm-evidence-bundle-pointer/v1'


def canonical_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def digest_without_field(payload: dict) -> str:
    unsigned = {key: value for key, value in payload.items() if key != 'evidenceSha256'}
    return hashlib.sha256(canonical_bytes(unsigned)).hexdigest()


def seal_payload(payload: dict) -> dict:
    sealed = {key: value for key, value in payload.items() if key != 'evidenceSha256'}
    sealed['evidenceSha256'] = digest_without_field(sealed)
    return sealed


def validate_digest(payload: dict) -> str:
    actual = payload.get('evidenceSha256')
    expected = digest_without_field(payload)
    if actual != expected:
        raise EvidenceSignatureError('证据 SHA-256 不一致')
    return expected


def load_private_key(path=None, pem_value=None) -> Ed25519PrivateKey:
    if pem_value:
        data = pem_value.encode('utf-8')
    elif path:
        try: data = Path(path).read_bytes()
        except OSError as error: raise EvidenceSignatureError('无法读取签名私钥') from error
    else:
        raise EvidenceSignatureError('缺少签名私钥')
    try: key = serialization.load_pem_private_key(data, password=None)
    except (ValueError, TypeError) as error: raise EvidenceSignatureError('签名私钥格式无效') from error
    if not isinstance(key, Ed25519PrivateKey):
        raise EvidenceSignatureError('签名私钥必须是 Ed25519')
    return key


def load_public_key(path) -> Ed25519PublicKey:
    try: data = Path(path).read_bytes()
    except OSError as error: raise EvidenceSignatureError('无法读取证据公钥') from error
    try: key = serialization.load_pem_public_key(data)
    except (ValueError, TypeError) as error: raise EvidenceSignatureError('证据公钥格式无效') from error
    if not isinstance(key, Ed25519PublicKey):
        raise EvidenceSignatureError('证据公钥必须是 Ed25519')
    return key


def signature_path(evidence_path) -> Path:
    path = Path(evidence_path)
    return path.with_name(path.name + '.sig')


def atomic_write_bytes(path, value: bytes, *, mode=0o644) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f'.{target.name}.{os.getpid()}.{uuid4().hex}.tmp')
    try:
        with temporary.open('xb') as output:
            os.chmod(temporary, mode)
            output.write(value)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, target)
        _fsync_directory(target.parent)
    finally:
        try: temporary.unlink()
        except FileNotFoundError: pass


def exclusive_write_bytes(path, value: bytes, *, mode=0o600) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open('xb') as output:
        os.chmod(target, mode)
        output.write(value)
        output.flush()
        os.fsync(output.fileno())


def _fsync_directory(path) -> None:
    if os.name == 'nt':
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _json_bytes(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode('utf-8')


def publish_signed_bundle(pointer_path, payload: dict, private_key: Ed25519PrivateKey):
    """Atomically point readers at one immutable, fully written evidence/signature pair."""
    pointer_path = Path(pointer_path).resolve()
    pointer_path.parent.mkdir(parents=True, exist_ok=True)
    versions = pointer_path.parent / f'.{pointer_path.stem}.bundles'
    versions.mkdir(parents=True, exist_ok=True)
    temporary = versions / f'.tmp-{os.getpid()}-{uuid4().hex}'
    final = versions / uuid4().hex
    temporary.mkdir(mode=0o700)
    sealed = seal_payload(payload)
    evidence = temporary / 'evidence.json'
    signature = evidence.with_name(evidence.name + '.sig')
    try:
        exclusive_write_bytes(evidence, _json_bytes(sealed), mode=0o644)
        exclusive_write_bytes(signature, private_key.sign(canonical_bytes(sealed)), mode=0o644)
        _fsync_directory(temporary)
        os.replace(temporary, final)
        _fsync_directory(versions)
        final_evidence = final / evidence.name
        final_signature = final / signature.name
        pointer = {
            'schemaVersion': BUNDLE_POINTER_SCHEMA,
            'evidence': final_evidence.relative_to(pointer_path.parent).as_posix(),
            'signature': final_signature.relative_to(pointer_path.parent).as_posix(),
        }
        atomic_write_bytes(pointer_path, _json_bytes(pointer))
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        shutil.rmtree(final, ignore_errors=True)
        raise
    return pointer_path, final_evidence, final_signature


def resolve_signed_bundle(pointer_path, pointer: dict):
    if pointer.get('schemaVersion') != BUNDLE_POINTER_SCHEMA:
        raise EvidenceSignatureError('证据包指针 schema 无效')
    values = (pointer.get('evidence'), pointer.get('signature'))
    if not all(isinstance(value, str) and value for value in values):
        raise EvidenceSignatureError('证据包指针缺少 JSON 或签名路径')
    root = Path(pointer_path).resolve().parent
    resolved = []
    for value in values:
        relative = Path(value)
        if relative.is_absolute():
            raise EvidenceSignatureError('证据包指针禁止绝对路径')
        candidate = (root / relative).resolve()
        if not candidate.is_relative_to(root):
            raise EvidenceSignatureError('证据包指针越界')
        resolved.append(candidate)
    evidence, signature = resolved
    if evidence.parent != signature.parent or signature.name != evidence.name + '.sig':
        raise EvidenceSignatureError('证据 JSON 与签名必须来自同一不可变版本目录')
    return evidence, signature


def sign_payload(payload: dict, private_key: Ed25519PrivateKey) -> bytes:
    sealed = seal_payload(payload)
    return private_key.sign(canonical_bytes(sealed))


def sign_file(evidence_path, private_key, signature=None) -> Path:
    evidence_path = Path(evidence_path)
    try: payload = json.loads(evidence_path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, ValueError) as error: raise EvidenceSignatureError('无法读取证据 JSON') from error
    if not isinstance(payload, dict): raise EvidenceSignatureError('证据根节点必须是对象')
    validate_digest(payload)
    value = signature or sign_payload(payload, private_key)
    target = signature_path(evidence_path)
    atomic_write_bytes(target, value)
    return target


def verify_payload(payload: dict, signature: bytes, public_key: Ed25519PublicKey) -> str:
    digest = validate_digest(payload)
    try: public_key.verify(signature, canonical_bytes(payload))
    except InvalidSignature as error: raise EvidenceSignatureError('证据数字签名无效') from error
    return digest


def verify_file(evidence_path, signature, public_key_path) -> str:
    try: payload = json.loads(Path(evidence_path).read_text(encoding='utf-8'))
    except (OSError, UnicodeError, ValueError) as error: raise EvidenceSignatureError('无法读取证据 JSON') from error
    if not isinstance(payload, dict): raise EvidenceSignatureError('证据根节点必须是对象')
    sig_path = Path(signature) if signature else signature_path(evidence_path)
    try: sig = sig_path.read_bytes()
    except OSError as error: raise EvidenceSignatureError('缺少证据签名文件') from error
    return verify_payload(payload, sig, load_public_key(public_key_path))


def generate_keypair(private_path, public_path, *, force=False):
    private_path, public_path = Path(private_path), Path(public_path)
    existing = [str(path) for path in (private_path, public_path) if path.exists()]
    if existing and not force:
        raise EvidenceSignatureError('密钥文件已存在；轮换时必须显式使用 --force')
    private_key = Ed25519PrivateKey.generate()
    private_bytes = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    if force:
        previous_private = snapshot_file(private_path)
        atomic_write_bytes(private_path, private_bytes, mode=0o600)
        try:
            atomic_write_bytes(public_path, public_bytes)
        except BaseException:
            restore_file(private_path, previous_private, mode=0o600)
            raise
    else:
        exclusive_write_bytes(private_path, private_bytes, mode=0o600)
        try: exclusive_write_bytes(public_path, public_bytes, mode=0o644)
        except BaseException:
            try: private_path.unlink()
            except FileNotFoundError: pass
            raise
    return private_path, public_path


def snapshot_file(path):
    path = Path(path)
    try:
        return path.read_bytes(), path.stat().st_mode & 0o777
    except FileNotFoundError:
        return None


def restore_file(path, snapshot, *, mode):
    if snapshot is None:
        try: Path(path).unlink()
        except FileNotFoundError: pass
        return
    value, previous_mode = snapshot
    atomic_write_bytes(path, value, mode=previous_mode or mode)
