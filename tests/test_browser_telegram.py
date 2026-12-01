"""The account opened as a Telegram Mini App: signed launch data instead of a one-time link."""
import hashlib
import hmac
import json
import time
from datetime import timedelta
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from test_browser_issuing import BASE, ORIGIN, env  # noqa: F401  (env is a fixture)
from test_profile_service import ROOT
from vpnpulse.api import create_app
from vpnpulse.auth import Identity
from vpnpulse.telegram import NoMembership

TOKEN = "123456:test-bot-token"


CLOCK = [time.time()]


def signed(user_id, *, token=TOKEN, age=0):
    values = {"auth_date": str(int(CLOCK[0]) - age), "user": json.dumps({"id": user_id, "first_name": "T"})}
    check = "\n".join(f"{k}={values[k]}" for k in sorted(values))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    values["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(values)


def app_client(service, limits=False):
    CLOCK[0] = service.store.now().timestamp()  # sign with the store's clock, as Telegram uses real time
    app = create_app(store=service.store, config=service.config, bot_token=TOKEN, membership=NoMembership(),
                     analytics_schema=ROOT / "contracts/analytics-events.schema.json", status_provider=lambda _: {},
                     profile_service=service, limits=limits)
    return TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN})


def test_a_member_signs_in_with_telegram_launch_data(env):
    db, service, member, access, issuer, remote = env
    client = app_client(service)
    answer = client.post(BASE + "/telegram", json={"init_data": signed(1)})
    assert answer.status_code == 204 and "Max-Age=2592000" in answer.headers["set-cookie"]
    assert client.get(BASE + "/devices").status_code == 200
    # An account session, never one of the main app ('telegram'): the channels do not share cookies.
    assert db.execute("SELECT auth_method FROM web_sessions WHERE revoked_at IS NULL").fetchone()[0] == "invitation"
    cookie = client.cookies.get("account_session")
    assert service.store.get_session(cookie) is None
    # Opening the app again with a live cookie adds no session; a copy of used launch data opens none.
    again = signed(1)
    assert client.post(BASE + "/telegram", json={"init_data": again}).status_code == 204
    assert db.execute("SELECT count(*) FROM web_sessions").fetchone()[0] == 1
    other_browser = TestClient(client.app, base_url=ORIGIN, headers={"Origin": ORIGIN})
    assert other_browser.post(BASE + "/telegram", json={"init_data": again}).status_code == 403


def test_strangers_forgeries_old_data_and_banned_members_get_nothing(env):
    db, service, member, access, issuer, remote = env
    client = app_client(service)
    for init_data in (signed(999), signed(1, token="999:other"), signed(1, age=2 * 3600), "hash=x", "a" * 9000):
        assert client.post(BASE + "/telegram", json={"init_data": init_data}).status_code == 403
    assert db.execute("SELECT count(*) FROM members").fetchone()[0] == 1  # the stranger is not stored
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member",
                                    external_event_id="telegram:ban-tg", now=service.store.now())
    assert client.post(BASE + "/telegram", json={"init_data": signed(1)}).status_code == 403
    assert db.execute("SELECT count(*) FROM web_sessions").fetchone()[0] == 0


def test_handoff_gives_a_one_time_browser_link_within_a_daily_limit(env):
    db, service, member, access, issuer, remote = env
    service.config["access"]["browser_account_origin"] = "https://account.example.invalid"
    client = app_client(service)
    client.post(BASE + "/telegram", json={"init_data": signed(1)})
    urls = [client.post(BASE + "/handoff") for _ in range(6)]
    assert [r.status_code for r in urls] == [200] * 5 + [429]
    url = urls[4].json()["url"]  # only the newest handoff link works
    assert url.startswith("https://account.example.invalid/account/#")
    browser = TestClient(client.app, base_url=ORIGIN, headers={"Origin": ORIGIN})
    assert browser.post(BASE + "/session", json={"token": url.split("#", 1)[1]}).status_code == 204


def test_status_is_one_word_for_members_only(env):
    db, service, member, access, issuer, remote = env
    client = app_client(service)
    assert client.get(BASE + "/status").status_code == 401
    client.post(BASE + "/telegram", json={"init_data": signed(1)})
    assert client.get(BASE + "/status").json() == {"state": "unknown", "checked_at": None}


def test_handoff_and_bot_links_have_separate_limits(env):
    db, service, member, access, issuer, remote = env
    service.config["access"]["browser_account_origin"] = "https://account.example.invalid"
    client = app_client(service)
    client.post(BASE + "/telegram", json={"init_data": signed(1)})
    for _ in range(5):
        client.post(BASE + "/handoff")
    _, token = access.invitation(member)  # the bot's / owner's link is still possible
    assert access.invited(token) == member
    # Only the newest handoff link works.
    live = db.execute("SELECT count(*) FROM invitations WHERE source='handoff' AND revoked_at IS NULL").fetchone()[0]
    assert live == 1


def test_stale_status_reads_as_unknown(env):
    db, service, member, access, issuer, remote = env
    client = app_client(service)
    client.post(BASE + "/telegram", json={"init_data": signed(1)})
    now = service.store.now()
    db.execute("INSERT INTO servers(id) VALUES ('s1')") if not db.execute("SELECT 1 FROM servers WHERE id='s1'").fetchone() else None
    db.execute("INSERT OR REPLACE INTO state_snapshots(scope_key,server_id,protocol_id,network_scope,state,reason_code,"
               "confidence,observed_at,evaluated_at,fresh_until,evidence_json,version) VALUES "
               "('server:s1','s1',NULL,'all','operational','X','sufficient',?,?,?,'{}',1)",
               ((now - timedelta(hours=2)).isoformat(), (now - timedelta(hours=2)).isoformat(),
                (now - timedelta(hours=1)).isoformat()))
    db.commit()
    assert client.get(BASE + "/status").json()["state"] == "unknown"
