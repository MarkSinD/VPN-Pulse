"""Encrypted owner export for manually delivering individual profile files.

The downloaded blob is always ciphertext.  Its recovery key is returned exactly once when the
bundle is created and is never persisted by VPN Pulse.
"""
from __future__ import annotations

import base64
import json
import os
from io import BytesIO
from pathlib import Path
import secrets
from zipfile import ZIP_DEFLATED, ZipFile

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_MAGIC = b"VPNB1"


class OwnerBundleError(RuntimeError):
    pass


class OwnerBundleStore:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(self.root, 0o700)

    def create(self, bundle_id: str, entries: list[tuple[str, bytes]], manifest: list[dict]) -> dict:
        memory = BytesIO()
        with ZipFile(memory, "w", compression=ZIP_DEFLATED) as archive:
            for filename, content in entries:
                archive.writestr(filename, content)
            archive.writestr("manifest.json", json.dumps(
                {"schema_version": 1, "profiles": manifest}, ensure_ascii=False,
                sort_keys=True, separators=(",", ":")).encode("utf-8"))
        plaintext = memory.getvalue()
        key, nonce = secrets.token_bytes(32), secrets.token_bytes(12)
        aad = ("vpn-pulse-owner-bundle:" + bundle_id).encode()
        ciphertext = _MAGIC + nonce + AESGCM(key).encrypt(nonce, plaintext, aad)
        path = self.root / f"{bundle_id}.vpnbundle"
        temporary = path.with_suffix(".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        try:
            remaining = memoryview(ciphertext)
            while remaining:
                remaining = remaining[os.write(fd, remaining):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, path)
        return {"storage_key": path.name, "size_bytes": len(ciphertext),
                "sha256": __import__("hashlib").sha256(ciphertext).hexdigest(),
                "recovery_key": base64.urlsafe_b64encode(key).decode()}

    def read_encrypted(self, storage_key: str) -> bytes:
        if not storage_key.endswith(".vpnbundle") or Path(storage_key).name != storage_key:
            raise OwnerBundleError("invalid owner bundle key")
        try:
            return (self.root / storage_key).read_bytes()
        except OSError as error:
            raise OwnerBundleError("owner bundle is unavailable") from error

    @staticmethod
    def decrypt(blob: bytes, bundle_id: str, recovery_key: str) -> bytes:
        try:
            key = base64.urlsafe_b64decode(recovery_key.encode())
            if len(key) != 32 or not blob.startswith(_MAGIC):
                raise ValueError
            nonce = blob[len(_MAGIC):len(_MAGIC) + 12]
            return AESGCM(key).decrypt(
                nonce, blob[len(_MAGIC) + 12:], ("vpn-pulse-owner-bundle:" + bundle_id).encode())
        except (ValueError, InvalidTag) as error:
            raise OwnerBundleError("owner bundle key or data is invalid") from error

    def delete(self, storage_key: str) -> None:
        if Path(storage_key).name != storage_key:
            raise OwnerBundleError("invalid owner bundle key")
        (self.root / storage_key).unlink(missing_ok=True)
