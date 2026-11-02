import base64
import os
from pathlib import Path

import pytest

from vpnpulse.artifact_store import ArtifactIdentity, ArtifactStoreError, EncryptedArtifactStore


def identity(**changes):
    values = {"profile_id": "p1", "member_id": "m1", "server_id": "door",
              "version": 1, "endpoint_revision": "rev-a"}
    values.update(changes)
    return ArtifactIdentity(**values)


def test_round_trip_writes_ciphertext_only(tmp_path):
    store = EncryptedArtifactStore(tmp_path / "artifacts", b"k" * 32)
    plaintext = b"vless://seeded-secret-marker"
    metadata = store.put(identity(), plaintext)
    disk = (store.root / metadata["storage_key"]).read_bytes()
    assert plaintext not in disk and b"seeded-secret-marker" not in disk
    assert store.read(metadata["storage_key"], identity(), sha256=metadata["sha256"],
                      size_bytes=metadata["size_bytes"]) == plaintext


def test_tamper_and_wrong_aad_fail_closed(tmp_path):
    store = EncryptedArtifactStore(tmp_path / "artifacts", b"k" * 32)
    metadata = store.put(identity(), b"profile")
    path = store.root / metadata["storage_key"]
    damaged = bytearray(path.read_bytes()); damaged[-1] ^= 1; path.write_bytes(damaged)
    with pytest.raises(ArtifactStoreError, match="corrupt"):
        store.read(metadata["storage_key"], identity(), sha256=metadata["sha256"], size_bytes=7)
    metadata = store.put(identity(), b"profile")
    with pytest.raises(ArtifactStoreError, match="corrupt"):
        store.read(metadata["storage_key"], identity(member_id="m2"),
                   sha256=metadata["sha256"], size_bytes=7)


def test_key_file_and_storage_key_are_validated(tmp_path):
    key_file = tmp_path / "key"
    key_file.write_bytes(base64.b64encode(b"x" * 32))
    if os.name != "nt":
        with pytest.raises(ArtifactStoreError, match="permissions"):
            EncryptedArtifactStore.from_key_file(tmp_path / "artifacts", key_file)
        key_file.chmod(0o600)
    store = EncryptedArtifactStore.from_key_file(tmp_path / "artifacts", key_file)
    with pytest.raises(ArtifactStoreError, match="storage key"):
        store.read("../secret", identity(), sha256="0" * 64, size_bytes=0)


def test_generate_key_file_refuses_overwrite(tmp_path):
    path = tmp_path / "secrets" / "artifact.key"
    EncryptedArtifactStore.generate_key_file(path)
    assert len(base64.b64decode(path.read_bytes().strip())) == 32
    with pytest.raises(ArtifactStoreError, match="already exists"):
        EncryptedArtifactStore.generate_key_file(path)
