"""/start in a private chat: a group member gets a one-time account link, nobody else learns the address."""
import io
import json
import urllib.request
from datetime import timedelta

import pytest
import yaml

from test_browser_issuing import BASE, client_for, env  # noqa: F401  (env is a fixture)
from test_cli import example_config, run_cli
from test_profile_service import ROOT
from vpnpulse.auth import Identity
from vpnpulse.bot import TelegramBot
from vpnpulse.bot_invite import DAILY_LINKS, BotInvitations, account_origin
from vpnpulse.storage import apply_migrations, connect

ORIGIN = "https://account.example.invalid"


class Membership:
    def __init__(self, answers, on_ask=None):
        self.answers, self.asked, self.on_ask = answers, [], on_ask

    def current_state(self, user_id):
        self.asked.append(user_id)
        if self.on_ask:
            self.on_ask()
        return self.answers.get(user_id)


def invitations(env, answers, on_ask=None):
    db, service, member, access, issuer, remote = env
    service.config["access"]["auto_grant_members"] = True
    bot = BotInvitations(service.store, Membership(answers, on_ask), "s1", ORIGIN)
    bot.cooldown = timedelta(0)
    return bot


def count(db, table):
    return db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def state(db, member):
    return db.execute("SELECT membership_state FROM members WHERE id=?", (member,)).fetchone()[0]


def test_a_new_channel_member_gets_a_working_one_time_link(env):
    db, service, *_ = env
    before = count(db, "members")
    link = invitations(env, {2: "active"}).link_for(Identity(2, "member", display_name="New"))
    assert link and link.startswith(ORIGIN + "/account/#")
    assert count(db, "members") == before + 1
    client = client_for(service)
    token = link.split("#", 1)[1]
    assert client.post(BASE + "/session", json={"token": token}).status_code == 204
    assert client.post(BASE + "/session", json={"token": token}).status_code in (401, 403)


def test_a_stranger_gets_no_link_and_is_not_stored(env):
    db, *_ = env
    before = (count(db, "members"), count(db, "membership_events"), count(db, "access_lifecycle_jobs"))
    for answer in ("left", "banned", None):
        assert invitations(env, {3: answer}).link_for(Identity(3, "member")) is None
    assert (count(db, "members"), count(db, "membership_events"), count(db, "access_lifecycle_jobs")) == before


def test_a_member_who_left_the_channel_is_recorded_and_gets_no_link(env):
    db, service, member, *_ = env
    assert invitations(env, {1: "left"}).link_for(Identity(1, "member")) is None
    assert state(db, member) == "left"


def test_the_bot_never_lifts_a_ban(env):
    db, service, member, *_ = env
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member")
    assert invitations(env, {1: "active"}).link_for(Identity(1, "member")) is None
    assert state(db, member) == "banned"


def test_a_suspended_grant_gives_no_link(env):
    db, service, member, *_ = env
    grant = db.execute("SELECT id FROM access_grants WHERE member_id=?", (member,)).fetchone()[0]
    service.store.set_grant_state(grant, "suspended")
    assert invitations(env, {1: "active"}).link_for(Identity(1, "member")) is None


def test_a_ban_recorded_while_telegram_answers_wins(env):
    db, service, member, *_ = env
    service.store.record_membership(Identity(1, "member"), "left", source="chat_member")

    def bot_records_a_ban():
        service.store.record_membership(Identity(1, "member"), "banned", source="chat_member", external_event_id="ban")
    assert invitations(env, {1: "active"}, on_ask=bot_records_a_ban).link_for(Identity(1, "member")) is None
    assert state(db, member) == "banned"


def test_a_leave_right_after_start_still_applies(env):
    db, service, member, *_ = env
    service.config["access"]["leave_grace_hours"] = 24
    service.store.record_membership(Identity(1, "member"), "left", source="chat_member")
    clock = [service.store.now().replace(microsecond=500000)]
    service.store.now = lambda: clock[0]
    asked = clock[0]

    def slow_answer():  # Telegram answers two seconds later; the person leaves meanwhile
        clock[0] += timedelta(seconds=2)
    assert invitations(env, {1: "active"}, on_ask=slow_answer).link_for(Identity(1, "member"))
    # The leave reaches the bot with a Telegram date in whole seconds, during the question.
    service.store.record_membership(Identity(1, "member"), "left", source="chat_member",
                                    external_event_id="telegram:leave", now=asked.replace(microsecond=0) + timedelta(seconds=1))
    assert state(db, member) == "left"
    assert db.execute("SELECT count(*) FROM access_lifecycle_jobs WHERE state='pending'").fetchone()[0] == 1


def test_a_new_link_revokes_the_unused_older_one_and_the_day_is_capped(env):
    db, service, member, *_ = env
    bot = invitations(env, {1: "active"})
    first = bot.link_for(Identity(1, "member"))
    second = bot.link_for(Identity(1, "member"))
    assert first != second
    client = client_for(service)
    assert client.post(BASE + "/session", json={"token": first.split("#")[1]}).status_code in (401, 403)
    links = [bot.link_for(Identity(1, "member")) for _ in range(DAILY_LINKS)]
    assert links[-1] is None and sum(1 for link in links if link) == DAILY_LINKS - 2


def test_an_undelivered_link_neither_works_nor_counts(env):
    db, service, member, *_ = env
    bot = invitations(env, {1: "active"})
    for _ in range(DAILY_LINKS + 2):
        bot.undelivered(bot.link_for(Identity(1, "member")))
    assert count(db, "invitations") == 0
    assert bot.link_for(Identity(1, "member"))


def test_one_telegram_question_per_person_in_the_cooldown(env):
    bot = invitations(env, {1: "active"})
    bot.cooldown = timedelta(seconds=30)
    assert bot.link_for(Identity(1, "member"))
    assert bot.link_for(Identity(1, "member")) is None
    assert bot.membership.asked == [1]


def test_origin_must_be_a_bare_https_origin():
    assert account_origin("https://account.example.invalid/") == "https://account.example.invalid"
    for bad in ("http://a.example", "https://a.example/account", "https://a.example/?x", "https://" + "user" + "@a.example", None, 5):
        assert account_origin(bad) is None


class Reply(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def run_bot(start_handler, text="/start", chat_type="private", send_ok=True, undelivered=None):
    sent = []

    def opener(request, timeout=0):
        body = json.loads(request.data)
        method = request.full_url.rsplit("/", 1)[1]
        if method == "getUpdates":
            result = [] if body.get("offset") else [{"update_id": 9, "message": {
                "chat": {"id": 5, "type": chat_type}, "from": {"id": 5, "first_name": "A"}, "text": text}}]
            return Reply(json.dumps({"ok": True, "result": result}).encode())
        sent.append(body)
        return Reply(json.dumps({"ok": send_ok, "result": {}}).encode())
    TelegramBot("t", "", opener=opener, start_handler=start_handler, undelivered_handler=undelivered).poll_once()
    return sent


def test_the_bot_sends_the_link_without_a_preview_and_a_button_without_the_secret():
    sent = run_bot(lambda message: ORIGIN + "/account/#secret")
    assert len(sent) == 1 and "secret" in sent[0]["text"]
    # The button opens the same account inside Telegram, which signs who opened it: no secret in it.
    button = sent[0]["reply_markup"]["inline_keyboard"][0][0]
    assert button["web_app"] == {"url": ORIGIN + "/account/"} and "secret" not in str(sent[0]["reply_markup"])
    assert sent[0]["link_preview_options"] == {"is_disabled": True} and sent[0]["protect_content"] is True


def test_a_non_member_and_a_failure_get_the_same_neutral_text_without_an_address():
    neutral = run_bot(lambda message: None)[0]["text"]

    def broken(message):
        raise RuntimeError("database is locked")
    assert run_bot(broken)[0]["text"] == neutral
    assert "https://" not in neutral and "#" not in neutral


def test_a_failed_send_hands_the_link_back():
    returned = []
    run_bot(lambda message: ORIGIN + "/account/#lost", send_ok=False, undelivered=returned.append)
    assert returned == [ORIGIN + "/account/#lost"]


def test_help_and_group_messages_never_create_a_link():
    calls = []
    run_bot(lambda message: calls.append(1) or ORIGIN, text="/help")
    assert run_bot(lambda message: calls.append(1) or ORIGIN, chat_type="supergroup") == []
    assert calls == []


# ---------- the real `vpn-pulse bot --once` with a faked Telegram ----------

def real_bot(tmp_path, monkeypatch, *, status, origin=True, server=True):
    sent, asked = [], []

    def urlopen(request, timeout=0):
        method = request.full_url.split("?")[0].rsplit("/", 1)[1]
        if method == "getChatMember":
            asked.append(1)
            return Reply(json.dumps({"ok": True, "result": {"status": status}}).encode())
        body = json.loads(request.data)
        if method == "getUpdates":
            result = [] if body.get("offset") else [{"update_id": 9, "message": {
                "chat": {"id": 555, "type": "private"}, "text": "/start",
                "from": {"id": 555, "first_name": "Someone", "username": "someone"}}}]
            return Reply(json.dumps({"ok": True, "result": result}).encode())
        if method == "getChatMemberCount":
            return Reply(json.dumps({"ok": True, "result": 3}).encode())
        sent.append(body)
        return Reply(json.dumps({"ok": True, "result": {}}).encode())
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    database = tmp_path / "bot.sqlite3"
    path = example_config(tmp_path)
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    token = tmp_path / "token"
    token.write_text("123:example-token", encoding="utf-8")
    config["telegram"] = {"bot_token_file": str(token), "group_chat_id": "-1001"}
    config["app"].pop("public_url", None)
    config["storage"] = {"database": str(database)}
    config["access"].update(member_registry_enabled=True, grants_enabled=True, auto_grant_members=True)
    if origin:
        config["access"]["browser_account_origin"] = ORIGIN
    if server:
        config["access"]["browser_server_id"] = (config.get("servers") or [{}])[0].get("id", "primary-vpn")
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "member-identity.key").write_text("identity", encoding="utf-8")
    db = connect(database)
    apply_migrations(db, ROOT / "migrations")
    code, sink = run_cli("bot", "--config", path, "--once", "--quiet")
    assert code == 0, sink.text
    return db, sent, asked, sink.text


@pytest.mark.parametrize("status", ["left", "kicked"])
def test_a_stranger_through_the_real_bot_is_not_stored(tmp_path, monkeypatch, status):
    db, sent, asked, _ = real_bot(tmp_path, monkeypatch, status=status)
    assert asked and len(sent) == 1 and "https://" not in sent[0]["text"]
    for table in ("members", "membership_events", "access_lifecycle_jobs", "member_channels", "invitations"):
        assert count(db, table) == 0, table


def test_a_member_through_the_real_bot_gets_a_link(tmp_path, monkeypatch):
    db, sent, asked, _ = real_bot(tmp_path, monkeypatch, status="member")
    assert ORIGIN + "/account/#" in sent[0]["text"]
    assert count(db, "members") == 1 and count(db, "invitations") == 1


def test_without_an_origin_the_bot_answers_neutrally_and_stores_nobody(tmp_path, monkeypatch):
    db, sent, asked, _ = real_bot(tmp_path, monkeypatch, status="member", origin=False)
    assert asked == [] and "https://" not in sent[0]["text"] and "reply_markup" not in sent[0]
    assert count(db, "members") == 0


def test_an_origin_without_a_server_warns_and_sends_no_links(tmp_path, monkeypatch):
    db, sent, asked, text = real_bot(tmp_path, monkeypatch, status="member", server=False)
    assert asked == [] and "https://" not in sent[0]["text"] and "sends no account links" in text
