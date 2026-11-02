"""Decrypt an R-56 owner bundle without putting its recovery key on the command line.

Usage:
  python scripts/decrypt_owner_bundle.py bundle.vpnbundle BUNDLE_ID output.zip

The recovery key is read from stdin (or a redirected 0600 file) and is never printed.
"""
from __future__ import annotations

import getpass
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from vpnpulse.owner_bundle import OwnerBundleError, OwnerBundleStore  # noqa: E402


def main() -> int:
    if len(sys.argv) != 4:
        print("usage: decrypt_owner_bundle.py BUNDLE.vpnbundle BUNDLE_ID OUTPUT.zip", file=sys.stderr)
        return 2
    source, bundle_id, output = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
    if output.exists():
        print("output already exists", file=sys.stderr)
        return 2
    key = getpass.getpass("Recovery key: ").strip()
    try:
        plaintext = OwnerBundleStore.decrypt(source.read_bytes(), bundle_id, key)
    except (OSError, OwnerBundleError):
        print("bundle or recovery key is invalid", file=sys.stderr)
        return 1
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(plaintext)
    print(f"decrypted: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
