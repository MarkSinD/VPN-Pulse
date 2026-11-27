"""AEAD-encrypted storage for durable VPN profile artifacts.

Only ciphertext is ever written to disk.  SQLite stores an opaque storage key and non-secret
integrity metadata; the master key lives in a separate 0600 file under the deployment secrets
directory.  Associated data binds a ciphertext to its owner and version so swapping files between
profiles fails closed.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
import re
import secrets

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.exceptions import InvalidTag

_MAGIC = b"VPNA1"
_STORAGE_KEY = re.compile(r"^[0-9a-f]{32}[.]bin$")


class ArtifactStoreError(RuntimeError):
    """A safe error whose message never contains profile material or filesystem contents."""


class ArtifactCorruptError(ArtifactStoreError):
    """The artifact is missing, damaged or does not match its owner: only a new one helps.

    Other ArtifactStoreErrors (for example a temporary read error) may pass on a retry.
    """


@dataclass(frozen=True)
class ArtifactIdentity:
    profile_id: str
    member_id: str
    server_id: str
    version: int
    endpoint_revision: str

    def aad(self) -> bytes:
        return json.dumps({
            "endpoint_revision": self.endpoint_revision,
            "member_id": self.member_id,
            "profile_id": self.profile_id,
            "server_id": self.server_id,
            "version": self.version,
        }, sort_keys=True, separators=(",", ":")).encode("utf-8")


class EncryptedArtifactStore:
    def __init__(self, root: Path, key: bytes) -> None:
        if len(key) != 32:
            raise ArtifactStoreError("artifact key must be 32 bytes")
        self.root = root.resolve()
        self.key = key
        self.root.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(self.root, 0o700)

    @classmethod
    def from_key_file(cls, root: Path, key_file: Path) -> "EncryptedArtifactStore":
        try:
            raw = key_file.read_bytes().strip()
        except OSError as error:
            raise ArtifactStoreError("artifact key file is unavailable") from error
        if os.name != "nt" and key_file.stat().st_mode & 0o077:
            raise ArtifactStoreError("artifact key file permissions are too broad")
        try:
            key = base64.b64decode(raw, validate=True)
        except ValueError as error:
            raise ArtifactStoreError("artifact key file is invalid") from error
        return cls(root, key)

    @staticmethod
    def generate_key_file(path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            raise ArtifactStoreError("artifact key file already exists")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags, 0o600)
        try:
            os.write(fd, base64.b64encode(secrets.token_bytes(32)) + b"\n")
        finally:
            os.close(fd)

    def _path(self, storage_key: str) -> Path:
        if not _STORAGE_KEY.fullmatch(storage_key):
            raise ArtifactStoreError("invalid artifact storage key")
        path = (self.root / storage_key).resolve()
        if path.parent != self.root:
            raise ArtifactStoreError("invalid artifact storage key")
        return path

    def put(self, identity: ArtifactIdentity, content: bytes, *, storage_key: str | None = None) -> dict:
        storage_key = storage_key or secrets.token_hex(16) + ".bin"
        target = self._path(storage_key)
        nonce = secrets.token_bytes(12)
        ciphertext = _MAGIC + nonce + AESGCM(self.key).encrypt(nonce, content, identity.aad())
        temporary = target.with_suffix(".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        try:
            remaining = memoryview(ciphertext)
            while remaining:
                remaining = remaining[os.write(fd, remaining):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, target)
        if os.name != "nt":
            os.chmod(target, 0o600)
            directory = os.open(self.root, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        return {"storage_key": storage_key, "sha256": hashlib.sha256(content).hexdigest(),
                "size_bytes": len(content)}

    def read(self, storage_key: str, identity: ArtifactIdentity, *, sha256: str, size_bytes: int) -> bytes:
        path = self._path(storage_key)
        try:
            payload = path.read_bytes()
        except FileNotFoundError as error:
            raise ArtifactCorruptError("artifact is missing") from error
        except OSError as error:
            raise ArtifactStoreError("artifact is temporarily unreadable") from error
        if not payload.startswith(_MAGIC) or len(payload) < len(_MAGIC) + 13:
            raise ArtifactCorruptError("artifact is corrupt")
        nonce = payload[len(_MAGIC):len(_MAGIC) + 12]
        try:
            content = AESGCM(self.key).decrypt(nonce, payload[len(_MAGIC) + 12:], identity.aad())
        except (ValueError, InvalidTag) as error:
            raise ArtifactCorruptError("artifact is corrupt or bound to another key") from error
        if len(content) != size_bytes or not secrets.compare_digest(hashlib.sha256(content).hexdigest(), sha256):
            raise ArtifactCorruptError("artifact integrity check failed")
        return content

    def delete(self, storage_key: str) -> None:
        try:
            target = self._path(storage_key)
            target.unlink(missing_ok=True)
            target.with_suffix(".tmp").unlink(missing_ok=True)
        except OSError as error:
            raise ArtifactStoreError("artifact deletion failed") from error
