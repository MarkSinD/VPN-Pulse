"""Findings of the second review: lost bans, old duplicates and old removals."""
import io
import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from test_browser_issuing import env  # noqa: F401  (env is a fixture)
from test_lifecycle_return import profiles, stuck_removal
from vpnpulse.auth import Identity
from vpnpulse.bot import TelegramBot


def state_of(db, member):
    return db.execute("SELECT membership_state FROM members WHERE id=?", (member,)).fetchone()[0]


def open_jobs(db):
    return db.execute("SELECT id,state,due_at FROM access_lifecycle_jobs WHERE state IN ('pending','running','failed')"
                      ).fetchall()


def test_a_ban_dated_before_the_site_record_still_applies(env):
    db, service, member, access, issuer, remote = env
    store = service.store
    issuer.issue(member, access.add_device(member, "Phone"), "s1", "browser:ban-window")
    t0 = store.now().replace(microsecond=0) - timedelta(minutes=1)
    store.record_membership(Identity(1, "member"), "left", source="chat_member", now=t0 - timedelta(hours=1))
    # The site writes its "member" answer at 12:00:11.2; the bot then delivers a ban dated 12:00:10.
    store.record_membership(Identity(1, "member"), "active", source="chat_member",
                            now=t0 + timedelta(seconds=11, milliseconds=200), expected_state="left")
    store.record_membership(Identity(1, "member"), "banned", source="chat_member",
                            external_event_id="telegram:ban", now=t0 + timedelta(seconds=10))
    assert state_of(db, member) == "banned" and not access.eligible(member)
    service.process_lifecycle_jobs()
    assert not remote.peers


def test_a_later_observation_inside_the_same_second_is_newer(env):
    db, service, member, access, issuer, remote = env
    store = service.store
    t0 = datetime(2026, 11, 29, 12, 0, 5, tzinfo=UTC)
    store.record_membership(Identity(1, "member"), "active", source="chat_member", now=t0 - timedelta(hours=1))
    store.record_membership(Identity(1, "member"), "left", source="chat_member",
                            external_event_id="telegram:leave", now=t0)
    # The site sees the member again at 12:00:05.6: "…05.600000Z" sorts before "…05Z" as text.
    store.record_membership(Identity(1, "member"), "active", source="chat_member",
                            now=t0 + timedelta(milliseconds=600), expected_state="left")
    assert state_of(db, member) == "active" and not open_jobs(db)


def test_the_bot_fetches_a_ban_again_when_the_database_is_busy(env):
    db, service, member, access, issuer, remote = env
    store = service.store
    path = db.execute("PRAGMA database_list").fetchone()[2]
    other = sqlite3.connect(path, timeout=0.1)
    other.execute("BEGIN IMMEDIATE")  # another process holds the write lock
    update = {"update_id": 77, "chat_member": {"chat": {"id": -1001}, "date": 1795953600,
              "new_chat_member": {"status": "kicked", "user": {"id": 1, "first_name": "X"}}}}
    sent = []

    class Reply(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def opener(request, timeout=0):
        offset = json.loads(request.data).get("offset")
        sent.append(offset)
        return Reply(json.dumps({"ok": True, "result": [update] if offset in (None, 77) else []}).encode())

    def handler(item):
        store.record_membership(Identity(1, "member"), "banned", source="chat_member",
                                external_event_id=f"telegram:{item['update_id']}")
    db.execute("PRAGMA busy_timeout = 200")
    bot = TelegramBot("t", "https://example.invalid/app/", opener=opener, membership_handler=handler)
    try:
        with pytest.raises(sqlite3.OperationalError):
            bot.poll_once()
        assert bot.offset == 77
    finally:
        other.rollback()
        other.close()
    bot.poll_once()
    assert sent[:2] == [None, 77] and bot.offset == 78
    assert state_of(db, member) == "banned"


def test_a_malformed_membership_update_is_still_skipped(env):
    def handler(item):
        raise KeyError("new_chat_member")

    class Reply(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def opener(request, timeout=0):
        offset = json.loads(request.data).get("offset")
        result = [{"update_id": 5, "chat_member": {}}] if offset is None else []
        return Reply(json.dumps({"ok": True, "result": result}).encode())
    bot = TelegramBot("t", "https://example.invalid/app/", opener=opener, membership_handler=handler)
    bot.poll_once()
    assert bot.offset == 6


def test_a_failed_duplicate_next_to_a_pending_job_does_not_block_the_page(env):
    db, service, member, access, issuer, remote = env
    store, now = service.store, service.store.now().isoformat()
    others = [store.record_membership(Identity(10 + i, "member"), "active", source="admin_import") for i in range(2)]
    with db:
        for i, other in enumerate(others):
            db.execute("INSERT INTO access_lifecycle_jobs(id,member_id,kind,due_at,state,attempts,created_at,updated_at) "
                       "VALUES (?,?,'revoke_all','2000-01-01T00:00:00Z','failed',5,?,?)", (f"old-{i}", other, now, now))
            db.execute("INSERT INTO access_lifecycle_jobs(id,member_id,kind,due_at,state,created_at,updated_at) "
                       "VALUES (?,?,'revoke_all','2099-01-01T00:00:00Z','pending',?,?)", (f"new-{i}", other, now, now))
    first = store.due_lifecycle_jobs(limit=2)
    second = [job["id"] for job in store.due_lifecycle_jobs(limit=2)]
    assert first == [] and sorted(second) == ["new-0", "new-1"]
    states = dict(db.execute("SELECT id,state FROM access_lifecycle_jobs WHERE id LIKE 'old-%'").fetchall())
    assert states == {"old-0": "cancelled", "old-1": "cancelled"}


def test_an_old_removal_waits_for_the_grace_of_a_new_leave(env):
    db, service, member, access, issuer, remote = env
    service.config["access"]["leave_grace_hours"] = 24
    clock = [service.store.now()]
    service.store.now = lambda: clock[0]
    issuer.issue(member, access.add_device(member, "Phone"), "s1", "browser:regrace")
    service.store.record_membership(Identity(1, "member"), "left", source="chat_member", now=clock[0])
    clock[0] += timedelta(hours=24, minutes=1)
    real_revoke, real_inspect = remote.revoke, remote.inspect

    def down(**kwargs):
        raise TimeoutError()
    remote.revoke = remote.inspect = down  # the VPN server does not answer the first removal
    service.process_lifecycle_jobs()
    clock[0] += timedelta(minutes=5)
    service.store.record_membership(Identity(1, "member"), "active", source="chat_member", now=clock[0])
    clock[0] += timedelta(minutes=5)
    service.store.record_membership(Identity(1, "member"), "left", source="chat_member", now=clock[0])
    remote.revoke, remote.inspect = real_revoke, real_inspect
    clock[0] += timedelta(minutes=1)
    issuer.recover()
    assert len(remote.peers) == 1 and profiles(service, member) == ["applied"]
    clock[0] += timedelta(hours=24)
    service.process_lifecycle_jobs()
    assert not remote.peers and profiles(service, member) == ["revoked"]


def test_a_retried_old_removal_does_not_reopen_a_revoked_profile(env):
    db, service, member, access, issuer, remote = env
    stuck_removal(env)  # an old lifecycle removal is unconfirmed; the member is back
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member")
    service.process_lifecycle_jobs()
    assert profiles(service, member) == ["revoked"]
    remote.revoke = lambda **kwargs: (_ for _ in ()).throw(TimeoutError())  # the server is down again
    issuer.recover()
    assert profiles(service, member) == ["revoked"]
    assert service.store.live_awg_profile_count(member) == 0
