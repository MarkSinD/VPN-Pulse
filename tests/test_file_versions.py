"""New server parameters produce a new file version with the same keys, without the VPN server."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from test_browser_issuing import BASE, client_for, env, login  # noqa: F401  (env is a fixture)


def values(text):
    return dict(line.split(" = ", 1) for line in text.splitlines() if " = " in line)


@pytest.fixture
def issued(env):
    db, service, member, access, issuer, remote = env
    client = client_for(service)
    login(client, access, member)
    device = client.post(BASE + "/devices", json={"name": "Phone"}).json()["id"]
    assert client.post(f"{BASE}/devices/{device}/profile", headers={"Idempotency-Key": "first-file"}).status_code == 201
    first = client.get(f"{BASE}/devices/{device}/file")
    assert first.status_code == 200
    calls = []
    for name in ("issue", "revoke", "inspect"):
        original = getattr(remote, name)
        setattr(remote, name, lambda _o=original, _n=name, **kw: (calls.append(_n), _o(**kw))[1])
    server = service.deployment["servers"]["s1"]
    server["endpoint"], server["endpoint_revision"] = "entry.example.invalid:40000", "two"
    return db, service, client, device, first, calls


def artifact_states(db):
    return [row[0] for row in db.execute("SELECT state FROM profile_artifacts ORDER BY version")]


def test_new_revision_rebuilds_with_the_same_keys_and_no_vpn_call(issued):
    db, service, client, device, first, calls = issued
    second = client.get(f"{BASE}/devices/{device}/file")
    old, new = values(first.text), values(second.text)
    assert new["Endpoint"] == "entry.example.invalid:40000"
    for key in ("PrivateKey", "PresharedKey", "Address", "PublicKey"):
        assert new[key] == old[key]
    assert client.get(f"{BASE}/devices/{device}/file").content == second.content
    assert artifact_states(db) == ["superseded", "ready"] and calls == []


def test_two_simultaneous_requests_create_one_version(issued):
    db, service, client, device, first, calls = issued
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda _: client.get(f"{BASE}/devices/{device}/file"), range(2)))
    assert [r.status_code for r in replies] == [200, 200] and replies[0].content == replies[1].content
    assert artifact_states(db) == ["superseded", "ready"]


def test_failure_during_rebuild_keeps_the_old_version(issued, monkeypatch):
    db, service, client, device, first, calls = issued
    with monkeypatch.context() as patch:
        patch.setattr(service.store, "publish_rebuilt_artifact",
                      lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
        assert client.get(f"{BASE}/devices/{device}/file").status_code == 503
    assert artifact_states(db) == ["ready", "deleted"]
    assert len(list(service.artifact_store.root.glob("*.bin"))) == 1
    assert values(client.get(f"{BASE}/devices/{device}/file").text)["Endpoint"].endswith(":40000")
    assert artifact_states(db) == ["superseded", "deleted", "ready"]


def test_account_asks_to_download_again_until_the_new_version_is_downloaded(issued):
    db, service, client, device, first, calls = issued
    item, = client.get(BASE + "/devices").json()["devices"]
    assert item["update"] is True and artifact_states(db) == ["superseded", "ready"]
    client.get(f"{BASE}/devices/{device}/file")
    item, = client.get(BASE + "/devices").json()["devices"]
    assert item["update"] is False and item["downloaded"] is True


def test_removal_deletes_every_version(issued):
    db, service, client, device, first, calls = issued
    client.get(f"{BASE}/devices/{device}/file")
    assert len(list(service.artifact_store.root.glob("*.bin"))) == 2
    assert client.delete(f"{BASE}/devices/{device}").json()["state"] == "revoked"
    assert not list(service.artifact_store.root.glob("*.bin"))
    assert set(artifact_states(db)) == {"deleted"}


def test_damaged_old_file_is_a_clear_error_that_suggests_a_new_file(issued):
    db, service, client, device, first, calls = issued
    next(service.artifact_store.root.glob("*.bin")).write_bytes(b"damaged")
    response = client.get(f"{BASE}/devices/{device}/file")
    assert response.status_code == 503 and response.json()["code"] == "ARTIFACT_UNAVAILABLE"
    page = client.get(f"{BASE}/devices/{device}/file", headers={"Accept": "text/html"})
    assert page.status_code == 503 and 'href="/account/"' in page.text and "Отключите устройство" in page.text
    assert artifact_states(db) == ["ready"] and calls == []


def test_a_disk_error_during_the_list_rebuild_keeps_the_list(issued, monkeypatch):
    db, service, client, device, first, calls = issued
    monkeypatch.setattr(service.artifact_store, "put", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    response = client.get(BASE + "/devices")
    assert response.status_code == 200 and response.json()["devices"][0]["artifact_id"]
    assert artifact_states(db) == ["ready"]


def test_a_numeric_revision_is_rebuilt_once(issued):
    db, service, client, device, first, calls = issued
    service.deployment["servers"]["s1"]["endpoint_revision"] = 0
    for _ in range(3):
        client.get(BASE + "/devices")
        client.get(f"{BASE}/devices/{device}/file")
    assert artifact_states(db) == ["superseded", "ready"]
