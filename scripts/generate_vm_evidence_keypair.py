"""Generate the local Ed25519 key used to sign VM acceptance evidence."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evidence_signing import generate_keypair


def main():
    parser = argparse.ArgumentParser(description='生成 VM 验收证据的 Ed25519 私钥和公钥。')
    parser.add_argument('--private-key', type=Path, required=True, help='私钥只保存在本机，不要提交仓库')
    parser.add_argument('--public-key', type=Path, default=Path('keys/vm-evidence-public.pem'))
    parser.add_argument('--force', action='store_true', help='明确轮换并替换已有密钥；旧证据将需要旧公钥校验')
    args = parser.parse_args()
    private_path, public_path = generate_keypair(args.private_key, args.public_key, force=args.force)
    print(f'私钥：{private_path}（不要提交）')
    print(f'公钥：{public_path}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
