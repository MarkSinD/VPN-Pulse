"""Only a damaged or missing file asks for a new one; temporary problems ask to try later."""
import sqlite3

import pytest

from test_browser_issuing import BASE, client_for, env, login  # noqa: F401  (env is a fixture)
from vpnpulse.artifact_store import ArtifactCorruptError, ArtifactStoreError

HTML = {"Accept": "text/html"}


@pytest.fixture
def issued(env):
    db, service, member, access, issuer, remote = env
    client = client_for(service)
    login(client, access, member)
    device = client.post(BASE + "/devices", json={"name": "Phone"}).json()["id"]
    assert client.post(f"{BASE}/devices/{device}/profile", headers={"Idempotency-Key": "file-errors"}).status_code == 201
    return db, service, client, device


def test_a_temporary_read_error_asks_to_try_later_and_the_file_still_works(issued, monkeypatch):
    db, service, client, device = issued
    path = f"{BASE}/devices/{device}/file"
    with monkeypatch.context() as patch:
        patch.setattr("pathlib.Path.read_bytes", lambda self: (_ for _ in ()).throw(PermissionError()))
        page = client.get(path, headers=HTML)
        assert page.status_code == 503 and "Попробуйте позже" in page.text and "Отключите" not in page.text
        assert client.get(path).json()["code"] == "FILE_TEMPORARILY_UNAVAILABLE"
    assert client.get(path).status_code == 200


def test_missing_and_damaged_files_are_corrupt(issued):
    db, service, client, device = issued
    blob = next(service.artifact_store.root.glob("*.bin"))
    record = service.store.current_profile_artifact(db.execute("SELECT id FROM vpn_profiles").fetchone()[0])
    from vpnpulse.artifact_store import ArtifactIdentity
    identity = ArtifactIdentity(*(record[k] for k in ("profile_id", "member_id", "server_id", "version", "endpoint_revision")))
    blob.write_bytes(b"damaged")
    with pytest.raises(ArtifactCorruptError):
        service.artifact_store.read(record["storage_key"], identity, sha256=record["sha256"], size_bytes=record["size_bytes"])
    blob.unlink()
    with pytest.raises(ArtifactCorruptError):
        service.artifact_store.read(record["storage_key"], identity, sha256=record["sha256"], size_bytes=record["size_bytes"])
    assert issubclass(ArtifactCorruptError, ArtifactStoreError)


def test_a_database_error_during_the_list_rebuild_keeps_the_list(issued, monkeypatch):
    db, service, client, device = issued
    service.deployment["servers"]["s1"]["endpoint_revision"] = "two"
    calls = []

    def locked(*args, **kwargs):
        calls.append(1)
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(service.store, "add_profile_artifact", locked)
    response = client.get(BASE + "/devices")
    assert calls and response.status_code == 200 and response.json()["devices"][0]["artifact_id"]
    assert db.execute("SELECT state FROM profile_artifacts").fetchall() == [("ready",)]
    assert client.get(f"{BASE}/devices/{device}/file").json()["code"] == "FILE_TEMPORARILY_UNAVAILABLE"
