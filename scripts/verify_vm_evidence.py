"""Verify VM acceptance evidence before it is archived or attached to a release."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evidence_signing import (
    BUNDLE_POINTER_SCHEMA, EvidenceSignatureError, load_public_key,
    resolve_signed_bundle, signature_path as detached_signature_path, verify_payload,
)


SCHEMA = 'lab-vm-evidence/v2'
MAX_BYTES = 1_000_000
SHA = re.compile(r'^[0-9a-f]{40}$')
SECRET_KEY = re.compile(r'(?:password|passwd|pwd|token|secret|authorization|api[_-]?key|credential)', re.I)
SECRET_VALUE = re.compile(
    r'(?:Bearer\s+[A-Za-z0-9._~+/=-]{8,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|'
    r'(?:api[_-]?key|token|password|secret)\s*[:=]\s*\S+|sk-[A-Za-z0-9_-]{12,})', re.I
)


def repository_head(repo: Path) -> str:
    try:
        result = subprocess.run(
            ['git', '-C', str(repo), 'rev-parse', '--verify', 'HEAD'], capture_output=True, text=True,
            encoding='utf-8', errors='replace', check=False,
        )
    except OSError:
        return ''
    value = result.stdout.strip().lower()
    if result.returncode != 0 or not SHA.fullmatch(value):
        return ''
    return value


def _timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _walk(value: Any, path='root'):
    if isinstance(value, dict):
        for key, item in value.items():
            child = f'{path}.{key}'
            yield child, str(key), item
            yield from _walk(item, child)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            child = f'{path}[{index}]'
            if isinstance(item, str):
                yield child, '', item
            yield from _walk(item, child)


def verify_evidence(path, *, repo=None, max_age_seconds=24 * 60 * 60, now=None, head_commit=None,
                    public_key_path=None, signature=None, _seen=None):
    path = Path(path)
    repo = Path(repo) if repo is not None else Path(__file__).resolve().parents[1]
    now = now or datetime.now(timezone.utc)
    errors: list[str] = []
    seen = set(_seen or ())
    resolved_path = path.resolve()
    if resolved_path in seen:
        return ['证据包指针循环引用']
    seen.add(resolved_path)
    try:
        if path.stat().st_size > MAX_BYTES:
            return [f'证据文件超过 {MAX_BYTES} 字节上限']
        def reject_duplicate_keys(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError('duplicate key')
                result[key] = value
            return result

        evidence = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=reject_duplicate_keys)
    except OSError:
        return ['无法读取证据文件']
    except (UnicodeError, json.JSONDecodeError, ValueError):
        return ['证据不是有效的 UTF-8 JSON']
    if not isinstance(evidence, dict):
        return ['证据根节点必须是对象']
    if evidence.get('schemaVersion') == BUNDLE_POINTER_SCHEMA:
        if signature is not None:
            return ['证据包指针不能与外部 --signature 混用']
        try:
            evidence_path, signature_path = resolve_signed_bundle(path, evidence)
        except EvidenceSignatureError as error:
            return [str(error)]
        return verify_evidence(
            evidence_path, repo=repo, max_age_seconds=max_age_seconds, now=now,
            head_commit=head_commit, public_key_path=public_key_path,
            signature=signature_path, _seen=seen,
        )

    version = evidence.get('version')
    if evidence.get('schemaVersion') != SCHEMA or not (
            isinstance(version, int) and not isinstance(version, bool) and version == 2):
        errors.append(f'证据 schema/version 必须是 {SCHEMA} / 2')
    if evidence.get('environment') != 'real_opensandbox':
        errors.append('证据必须来自 real_opensandbox，不能用离线测试代替')

    commit = evidence.get('commitSha')
    expected = head_commit if head_commit is not None else repository_head(repo)
    if not isinstance(commit, str) or not SHA.fullmatch(commit):
        errors.append('commitSha 必须是完整 40 位提交 SHA')
    elif not expected:
        errors.append('无法读取当前代码 HEAD，不能确认提交一致')
    elif commit != expected:
        errors.append(f'commitSha 与当前 HEAD 不一致：{commit[:12]} != {expected[:12]}')

    created = _timestamp(evidence.get('createdAt'))
    if created is None:
        errors.append('createdAt 必须是包含时区的 ISO-8601 时间')
    else:
        age = (now - created.astimezone(timezone.utc)).total_seconds()
        if age < -300:
            errors.append('createdAt 晚于当前时间超过 5 分钟')
        elif age > max_age_seconds:
            errors.append(f'证据已过期：{int(age)} 秒 > {max_age_seconds} 秒')

    if evidence.get('status') != 'passed' or 'failure' in evidence:
        errors.append('验收状态必须是 passed 且必须省略 failure 字段')
    cleanup = evidence.get('cleanup')
    if not isinstance(cleanup, dict) or cleanup.get('status') != 'confirmed':
        errors.append('cleanup.status 必须是 confirmed')

    steps = evidence.get('steps')
    if not isinstance(steps, dict):
        errors.append('steps 必须是对象')
        steps = {}
    paging = steps.get('paging')
    timeout = steps.get('timeout')
    pages = paging.get('pages') if isinstance(paging, dict) else None
    paging_bytes = paging.get('bytes') if isinstance(paging, dict) else None
    if not isinstance(paging, dict) or not (
            isinstance(pages, int) and not isinstance(pages, bool) and pages >= 2
            and paging.get('lines') == 1000 and paging.get('stalePageRejected') is True
            and isinstance(paging_bytes, int) and not isinstance(paging_bytes, bool) and paging_bytes > 0):
        errors.append('缺少通过的分页验收证据')
    exit_code = timeout.get('exitCode') if isinstance(timeout, dict) else None
    limit = timeout.get('limitSeconds') if isinstance(timeout, dict) else None
    if not isinstance(timeout, dict) or not (
            isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0
            and isinstance(limit, (int, float)) and not isinstance(limit, bool)
            and math.isfinite(limit) and limit > 0):
        errors.append('缺少通过的命令限时验收证据')

    for location, key, value in _walk(evidence):
        if SECRET_KEY.search(key):
            errors.append(f'证据包含敏感字段：{location}')
        if isinstance(value, str) and SECRET_VALUE.search(value):
            errors.append(f'证据包含疑似凭据值：{location}')

    public_key = Path(public_key_path) if public_key_path else repo / 'keys/vm-evidence-public.pem'
    sig_path = Path(signature) if signature else detached_signature_path(path)
    try:
        signature_bytes = sig_path.read_bytes()
    except OSError:
        errors.append('缺少 detached 证据签名文件')
    else:
        try: verify_payload(evidence, signature_bytes, load_public_key(public_key))
        except EvidenceSignatureError as error: errors.append(str(error))
    return list(dict.fromkeys(errors))


def main(argv=None):
    parser = argparse.ArgumentParser(description='校验真实 VM 验收证据的提交、时效、清理和敏感字段。')
    parser.add_argument('evidence', type=Path, help='opensandbox_vm_check.py 生成的 JSON 文件')
    parser.add_argument('--repo', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--max-age-seconds', type=int, default=24 * 60 * 60)
    parser.add_argument('--public-key', type=Path, default=None)
    parser.add_argument('--signature', type=Path, default=None)
    args = parser.parse_args(argv)
    if args.max_age_seconds < 1:
        parser.error('--max-age-seconds 必须大于 0')
    errors = verify_evidence(args.evidence, repo=args.repo, max_age_seconds=args.max_age_seconds,
                             public_key_path=args.public_key, signature=args.signature)
    if errors:
        print('VM 验收证据校验失败：', file=sys.stderr)
        for error in errors:
            print(f'- {error}', file=sys.stderr)
        return 1
    print('VM 验收证据校验通过。')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
