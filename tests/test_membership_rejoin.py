"""Leave, ban and return: one rule set for bot events, the browser site and the owner."""
from datetime import datetime, timedelta
import io
import json

from test_browser_issuing import BASE, client_for, env, login  # noqa: F401  (env is a fixture)
from vpnpulse.auth import Identity
from vpnpulse.telegram import TelegramMembership


class Checker:
    def __init__(self, state="active"):
        self.state = state

    def current_state(self, user_id):
        return self.state


def jobs(db):
    return db.execute("SELECT state,due_at FROM access_lifecycle_jobs ORDER BY created_at").fetchall()


def state_of(db, member):
    return db.execute("SELECT membership_state FROM members WHERE id=?", (member,)).fetchone()[0]


def test_leave_seen_by_site_denies_now_and_revokes_after_grace(env):
    db, service, member, access, issuer, remote = env
    service.config["access"]["leave_grace_hours"] = 24
    checker = Checker()
    client = client_for(service, checker)
    login(client, access, member)
    device = access.add_device(member, "Phone")
    issuer.issue(member, device, "s1", "browser:grace-test")
    checker.state = "left"
    assert client.get(f"{BASE}/devices/{device}/file").status_code == 403
    assert client.get(f"{BASE}/devices").status_code == 403
    (state, due), = jobs(db)
    assert state == "pending"
    assert datetime.fromisoformat(due.replace("Z", "+00:00")) >= service.store.now() + timedelta(hours=24)
    service.process_lifecycle_jobs()
    assert len(remote.peers) == 1
    source = db.execute("SELECT source FROM membership_events ORDER BY rowid DESC").fetchone()[0]
    assert source == "chat_member"


def test_ban_seen_by_site_revokes_now_and_ends_sessions(env):
    db, service, member, access, issuer, remote = env
    checker = Checker()
    client = client_for(service, checker)
    login(client, access, member)
    device = access.add_device(member, "Phone")
    issuer.issue(member, device, "s1", "browser:ban-test")
    checker.state = "banned"
    assert client.get(f"{BASE}/devices/{device}/file").status_code == 403
    checker.state = "active"
    assert client.get(f"{BASE}/devices").status_code == 401
    assert service.process_lifecycle_jobs() == {"processed": 1, "failed": 0}
    assert not remote.peers


def test_fresh_member_answer_restores_a_left_member(env):
    db, service, member, access, issuer, remote = env
    service.config["access"]["leave_grace_hours"] = 24
    checker = Checker()
    client = client_for(service, checker)
    login(client, access, member)
    device = access.add_device(member, "Phone")
    issuer.issue(member, device, "s1", "browser:return-test")
    checker.state = "left"
    assert client.get(f"{BASE}/devices/{device}/file").status_code == 403
    checker.state = "active"
    assert client.get(f"{BASE}/devices/{device}/file").status_code == 200
    assert state_of(db, member) == "active" and jobs(db)[0][0] == "cancelled"
    assert db.execute("SELECT previous_state,new_state,source FROM membership_events ORDER BY rowid DESC"
                      ).fetchone() == ("left", "active", "chat_member")


def test_cached_or_missing_telegram_answer_does_not_restore(env):
    db, service, member, access, issuer, remote = env
    answers = [{"ok": True, "result": {"status": "member"}}]

    def opener(request, timeout):
        if not answers:
            raise OSError("telegram unavailable")
        return io.BytesIO(json.dumps(answers.pop()).encode())
    telegram = TelegramMembership("token", -1, opener=opener)
    assert telegram.role_for(1) == "member"  # now cached for the Mini App
    service.store.record_membership(Identity(1, "member"), "left", source="chat_member")
    assert telegram.current_state(1) is None
    client = client_for(service, telegram)
    _, token = access.invitation(member)
    assert client.post(BASE + "/session", json={"token": token}).status_code == 403
    assert state_of(db, member) == "left"


def test_stale_mini_app_login_keeps_an_explicit_leave_and_its_revocation(env):
    db, service, member, access, issuer, remote = env
    service.config["access"]["leave_grace_hours"] = 24
    service.store.record_membership(Identity(1, "member"), "left", source="chat_member")
    service.store.create_session(Identity(1, "member"))
    service.store.record_membership(Identity(1, "member"), "active", source="session")
    assert state_of(db, member) == "left" and jobs(db)[0][0] == "pending"
    client = client_for(service, Checker(None))
    _, token = access.invitation(member)
    assert client.post(BASE + "/session", json={"token": token}).status_code == 403


def test_site_never_lifts_a_ban(env):
    db, service, member, access, issuer, remote = env
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member")
    client = client_for(service, Checker("active"))
    _, token = access.invitation(member)
    assert client.post(BASE + "/session", json={"token": token}).status_code == 403
    assert state_of(db, member) == "banned"
    service.store.record_membership(Identity(1, "member"), "active", source="admin_import")
    assert client.post(BASE + "/session", json={"token": token}).status_code == 204


def test_owner_import_records_the_return_even_when_already_active(env):
    db, service, member, access, issuer, remote = env
    service.store.record_membership(Identity(1, "member"), "left", source="chat_member")
    # Older data: an earlier Mini App login set the state back to active without an explicit event.
    with db:
        db.execute("UPDATE members SET membership_state='active' WHERE id=?", (member,))
    assert not access.eligible(member)
    before = db.execute("SELECT count(*) FROM membership_events").fetchone()[0]
    service.store.record_membership(Identity(1, "member"), "active", source="admin_import")
    assert db.execute("SELECT count(*) FROM membership_events").fetchone()[0] == before + 1
    assert access.eligible(member)
    service.store.record_membership(Identity(1, "member"), "active", source="admin_import")
    assert db.execute("SELECT count(*) FROM membership_events").fetchone()[0] == before + 2


def test_a_member_back_in_the_group_is_noticed_on_the_account_page(env):
    db, service, member, access, issuer, remote = env
    service.config["access"]["leave_grace_hours"] = 24
    checker = Checker()
    client = client_for(service, checker)
    login(client, access, member)
    device = access.add_device(member, "Phone")
    issuer.issue(member, device, "s1", "browser:page-return")
    checker.state = "left"
    assert client.get(f"{BASE}/devices/{device}/file").status_code == 403
    assert "devices" not in client.get(BASE + "/strings/ru").json()
    checker.state = "active"
    # The account page loads its texts and the device list; neither is an issue or a download.
    assert "devices" in client.get(BASE + "/strings/ru").json()
    assert client.get(BASE + "/devices").status_code == 200
    assert state_of(db, member) == "active" and jobs(db)[0][0] == "cancelled"
