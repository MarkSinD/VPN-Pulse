"""Offline acceptance of invitation redemption, device isolation and uncertain peer changes."""
import base64
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import secrets

from fastapi.testclient import TestClient
import pytest

from test_profile_service import setup, ROOT
from vpnpulse.api import create_app
from vpnpulse.artifact_store import EncryptedArtifactStore
from vpnpulse.auth import Identity
from vpnpulse.browser_access import BrowserAccess
from vpnpulse.browser_issuing import BrowserIssuer, FIELDS
from vpnpulse.profile_service import ProfileServiceError
from vpnpulse.storage import connect, SqliteStore
from vpnpulse.telegram import NoMembership

BASE = "/api/v1/browser"
ORIGIN = "https://example.invalid"
KEY = base64.b64encode(bytes(range(32))).decode()


class Remote:
    def __init__(self):
        self.peers = set()
        self.block_remove = False
        self.psk = base64.b64encode(secrets.token_bytes(32)).decode()
        self.issued = []

    def issue(self, *, public_key, address, **kwargs):
        self.issued.append(address)
        self.peers.add(public_key)
        return {"preshared_key": self.psk}

    def revoke(self, *, public_key, **kwargs):
        if not self.block_remove:
            self.peers.discard(public_key)
        return {"ok": True}

    def inspect(self, **kwargs):
        fps = [hashlib.sha256(k.encode()).hexdigest()[:12] for k in self.peers]
        return {"ok": True, "live_checked": True, "fingerprints": fps, "live_fingerprints": fps,
                "live_peers": []}


@pytest.fixture
def env(tmp_path):
    remote = Remote()
    db, service, member = setup(tmp_path, remote)
    service.artifact_store = EncryptedArtifactStore(tmp_path / "blobs", secrets.token_bytes(32))
    service.config["servers"][0]["type"] = "awg-host"
    service.config["access"]["browser_server_id"] = "s1"
    service.deployment["servers"]["s1"] = {
        "addresses": [f"192.0.2.{i}/32" for i in range(1,8)], "ula_prefix": "fd00::/64",
        "dns": ["192.0.2.53"], "endpoint_revision": "one", "endpoint": "entry.example.invalid:12345",
        "server_public_key": KEY, "profile": {**dict.fromkeys(FIELDS, "1"), "MTU": 1280,
        "ContentPaddingAddition": "0-16", "allowed_ips": ["0.0.0.0/0","::/0"], "persistent_keepalive": 25}}
    return db, service, member, BrowserAccess(service.store, "s1"), BrowserIssuer(service), remote


def client_for(service, checker=None, limits=False):
    app = create_app(store=service.store, config=service.config, bot_token="", membership=checker or NoMembership(),
                     analytics_schema=ROOT/"contracts/analytics-events.schema.json", status_provider=lambda _: {},
                     profile_service=service, limits=limits)
    return TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN})


def login(client, access, member):
    _, token = access.invitation(member)
    r = client.post(BASE+"/session", json={"token": token})
    assert r.status_code == 204, r.text
    return token, r.headers["set-cookie"]


def test_native_download_is_stable_and_secrets_stay_out_of_sqlite_and_logs(env, caplog):
    db, service, member, access, _, remote = env
    client = client_for(service)
    invite, cookie = login(client, access, member)
    assert all(x in cookie.lower() for x in ("httponly", "secure", "samesite=lax", "max-age=2592000"))
    ids, files = [], []
    for i in range(2):
        device = client.post(BASE+"/devices", json={"name": f"Device {i}"}).json()["id"]
        ids.append(device)
        path = f"{BASE}/devices/{device}"
        headers = {"Idempotency-Key": f"request-test-{i}"}
        first = client.post(path+"/profile", headers=headers)
        assert first.status_code == 201, first.text
        assert first.json() == client.post(path+"/profile", headers=headers).json()
        response = client.get(path+"/file")
        assert response.status_code == 200 and response.content == client.get(path+"/file").content
        assert response.headers["cache-control"] == "no-store"
        assert len(response.headers["content-disposition"].split('"')[1].removesuffix(".conf")) <= 15
        values = dict(line.split(" = ", 1) for line in response.text.splitlines() if " = " in line)
        assert set(FIELDS) | {"PrivateKey","PublicKey","PresharedKey","Address","DNS","Endpoint",
                             "AllowedIPs","PersistentKeepalive"} == set(values)
        assert values["PresharedKey"] == remote.psk and len(base64.b64decode(values["PrivateKey"])) == 32
        assert "/128" in values["Address"] and "," not in remote.issued[-1]
        files.append(values)
    assert files[0]["Address"] != files[1]["Address"]
    assert client.post(f"{BASE}/devices/{ids[1]}/profile", headers={"Idempotency-Key":"request-test-0"}).status_code == 409
    path = f"{BASE}/devices/{ids[0]}"
    assert client.delete(path, headers={"Idempotency-Key":"request-test-0"}).status_code == 409
    assert client.delete(path, headers={"Idempotency-Key":"remove-first"}).json()["state"] == "revoked"
    assert client.delete(path, headers={"Idempotency-Key":"remove-first"}).status_code == 202
    assert client.get(f"{BASE}/devices/{ids[0]}/file").status_code == 404
    assert len(remote.peers) == 1 and client.get(f"{BASE}/devices/{ids[1]}/file").status_code == 200
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    filename = db.execute("PRAGMA database_list").fetchone()[2]
    storage = Path(filename).read_bytes() + b"".join(p.read_bytes() for p in service.artifact_store.root.glob("*.bin"))
    for secret in (remote.psk, files[0]["PrivateKey"], invite, client.cookies.get("account_session")):
        assert secret.encode() not in storage and secret not in caplog.text
    # Even explicitly substituting the browser token in the Telegram cookie cannot cross auth methods.
    client.cookies.set("vpnpulse_session", client.cookies.get("account_session"))
    assert client.get("/api/v1/admin/overview").status_code in (401,403)
    client.delete(BASE+"/session")
    assert client.get(BASE+"/devices").status_code == 401


@pytest.mark.parametrize("stage", ["remote","after_apply","no_psk","put","after_put","artifact_row","publish"])
@pytest.mark.parametrize("crash", [False, True])
def test_failure_windows_and_crash_recovery(env, monkeypatch, stage, crash):
    _, service, member, access, issuer, remote = env
    device = access.add_device(member, "Phone")
    class PowerLoss(BaseException): pass
    problem = PowerLoss if crash else RuntimeError
    def intercept(target, method, after=False):
        original = getattr(target, method)
        def fail(*args, **kwargs):
            if after: original(*args, **kwargs)
            raise problem()
        monkeypatch.setattr(target, method, fail)
    if stage == "remote": intercept(remote, "issue")
    if stage == "after_apply": intercept(remote, "issue", True)
    if stage == "no_psk":
        original = remote.issue
        def incomplete(**kwargs):
            original(**kwargs)
            if crash: raise PowerLoss()
            return {}
        monkeypatch.setattr(remote, "issue", incomplete)
    if stage in ("put", "after_put"): intercept(service.artifact_store, "put", stage == "after_put")
    if stage == "artifact_row": intercept(service.store, "add_profile_artifact", True)
    if stage == "publish": intercept(service.store, "mark_profile_artifact_ready")
    if crash:
        with pytest.raises(PowerLoss): issuer.issue(member, device, "s1", "test-request")
    else:
        assert issuer.issue(member, device, "s1", "test-request")["state"] == "failed"
    BrowserIssuer(service).recover()
    row = service.store.db.execute("SELECT id,state FROM vpn_profiles").fetchone()
    assert not list(service.artifact_store.root.glob("*.bin"))
    assert row[1] == "failed" and not remote.peers and service.store.current_profile_artifact(row[0]) is None
    assert service.store.db.execute("SELECT state FROM address_leases").fetchone()[0] == "quarantine"


def test_uncertain_removal_retries_and_published_attachment_survives_restart(env, monkeypatch):
    db, service, member, access, issuer, remote = env
    device = access.add_device(member, "Phone")
    remote.block_remove = True
    with monkeypatch.context() as patch:
        patch.setattr(service.artifact_store, "put", lambda *args, **kw: (_ for _ in ()).throw(OSError()))
        assert issuer.issue(member, device, "s1", "first")["state"] == "needs_review"
    assert db.execute("SELECT state FROM address_leases").fetchone()[0] == "leased"
    remote.block_remove = False
    BrowserIssuer(service).recover()
    assert issuer.issue(member, device, "s1", "next")["state"] == "applied"
    BrowserIssuer(service).recover()
    assert len(remote.peers) == 1 and db.execute("SELECT COUNT(*) FROM profile_artifacts WHERE state='ready'").fetchone()[0] == 1


@pytest.mark.parametrize("field", FIELDS)
def test_missing_required_v3_field_stops_before_remote(env, field):
    db, service, member, access, issuer, remote = env
    del service.deployment["servers"]["s1"]["profile"][field]
    with pytest.raises(ProfileServiceError, match="invalid_config_"+field):
        issuer.issue(member, access.add_device(member,"Phone"), "s1", "test-id")
    assert not remote.issued
    assert db.execute("SELECT COUNT(*) FROM address_leases").fetchone()[0] == 0


def test_atomic_limit_and_duplicate_issue(env):
    db, service, member, access, issuer, remote = env
    device = access.add_device(member,"First")
    access.add_device(member,"Second")
    def add(i):
        try: return access.add_device(member, str(i))
        except ValueError: return None
    with ThreadPoolExecutor(2) as pool:
        winners = list(pool.map(add, range(2)))
        assert sum(bool(x) for x in winners) == 1
        results = list(pool.map(lambda _: issuer.issue(member, device, "s1", "same"), range(2)))
    assert results[0] == results[1] and len(remote.issued) == 1


def test_invitation_exchange_atomic_neutral_and_origin_required(env):
    _, service, member, access, _, _ = env
    client = client_for(service)
    ident, token = access.invitation(member)
    assert client.post(BASE+"/session", json={"token": token}, headers={"Origin":"https://other.invalid"}).status_code == 403
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda _: client.post(BASE+"/session", json={"token": token}), range(2)))
    assert sorted(x.status_code for x in replies) == [204,403]
    used = next(x for x in replies if x.status_code == 403)
    for column in ("revoked_at","expires_at"):
        ident, token = access.invitation(member)
        with access.db: access.db.execute(f"UPDATE invitations SET {column}='2000' WHERE id=?", (ident,))
        r = client.post(BASE+"/session",json={"token":token})
        assert r.status_code == 403 and r.json()["code"] == used.json()["code"]


@pytest.mark.parametrize("state", ["left","banned","local_revoke"])
def test_access_change_and_isolation(env, state):
    db, service, member, access, issuer, _ = env
    class Checker:
        state = "active"
        def current_state(self, user_id): return self.state
    checker = Checker()
    client = client_for(service, checker)
    login(client, access, member)
    device = access.add_device(member,"First")
    item = issuer.issue(member,device,"s1","first")
    other = service.store.record_membership(Identity(2,"member"), "active", source="admin_import")
    service.store.grant_access(other,"s1",actor="owner",reason="test")
    stranger = client_for(service)
    login(stranger,access,other)
    path = f"{BASE}/devices/{device}"
    assert stranger.get(path+"/file").status_code == 404
    assert stranger.delete(path).status_code == 404
    assert stranger.get(BASE+"/operations/"+item["operation_id"]).status_code == 404
    if state == "local_revoke":
        with db: db.execute("UPDATE access_grants SET state='suspended' WHERE member_id=?", (member,))
    else: checker.state = state
    assert client.get(path+"/file").status_code == 403
    if state != "local_revoke":
        assert db.execute("SELECT membership_state FROM members WHERE id=?", (member,)).fetchone()[0] == state
    checker.state = None
    assert client.post(path+"/profile", headers={"Idempotency-Key":"next-request"}).status_code in (401,403)


@pytest.mark.parametrize("corrupt", [True, False])
def test_corrupt_blob_or_wrong_key_is_safe_error(env, corrupt):
    _, service, member, access, issuer, _ = env
    client = client_for(service)
    login(client, access, member)
    device = access.add_device(member,"Phone")
    issuer.issue(member, device, "s1","start")
    if corrupt: next(service.artifact_store.root.glob("*.bin")).write_bytes(b"damaged")
    else: service.artifact_store.key = secrets.token_bytes(32)
    r = client.get(f"{BASE}/devices/{device}/file")
    assert r.status_code == 503 and r.json()["code"] == "ARTIFACT_UNAVAILABLE"
    page = client.get(f"{BASE}/devices/{device}/file",headers={"Accept":"text/html"})
    assert page.status_code == 503 and 'href="/account/"' in page.text


@pytest.mark.parametrize("disk,live", [(True, False), (False, True)])
def test_reconcile_requires_both_observations(env, disk, live):
    _, service, member, access, issuer, remote = env
    issuer.issue(member, access.add_device(member,"Phone"), "s1","request")
    seen = remote.inspect()["fingerprints"]
    remote.inspect = lambda **kw: {"fingerprints": seen if disk else [], "live_checked": True,
                                   "live_fingerprints": seen if live else [], "live_peers": []}
    report = service.reconcile(server_id="s1")
    assert not report["ok"] and report["missing_managed"] == seen and report["disk_live_drift"] == seen
    assert len(remote.peers) == 1


def test_file_preview_is_public_and_does_not_spend_invite(tmp_path, env, monkeypatch):
    from vpnpulse.serve import build_app
    from test_cli import run_cli
    import json
    import yaml
    from test_store import CONFIG
    assert run_cli("init", "--dir", tmp_path/"site")[0] == 0
    db, service, member, access, _, remote = env
    path = tmp_path/"site"/"config.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    config.update(access=service.config["access"], servers=[{**CONFIG["servers"][0],
                  "access": service.config["servers"][0]["access"]}])
    config["storage"]["database"] = db.execute("PRAGMA database_list").fetchone()[2]
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    secret_dir = path.parent/"secrets"
    (secret_dir/"member-identity.key").write_text("identity")
    artifact_key = secret_dir/"test-key"
    EncryptedArtifactStore.generate_key_file(artifact_key)
    deployment = {**service.deployment, "artifact_store":{"enabled":True,"key_file":str(artifact_key),
                                                          "root":str(tmp_path/"attachments")}}
    (secret_dir/"access-deployment.json").write_text(json.dumps(deployment))
    monkeypatch.setattr("vpnpulse.serve.SshProvisioner", lambda deployment: remote)
    def cli(*args):
        code, result = run_cli("account", *args, "--config", path)
        assert code == 0, result.text
        return result.text
    link = cli("invite-create", member, ORIGIN)
    token = link.rsplit("#", 1)[1]
    listed = json.loads(cli("invite-list", member))
    assert listed["id"] and token not in str(listed)
    assert member in cli("find", member)
    app = build_app(path)
    with TestClient(app, base_url=ORIGIN, headers={"Origin":ORIGIN}) as client:
        for method in (client.get, client.head):
            r = method(link)
            assert r.status_code == 200 and r.headers["referrer-policy"] == "no-referrer"
            assert r.headers["x-robots-tag"] == "noindex, nofollow"
            assert token not in r.text and "telegram" not in r.text.lower()
        assert access.invited(token) == member
        assert client.post(BASE+"/session",json={"token":token}).status_code == 204
        device = client.post(BASE+"/devices",json={"name":"Test"}).json()["id"]
        assert client.post(f"{BASE}/devices/{device}/profile", headers={"Idempotency-Key":"install-test"}).status_code == 201
        assert client.get(f"{BASE}/devices/{device}/file").status_code == 200
        assert device in cli("devices", member)
        cli("device-revoke", member, device)
        assert client.get(f"{BASE}/devices/{device}/file").status_code == 404
        cli("sessions-revoke", member)
        assert client.get(BASE+"/devices").status_code == 401
        ident, token = access.invitation(member)
        cli("invite-revoke", ident)
        assert not access.invited(token)



def test_offline_after_reopening_database_uses_persisted_membership(env):
    db, service, member, access, _, _ = env
    from vpnpulse.telegram import TelegramMembership
    def offline(*args, **kwargs): raise OSError()
    checker = TelegramMembership("test", 11, opener=offline)
    _, token = access.invitation(member)
    filename = db.execute("PRAGMA database_list").fetchone()[2]
    reopened = connect(filename)
    try:
        service.store = SqliteStore(reopened, config=service.config, identity_key="identity", pepper="pepper",
            now=service.store.now, analytics_schema=ROOT/"contracts/analytics-events.schema.json")
        client = client_for(service, checker)
        assert client.post(BASE+"/session",json={"token":token}).status_code == 204
        assert client.get(BASE+"/devices").status_code == 200
    finally:
        reopened.close()


def test_server_side_session_revocation_and_nat_limit(env):
    _, service, member, access, _, _ = env
    client = client_for(service, limits=True)
    clock = service.store.now()
    service.store.now = lambda: clock
    token, _ = login(client, access, member)
    cookie = client.cookies.get("account_session")
    service.store.revoke_session(cookie)
    assert client.get(BASE+"/devices").status_code == 401
    for _ in range(31):
        result = client.post(BASE+"/session",json={"token":token})
    assert result.status_code == 429 and int(result.headers["retry-after"]) <= 2
    login(client, access, member)


def test_committed_ready_remains_downloadable_on_restart(env, monkeypatch):
    db, service, member, access, issuer, remote = env
    device = access.add_device(member, "Phone")
    publish = service.store.mark_profile_artifact_ready
    class PowerLoss(BaseException): pass
    def crash(*args):
        publish(*args)
        raise PowerLoss()
    monkeypatch.setattr(service.store, "mark_profile_artifact_ready", crash)
    with pytest.raises(PowerLoss): issuer.issue(member, device, "s1", "ready-crash")
    BrowserIssuer(service).recover()
    client = client_for(service)
    login(client, access, member)
    assert client.get(f"{BASE}/devices/{device}/file").status_code == 200 and len(remote.peers) == 1


def test_old_profile_does_not_block_device(env):
    _, service, member, access, issuer, _ = env
    service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="legacy")
    device = access.add_device(member,"Phone")
    assert issuer.issue(member, device, "s1","another")["state"] == "applied"
    assert len(service.store.member_profiles(member)) == 2

def test_interrupted_reservation_before_remote_is_closed(env, monkeypatch):
    db, service, member, access, issuer, remote = env
    device = access.add_device(member, "Phone")
    class Interruption(BaseException): pass
    with monkeypatch.context() as patch:
        patch.setattr(service.store, "set_profile_operation", lambda *args: (_ for _ in ()).throw(Interruption()))
        with pytest.raises(Interruption): issuer.issue(member, device, "s1", "lost")
    assert not remote.peers and not remote.issued
    BrowserIssuer(service).recover()
    assert db.execute("SELECT state FROM profile_operations").fetchone()[0] == "failed"
    assert db.execute("SELECT state FROM address_leases").fetchone()[0] == "quarantine"


def test_revoke_and_issue_races_never_publish_the_removed_device(env, monkeypatch):
    db, service, member, access, issuer, remote = env
    device = access.add_device(member, "Phone")
    issue = remote.issue
    def remove_during_ssh(**kwargs):
        result = issue(**kwargs)
        access.mark_revoked(member,device)
        return result
    monkeypatch.setattr(remote, "issue", remove_during_ssh)
    result = issuer.issue(member, device, "s1", "race")
    assert not remote.peers and result["state"] == "failed"
    assert service.store.current_profile_artifact(result["profile_id"]) is None


def test_two_new_device_issuances_compete_for_last_slot(env):
    db, service, member, access, issuer, remote = env
    access.add_device(member, "First")
    access.add_device(member, "Second")
    def enroll(i):
        try: device = access.add_device(member,str(i))
        except ValueError: return None
        return issuer.issue(member, device, "s1", f"enroll-{i}")
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(enroll, (3,4)))
    assert sum(bool(x) for x in results) == 1
    assert len(remote.peers) == 1 and len(access.devices(member)) == 3



def test_add_remove_cycles_cannot_drain_the_address_pool(env):
    """M-07 С1: removed devices count towards a daily cap, so one member cannot empty the pool."""
    db, service, member, access, issuer, remote = env
    start = service.store.now()
    clock = [start]
    service.store.now = lambda: clock[0]
    for i in range(6):
        device = access.add_device(member, f"d{i}")
        issuer.issue(member, device, "s1", f"cycle-{i}")
        assert access.mark_revoked(member, device)
        issuer.settle(device)
    with pytest.raises(ValueError, match="device_daily_limit"):
        access.add_device(member, "seventh")
    # Six of the seven addresses wait in quarantine; one stays free for everyone else.
    assert db.execute("SELECT COUNT(*) FROM address_leases WHERE state='quarantine'").fetchone()[0] == 6
    clock[0] = start + timedelta(days=1, minutes=1)
    assert access.add_device(member, "next day")


def test_daily_device_cap_reaches_the_account_page(env):
    db, service, member, access, issuer, remote = env
    service.config["access"]["browser_device_daily_limit"] = 1
    client = client_for(service)
    login(client, access, member)
    assert client.post(BASE + "/devices", json={"name": "one"}).status_code == 201
    r = client.post(BASE + "/devices", json={"name": "two"})
    assert r.status_code == 409 and r.json()["code"] == "DEVICE_DAILY_LIMIT"


def test_ban_is_applied_as_soon_as_the_node_is_back(env):
    """M-07 С2: the retry pause of a failed revoke is not a grace; a banned member keeps no peer."""
    db, service, member, access, issuer, remote = env
    start = service.store.now()
    clock = [start]
    service.store.now = lambda: clock[0]
    device = access.add_device(member, "phone")
    issuer.issue(member, device, "s1", "first")
    assert len(remote.peers) == 1
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member",
                                    external_event_id="telegram:ban", now=start)
    real_revoke, down = remote.revoke, [True]

    def revoke(**kwargs):
        if down[0]:
            raise RuntimeError("node unreachable")
        return real_revoke(**kwargs)

    remote.revoke = revoke
    service.process_lifecycle_jobs()
    assert len(remote.peers) == 1
    assert db.execute("SELECT state FROM access_lifecycle_jobs").fetchone()[0] == "failed"
    down[0] = False
    clock[0] = start + timedelta(seconds=30)  # node is back, the job's retry is still in the future
    issuer.recover()
    assert remote.peers == set()
    assert db.execute("SELECT error_code FROM profile_operations WHERE operation='revoke'").fetchone()[0] != "MEMBER_RETURNED"


def test_links_live_a_day_sessions_a_month_and_everywhere_closes_all(env):
    """M-07 Н1/Н2."""
    db, service, member, access, issuer, remote = env
    _, token = access.invitation(member)
    created, expires = db.execute("SELECT created_at,expires_at FROM invitations").fetchone()
    from datetime import datetime
    assert datetime.fromisoformat(expires) - datetime.fromisoformat(created) == timedelta(hours=24)
    first, second = client_for(service), client_for(service)
    _, cookie = login(first, access, member)
    login(second, access, member)
    assert "Max-Age=2592000" in cookie
    assert first.delete(BASE + "/session?everywhere=true").status_code == 204
    assert second.get(BASE + "/devices").status_code == 401
    assert db.execute("SELECT count(*) FROM web_sessions WHERE revoked_at IS NULL").fetchone()[0] == 0


def test_online_calls_have_a_per_member_budget(env):
    """M-07 Н4: each online check asks Telegram; one member cannot spend the bot's limit."""
    db, service, member, access, issuer, remote = env
    client = client_for(service, limits=True)
    login(client, access, member)
    device = access.add_device(member, "phone")
    codes = [client.get(f"{BASE}/devices/{device}/file").status_code for _ in range(31)]
    assert codes[:30] == [404] * 30 and codes[30] == 429
