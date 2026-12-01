"""Per-device Xray clients (XHTTP and Reality) beside the AWG peer of a browser device."""
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
import uuid

import pytest

from test_browser_issuing import BASE, client_for, env, login  # noqa: F401  (env is a fixture)
from vpnpulse.auth import Identity
from vpnpulse.profile_service import ProfileServiceError
from vpnpulse.xray_issuing import XrayIssuer, xray_settings

PBK = "A" * 43
XRAY = {"host": "entry.example.invalid",
        "xhttp": {"port": 443, "path": "/a1b2c3/", "mode": "stream-up"},
        "reality": {"port": 8447, "public_key": PBK, "short_id": "0a1b2c3d"}}


class XrayRemote:
    def __init__(self, base):
        self.base, self.clients, self.down = base, {}, False

    def __getattr__(self, name):
        return getattr(self.base, name)

    def xray_add(self, *, server_id, client_id, label, idempotency_key):
        if self.down:
            raise RuntimeError("node unreachable")
        self.clients[label] = client_id
        return {"ok": True}

    def xray_remove(self, *, server_id, label, idempotency_key):
        if self.down:
            raise RuntimeError("node unreachable")
        self.clients.pop(label, None)
        return {"ok": True}


@pytest.fixture
def xenv(env):
    db, service, member, access, issuer, remote = env
    service.deployment["servers"]["s1"]["xray"] = dict(XRAY)
    service.provisioner = XrayRemote(remote)
    return db, service, member, access, issuer, service.provisioner


def ready_device(access, issuer, member, name="Phone"):
    device = access.add_device(member, name)
    issuer.issue(member, device, "s1", "awg-" + device[:8])
    return device


def test_device_gets_one_client_with_links_for_both_transports(xenv):
    db, service, member, access, issuer, remote = xenv
    client = client_for(service)
    login(client, access, member)
    device = ready_device(access, issuer, member)
    listed = client.get(BASE + "/devices").json()
    assert listed["links"] is True and listed["devices"][0]["links"] is None
    assert client.post(f"{BASE}/devices/{device}/links").json() == {"state": "active"}
    assert client.post(f"{BASE}/devices/{device}/links").json() == {"state": "active"}  # repeat: same client
    assert len(remote.clients) == 1
    links = client.get(f"{BASE}/devices/{device}/links").json()
    client_id = next(iter(remote.clients.values()))
    xhttp, reality = urlsplit(links["main"]), urlsplit(links["backup"])
    assert xhttp.username == reality.username == client_id
    assert (xhttp.hostname, xhttp.port, reality.port) == ("entry.example.invalid", 443, 8447)
    assert parse_qs(xhttp.query) == {"encryption": ["none"], "security": ["tls"], "sni": ["entry.example.invalid"],
                                     "fp": ["chrome"], "alpn": ["h2"], "type": ["xhttp"], "path": ["/a1b2c3/"],
                                     "mode": ["stream-up"]}
    query = parse_qs(reality.query)
    assert (query["security"], query["pbk"], query["sid"], query["flow"]) == (
        ["reality"], [PBK], ["0a1b2c3d"], ["xtls-rprx-vision-udp443"])
    assert client.get(BASE + "/devices").json()["devices"][0]["links"] == "active"
    # The credential is never stored in the database.
    for table in ("device_xray", "devices", "vpn_profiles"):
        assert client_id not in repr(db.execute(f"SELECT * FROM {table}").fetchall())


def test_device_without_ready_file_or_foreign_device_gets_nothing(xenv):
    db, service, member, access, issuer, remote = xenv
    client = client_for(service)
    login(client, access, member)
    bare = access.add_device(member, "No file yet")
    assert client.post(f"{BASE}/devices/{bare}/links").status_code == 404
    assert client.post(f"{BASE}/devices/{uuid.uuid4()}/links").status_code == 404
    assert client.get(f"{BASE}/devices/{bare}/links").status_code == 404
    assert remote.clients == {}


def test_removing_the_device_removes_the_client(xenv):
    db, service, member, access, issuer, remote = xenv
    client = client_for(service)
    login(client, access, member)
    device = ready_device(access, issuer, member)
    client.post(f"{BASE}/devices/{device}/links")
    assert client.delete(f"{BASE}/devices/{device}").json()["state"] == "revoked"
    assert remote.clients == {}
    assert db.execute("SELECT state FROM device_xray").fetchone()[0] == "removed"
    assert client.get(f"{BASE}/devices/{device}/links").status_code == 404


def test_node_down_during_removal_is_finished_by_recovery(xenv):
    db, service, member, access, issuer, remote = xenv
    device = ready_device(access, issuer, member)
    XrayIssuer(service).issue(member, device, "s1")
    remote.down = True
    access.mark_revoked(member, device)
    issuer.settle(device)
    assert len(remote.clients) == 1 and db.execute("SELECT state FROM device_xray").fetchone()[0] == "removing"
    remote.down = False
    issuer.recover()
    assert remote.clients == {} and db.execute("SELECT state FROM device_xray").fetchone()[0] == "removed"


def test_failed_add_leaves_nothing_and_can_be_retried(xenv):
    db, service, member, access, issuer, remote = xenv
    device = ready_device(access, issuer, member)
    xray = XrayIssuer(service)
    remote.down = True
    with pytest.raises(ProfileServiceError, match="xray_unavailable"):
        xray.issue(member, device, "s1")
    remote.down = False
    issuer.recover()
    assert db.execute("SELECT count(*) FROM device_xray WHERE state<>'removed'").fetchone()[0] == 0
    assert xray.issue(member, device, "s1") == "active" and len(remote.clients) == 1


def test_ban_removes_the_clients_with_the_awg_peers(xenv):
    db, service, member, access, issuer, remote = xenv
    start = service.store.now()
    clock = [start]
    service.store.now = lambda: clock[0]
    for name in ("Phone", "Laptop"):
        XrayIssuer(service).issue(member, ready_device(access, issuer, member, name), "s1")
    assert len(remote.clients) == 2
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member",
                                    external_event_id="telegram:ban-x", now=start)
    remote.down = True
    service.process_lifecycle_jobs()
    assert db.execute("SELECT state FROM access_lifecycle_jobs").fetchone()[0] == "failed"
    remote.down = False
    clock[0] = start + timedelta(hours=2)
    service.process_lifecycle_jobs()
    assert remote.clients == {}
    assert db.execute("SELECT state FROM access_lifecycle_jobs").fetchone()[0] == "completed"


def test_delete_reports_needs_review_while_the_client_is_still_on_the_host(xenv):
    db, service, member, access, issuer, remote = xenv
    client = client_for(service)
    login(client, access, member)
    device = ready_device(access, issuer, member)
    client.post(f"{BASE}/devices/{device}/links")
    real_remove = remote.xray_remove

    def awg_ok_xray_down(**kwargs):
        raise RuntimeError("node unreachable")

    remote.xray_remove = awg_ok_xray_down
    assert client.delete(f"{BASE}/devices/{device}").json()["state"] == "needs_review"
    remote.xray_remove = real_remove
    issuer.recover()
    assert remote.clients == {}


def test_member_banned_while_the_add_runs_gets_no_live_client(xenv):
    """Review finding 4: a ban and a whole leave pass finished during the call leave nothing live."""
    db, service, member, access, issuer, remote = xenv
    device = ready_device(access, issuer, member)
    real_add = remote.xray_add

    def add_then_ban(**kwargs):
        result = real_add(**kwargs)
        service.store.record_membership(Identity(1, "member"), "banned", source="chat_member",
                                        external_event_id="telegram:ban-during-add", now=service.store.now())
        return result

    remote.xray_add = add_then_ban
    with pytest.raises(ProfileServiceError, match="not_found"):
        XrayIssuer(service).issue(member, device, "s1")
    assert remote.clients == {}
    assert db.execute("SELECT state FROM device_xray").fetchone()[0] == "removed"


@pytest.mark.parametrize("change", [
    {"host": "bad host"}, {"xhttp": {"port": 443, "path": "no-slashes"}},
    {"reality": {"port": 8447, "public_key": "short", "short_id": "0a"}},
    {"reality": {"port": 70000, "public_key": PBK, "short_id": "0a"}}])
def test_wrong_deployment_block_is_refused_before_any_change(change):
    with pytest.raises(ProfileServiceError, match="invalid_config_xray"):
        xray_settings({"xray": {**XRAY, **change}})


def feed_of(client, device):
    url = client.get(f"{BASE}/devices/{device}/links").json()["feed"]
    return "/" + url.split("/", 3)[3]


def test_subscription_lists_both_links_and_empties_after_removal(xenv):
    db, service, member, access, issuer, remote = xenv
    service.config["access"]["browser_account_origin"] = "https://account.example.invalid"
    client = client_for(service)
    login(client, access, member)
    device = ready_device(access, issuer, member)
    client.post(f"{BASE}/devices/{device}/links")
    links = client.get(f"{BASE}/devices/{device}/links").json()
    assert links["feed"].startswith("https://account.example.invalid/api/v1/browser/feed/")
    path = feed_of(client, device)
    assert feed_of(client, device) == path  # the same address every time
    anonymous = client_for(service)
    answer = anonymous.get(path)
    assert answer.status_code == 200 and answer.headers["profile-update-interval"] == "1"
    assert answer.text.splitlines() == [links["main"], links["backup"]]
    assert answer.headers["cache-control"] == "no-store"
    token = path.rsplit("/", 1)[1]
    assert token not in repr(db.execute("SELECT * FROM device_xray").fetchall())  # only its hash is stored
    svg = client.get(f"{BASE}/devices/{device}/links/qr")
    assert svg.status_code == 200 and svg.headers["content-type"].startswith("image/svg+xml") and b"<svg" in svg.content
    client.delete(f"{BASE}/devices/{device}")
    emptied = anonymous.get(path)
    assert emptied.status_code == 200 and emptied.text == ""
    assert anonymous.get(path[:-1] + ("A" if path[-1] != "A" else "B")).status_code == 404
    assert anonymous.get(f"{BASE}/feed/short").status_code == 404


def test_subscription_of_a_banned_member_is_empty(xenv):
    db, service, member, access, issuer, remote = xenv
    service.config["access"]["browser_account_origin"] = "https://account.example.invalid"
    client = client_for(service)
    login(client, access, member)
    device = ready_device(access, issuer, member)
    client.post(f"{BASE}/devices/{device}/links")
    path = feed_of(client, device)
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member",
                                    external_event_id="telegram:ban-feed", now=service.store.now())
    answer = client_for(service).get(path)
    assert answer.status_code == 200 and answer.text == ""


def test_non_ascii_title_goes_as_base64(xenv):
    """Review stage 3: a Cyrillic title must not break the response (headers are latin-1)."""
    import base64
    db, service, member, access, issuer, remote = xenv
    service.config["access"].update(browser_account_origin="https://account.example.invalid", feed_title="Подключение")
    client = client_for(service)
    login(client, access, member)
    device = ready_device(access, issuer, member)
    client.post(f"{BASE}/devices/{device}/links")
    answer = client_for(service).get(feed_of(client, device))
    assert answer.status_code == 200
    assert answer.headers["profile-title"] == "base64:" + base64.b64encode("Подключение".encode()).decode()


def test_without_an_account_origin_there_is_no_subscription_address(xenv):
    db, service, member, access, issuer, remote = xenv
    service.config["access"].pop("browser_account_origin", None)
    client = client_for(service)
    login(client, access, member)
    device = ready_device(access, issuer, member)
    client.post(f"{BASE}/devices/{device}/links")
    links = client.get(f"{BASE}/devices/{device}/links").json()
    assert links["feed"] is None and links["main"].startswith("vless://")
    assert client.get(f"{BASE}/devices/{device}/links/qr").status_code == 404
