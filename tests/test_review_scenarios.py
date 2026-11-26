"""Review scenarios of 2026-11-25. Synthetic data only; the real helper code runs against a fake awg.

At a74b6ad these fail on purpose: each failure is one finding of REVIEW-m03-m04-2026-11-25.md.
"""
import secrets
import threading
import time
from datetime import timedelta

import pytest
from realhelper import RealHelper
from test_browser_issuing import BASE, KEY, client_for, login
from test_profile_service import setup, NOW
from vpnpulse.artifact_store import EncryptedArtifactStore
from vpnpulse.auth import Identity
from vpnpulse.browser_access import BrowserAccess
from vpnpulse.browser_issuing import BrowserIssuer, FIELDS
from vpnpulse.profile_service import ProfileServiceError


@pytest.fixture
def env(tmp_path):
    remote = RealHelper(tmp_path)
    db, service, member = setup(tmp_path, remote)
    service.artifact_store = EncryptedArtifactStore(tmp_path / "blobs", secrets.token_bytes(32))
    service.config["servers"][0]["type"] = "awg-host"
    service.config["access"]["browser_server_id"] = "s1"
    service.deployment["servers"]["s1"] = {
        "addresses": [f"192.0.2.{i}/32" for i in range(1, 8)], "ula_prefix": "fd00::/64",
        "dns": ["192.0.2.53"], "endpoint_revision": "one", "endpoint": "entry.example.invalid:12345",
        "server_public_key": KEY, "profile": {**dict.fromkeys(FIELDS, "1"), "MTU": 1280,
        "ContentPaddingAddition": "0-16", "allowed_ips": ["0.0.0.0/0", "::/0"], "persistent_keepalive": 25}}
    return db, service, member, BrowserAccess(service.store, "s1"), BrowserIssuer(service), remote


def device(client, name):
    return client.post(BASE + "/devices", json={"name": name}).json()["id"]


def test_full_path_with_real_helper(env):
    db, service, member, access, issuer, remote = env
    c = client_for(service)
    login(c, access, member)
    ids = [device(c, n) for n in ("phone", "pc", "tv")]
    for i, d in enumerate(ids):
        r = c.post(f"{BASE}/devices/{d}/profile", headers={"Idempotency-Key": f"00000000-0000-4000-8000-00000000000{i}"})
        assert r.status_code == 201, r.text
        assert c.get(f"{BASE}/devices/{d}/file").status_code == 200
    assert len(remote.live()) == 3 and len(remote.disk()) == 3
    assert service.reconcile(server_id="s1")["ok"] is True
    r = c.delete(f"{BASE}/devices/{ids[0]}")
    assert r.json()["state"] == "revoked"
    assert len(remote.live()) == 2 and len(remote.disk()) == 2
    assert c.get(f"{BASE}/devices/{ids[1]}/file").status_code == 200


def test_leaver_with_three_devices_while_vpn_server_is_down(env):
    db, service, member, access, issuer, remote = env
    clock = [service.store.now()]
    service.store.now = lambda: clock[0]
    for n in ("a", "b", "c"):
        issuer.issue(member, access.add_device(member, n), "s1", "browser:req-" + n + "-000")
    assert len(remote.live()) == 3
    remote.offline = True
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member", now=clock[0])
    for _ in range(60 * 3):
        clock[0] += timedelta(minutes=1)
        issuer.recover()
        service.process_lifecycle_jobs()
    remote.offline = False
    for _ in range(60 * 24):
        clock[0] += timedelta(minutes=1)
        issuer.recover()
        service.process_lifecycle_jobs()
        if not remote.live():
            break
    print("LIVE PEERS LEFT:", len(remote.live()),
          db.execute("SELECT state,attempts,last_error FROM access_lifecycle_jobs").fetchall(),
          db.execute("SELECT state FROM vpn_profiles").fetchall())
    assert len(remote.live()) == 0


def test_rejoin_seen_only_through_telegram_check(env):
    db, service, member, access, issuer, remote = env

    class Checker:
        state = "active"
        def current_state(self, uid): return self.state
        def role_for(self, uid): return "member"
    ch = Checker()
    c = client_for(service, ch)
    login(c, access, member)
    d = device(c, "phone")
    assert c.post(f"{BASE}/devices/{d}/profile", headers={"Idempotency-Key": "aaaaaaaaaa"}).status_code == 201
    ch.state = "left"
    assert c.get(f"{BASE}/devices/{d}/file").status_code == 403
    ch.state = "active"
    _, token = access.invitation(member)
    r1 = c.post(BASE + "/session", json={"token": token}).status_code
    service.store.record_membership(Identity(1, "member"), "active", source="session", now=service.store.now())
    r2 = c.post(BASE + "/session", json={"token": token}).status_code
    print("after rejoin:", r1, "same invitation again after Mini App login:", r2)
    # Two separate guarantees (fixes stage 3): a fresh Telegram answer lets the returning member
    # sign in, and an invitation stays single-use. The original `r2 == 204` reused one invitation.
    assert r1 == 204
    assert r2 == 403


def test_leave_grace_is_ignored_on_browser_check(env):
    db, service, member, access, issuer, remote = env
    service.config["access"]["leave_grace_hours"] = 24

    class Checker:
        state = "active"
        def current_state(self, uid): return self.state
    ch = Checker()
    c = client_for(service, ch)
    login(c, access, member)
    d = device(c, "phone")
    c.post(f"{BASE}/devices/{d}/profile", headers={"Idempotency-Key": "aaaaaaaaaa"})
    ch.state = "left"
    c.get(f"{BASE}/devices/{d}/file")
    service.process_lifecycle_jobs()
    print("peers after accidental leave:", len(remote.live()))
    assert len(remote.live()) == 1


def test_download_waits_for_dead_vpn_server(env):
    db, service, member, access, issuer, remote = env
    c = client_for(service)
    login(c, access, member)
    d1, d2 = device(c, "a"), device(c, "b")
    for i, d in enumerate((d1, d2)):
        c.post(f"{BASE}/devices/{d}/profile", headers={"Idempotency-Key": f"aaaaaaaaa{i}"})

    def slow(**kw):
        time.sleep(3)
        raise TimeoutError()
    remote.revoke = slow
    t = threading.Thread(target=lambda: c.delete(f"{BASE}/devices/{d1}"))
    t.start()
    time.sleep(0.4)
    s = time.time()
    r = c.get(f"{BASE}/devices/{d2}/file")
    took = time.time() - s
    t.join()
    print("download took", round(took, 2), r.status_code)
    assert took < 1


def test_ipv4_only_routes_rejected(env):
    db, service, member, access, issuer, remote = env
    s = service.deployment["servers"]["s1"]
    del s["ula_prefix"]
    s["profile"]["allowed_ips"] = ["0.0.0.0/0"]
    with pytest.raises(ProfileServiceError):
        issuer.issue(member, access.add_device(member, "x"), "s1", "browser:abcdefgh")


def test_reality_profile_does_not_stop_the_others(env):
    db, service, member, access, issuer, remote = env
    for n in ("a", "b"):
        issuer.issue(member, access.add_device(member, n), "s1", "browser:req-" + n + "-000")
    db.execute("INSERT INTO servers VALUES ('r1','r1','awg-host',1,1,'t','t')")
    service.store.grant_access(member, "r1", actor="o", reason="t", now=NOW)
    db.execute("INSERT INTO vpn_profiles(id,member_id,server_id,grant_id,public_key,public_key_fingerprint,address,"
               "state,created_at,updated_at,profile_kind) SELECT 'rp',?,'r1',id,'k','f','','applied','2030','2030',"
               "'reality' FROM access_grants WHERE server_id='r1'", (member,))
    db.commit()
    clock = [service.store.now()]
    service.store.now = lambda: clock[0]
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member", now=NOW)
    for _ in range(600):
        clock[0] += timedelta(minutes=1)
        issuer.recover()
        service.process_lifecycle_jobs()
    print("live after ban:", len(remote.live()))
    assert len(remote.live()) == 0


def test_repeated_failures_drain_pool(env):
    db, service, member, access, issuer, remote = env
    remote.config["managed_subnet"] = "198.51.100.0/24"
    d = access.add_device(member, "x")
    codes = []
    for i in range(10):
        try:
            codes.append(issuer.issue(member, d, "s1", f"browser:req-{i:04d}-x")["state"])
        except ProfileServiceError as e:
            codes.append(e.code)
    print(codes)
    assert "address_pool_exhausted" not in codes


def test_server_side_peer_lost_after_reboot_is_visible(env):
    """Interface restarted without the peer: reconcile must report it."""
    db, service, member, access, issuer, remote = env
    issuer.issue(member, access.add_device(member, "x"), "s1", "browser:abcdefgh")
    remote.state.write_text("{}")
    rep = service.reconcile(server_id="s1")
    print(rep)
    assert rep["ok"] is False and rep["missing_live"]


def test_job_interrupted_by_restart(env):
    db, service, member, access, issuer, remote = env
    clock = [service.store.now()]; service.store.now = lambda: clock[0]
    issuer.issue(member, access.add_device(member, "a"), "s1", "browser:req-a-000")
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member", now=clock[0])
    class Kill(BaseException): pass
    orig = service.revoke
    service.revoke = lambda **kw: (_ for _ in ()).throw(Kill())
    with pytest.raises(Kill): service.process_lifecycle_jobs()
    service.revoke = orig
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member", external_event_id="again", now=clock[0])
    for _ in range(600):
        clock[0] += timedelta(minutes=1); issuer.recover(); service.process_lifecycle_jobs()
    print("after restart, 10h later, live peers:", len(remote.live()), db.execute("SELECT state FROM access_lifecycle_jobs").fetchall())
    assert not remote.live()

def test_file_follows_changed_server_parameters(env):
    db, service, member, access, issuer, remote = env
    c = client_for(service); login(c, access, member); d = device(c, "p")
    c.post(f"{BASE}/devices/{d}/profile", headers={"Idempotency-Key": "aaaaaaaaaa"})
    before = dict(l.split(" = ", 1) for l in c.get(f"{BASE}/devices/{d}/file").text.splitlines() if " = " in l)
    service.deployment["servers"]["s1"]["endpoint"] = "entry.example.invalid:40000"
    service.deployment["servers"]["s1"]["endpoint_revision"] = "two"
    r = c.get(f"{BASE}/devices/{d}/file")
    lines = dict(l.split(" = ", 1) for l in r.text.splitlines() if " = " in l)
    print("file after port change:", r.status_code, lines["Endpoint"])
    assert lines["Endpoint"] == "entry.example.invalid:40000"
    assert lines["PrivateKey"] == before["PrivateKey"] and lines["PresharedKey"] == before["PresharedKey"]
    assert lines["Address"] == before["Address"] and len(remote.live()) == 1


@pytest.mark.parametrize("mini_app_first", [False, True])
def test_owner_can_fix_rejoin(env, mini_app_first):
    db, service, member, access, issuer, remote = env
    class Checker:
        state = "active"
        def current_state(self, uid): return self.state
    ch = Checker(); c = client_for(service, ch); login(c, access, member)
    ch.state = "left"
    c.post(BASE + "/devices", json={"name": "x"})
    d = access.add_device(member, "y")
    c.get(f"{BASE}/devices/{d}/file")
    ch.state = "active"
    if mini_app_first:
        service.store.record_membership(Identity(1, "member"), "active", source="session")
    service.store.record_membership(Identity(1, "member"), "active", source="admin_import")
    _, token = access.invitation(member)
    code = c.post(BASE + "/session", json={"token": token}).status_code
    print("mini app first:", mini_app_first, "-> after owner import:", code)
    assert code == 204
