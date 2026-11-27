"""The API and the bot write membership at the same time; the newer record must win."""
from datetime import timedelta

from test_browser_issuing import BASE, client_for, env, login  # noqa: F401  (env is a fixture)
from vpnpulse.auth import Identity


def state_of(db, member):
    return db.execute("SELECT membership_state FROM members WHERE id=?", (member,)).fetchone()[0]


def open_jobs(db):
    return db.execute("SELECT count(*) FROM access_lifecycle_jobs WHERE state IN ('pending','running','failed')").fetchone()[0]


def test_a_ban_written_while_the_site_asks_telegram_wins(env):
    db, service, member, access, issuer, remote = env
    service.config["access"]["leave_grace_hours"] = 24
    store = service.store

    class BotBansMeanwhile:
        armed = False

        def current_state(self, user_id):
            if self.armed:  # the bot records a ban while the site waits for Telegram
                store.record_membership(Identity(1, "member"), "banned", source="chat_member",
                                        external_event_id="bot-ban")
            return "active"
    checker = BotBansMeanwhile()
    client = client_for(service, checker)
    login(client, access, member)
    issuer.issue(member, access.add_device(member, "Phone"), "s1", "browser:race-ban")
    store.record_membership(Identity(1, "member"), "left", source="chat_member")
    checker.armed = True
    assert client.get(BASE + "/devices").status_code in (401, 403)
    assert state_of(db, member) == "banned" and open_jobs(db) == 1
    assert service.process_lifecycle_jobs() == {"processed": 1, "failed": 0}
    assert not remote.peers


def test_a_delayed_join_from_the_bot_does_not_undo_a_newer_ban(env):
    db, service, member, access, issuer, remote = env
    store = service.store
    issuer.issue(member, access.add_device(member, "Phone"), "s1", "browser:race-join")
    now = store.now()
    store.record_membership(Identity(1, "member"), "banned", source="chat_member", now=now)
    store.record_membership(Identity(1, "member"), "active", source="chat_member",
                            external_event_id="telegram:late-join", now=now - timedelta(minutes=5))
    assert state_of(db, member) == "banned" and open_jobs(db) == 1
    assert db.execute("SELECT count(*) FROM membership_events WHERE external_event_id='telegram:late-join'"
                      ).fetchone()[0] == 1
    assert not access.eligible(member)
    service.process_lifecycle_jobs()
    assert not remote.peers


def test_a_newer_join_still_restores_after_a_ban(env):
    db, service, member, access, issuer, remote = env
    store = service.store
    now = store.now()
    store.record_membership(Identity(1, "member"), "banned", source="chat_member", now=now)
    store.record_membership(Identity(1, "member"), "active", source="chat_member",
                            external_event_id="telegram:unban", now=now + timedelta(minutes=5))
    assert state_of(db, member) == "active" and open_jobs(db) == 0
