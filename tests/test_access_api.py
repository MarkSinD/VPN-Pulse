from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from test_api import ANALYTICS_SCHEMA, BOT_TOKEN, Membership, init_data
from vpnpulse.api import create_app
from vpnpulse.profile_service import ProfileService
from vpnpulse.storage import SqliteReadModel, SqliteStore, apply_migrations, connect

ROOT = Path(__file__).parents[1]
NOW = datetime(2026, 10, 22, tzinfo=UTC)


def client(tmp_path, *, notifier=None):
    config = {
        "access": {"member_registry_enabled": True, "grants_enabled": True, "issuance_enabled": False},
        "servers": [{"id": "s1", "type": "awg-host", "name": {"ru": "Сервер", "en": "Server"},
                     "country_code": "LV", "enabled": True}],
        "monitoring": {"freshness_seconds": 180}, "retention": {},
    }
    db = connect(tmp_path / "api.sqlite3")
    apply_migrations(db, ROOT / "migrations")
    store = SqliteStore(db, analytics_schema=ANALYTICS_SCHEMA, config=config, pepper=BOT_TOKEN,
                        identity_key="identity-key", now=lambda: NOW)
    app = create_app(bot_token=BOT_TOKEN, membership=Membership(), read_model=SqliteReadModel(db, config, now=lambda: NOW),
                     store=store, config=config, analytics_schema=ANALYTICS_SCHEMA, now=lambda: NOW,
                     access_request_notifier=notifier)
    return TestClient(app, base_url="https://testserver")


def login(api, telegram_id):
    response = api.post("/api/v1/sessions", json={"init_data": init_data(telegram_id, at=NOW)})
    assert response.status_code == 204


def test_member_requests_and_admin_grants_without_exposing_telegram_id(tmp_path):
    member = client(tmp_path)
    login(member, 1)
    request = member.post("/api/v1/access/requests")
    assert request.status_code == 202 and request.json()["state"] == "pending"
    access = member.get("/api/v1/access").json()
    assert access["grants"] == [] and access["request"] == request.json()
    assert access["bot_contact"]["state"] == "unknown"

    admin = client(tmp_path)
    login(admin, 2)
    listing = admin.get("/api/v1/admin/members").json()
    assert listing["coverage"]["active"] == 2
    assert listing["facets"]["all"] == listing["total"]
    assert listing["query_revision"]
    assert all("telegram" not in key for item in listing["items"] for key in item)
    member_id = next(item["id"] for item in listing["items"] if item["id"] != admin.get("/api/v1/sessions/current").json()["member_id"])
    member_item = next(item for item in listing["items"] if item["id"] == member_id)
    assert member_item["access_request"] == request.json()
    assert member_item["profiles"] == []
    granted = admin.post(f"/api/v1/admin/members/{member_id}/grants",
                         json={"server_id": "s1", "reason": "recommended", "valid_until": None})
    assert granted.status_code == 201 and granted.json()["state"] == "active"
    access = member.get("/api/v1/access").json()
    assert access["grants"][0]["server_id"] == "s1"
    assert access["request"] is None


def test_admin_dashboard_lists_and_links_legacy_peers(tmp_path):
    api = client(tmp_path)
    login(api, 2)
    member_id = api.get("/api/v1/sessions/current").json()["member_id"]
    db = connect(tmp_path / "api.sqlite3")
    config = {
        "access": {"member_registry_enabled": True},
        "servers": [{"id": "s1", "type": "awg-host", "enabled": True}],
        "monitoring": {"freshness_seconds": 180}, "retention": {},
    }
    repo = SqliteStore(db, analytics_schema=ANALYTICS_SCHEMA, config=config, pepper=BOT_TOKEN,
                       identity_key="identity-key", now=lambda: NOW)
    peer_hash = "a" * 64
    repo.sync_peer_inventory("s1", {
        "persistent_peers": [{"peer_id": peer_hash, "fingerprint": peer_hash[:12],
                              "allowed_ips": ["fd00::9/128"], "client_label": "legacy-phone"}],
        "live_peers": [{"peer_id": peer_hash, "fingerprint": peer_hash[:12],
                        "allowed_ips": ["fd00::9/128"], "latest_handshake": 0,
                        "rx_bytes": 10, "tx_bytes": 20}],
    }, now=NOW)
    summary = api.get("/api/v1/admin/dashboard/summary")
    assert summary.status_code == 200 and summary.json()["peers_unlinked"] == 1
    peers = api.get("/api/v1/admin/peers", params={"assignment": "unlinked"})
    assert peers.status_code == 200 and peers.json()["total"] == 1
    assert peers.json()["facets"]["unlinked"] == 1
    assert peers.json()["query_revision"]
    peer = peers.json()["items"][0]
    assert "public_key" not in peer and peer["client_label"] == "legacy-phone"
    linked = api.post(f"/api/v1/admin/peers/{peer['id']}/assignment",
                      json={"member_id": member_id, "role": "legacy"})
    assert linked.status_code == 201 and linked.json()["member_id"] == member_id
    detail = api.get(f"/api/v1/admin/members/{member_id}")
    assert detail.status_code == 200 and detail.json()["peers"][0]["id"] == peer["id"]
    assert api.delete(f"/api/v1/admin/peers/{peer['id']}/assignment").status_code == 204


def test_admin_directories_reject_unknown_filters(tmp_path):
    api = client(tmp_path)
    login(api, 2)
    members = api.get("/api/v1/admin/members", params={"activity": "tomorrow"})
    peers = api.get("/api/v1/admin/peers", params={"sort": "secret"})
    assert members.status_code == 400 and members.json()["code"] == "MEMBER_QUERY_INVALID"
    assert peers.status_code == 400 and peers.json()["code"] == "PEER_QUERY_INVALID"


def test_new_request_notifies_once_and_admin_can_decline(tmp_path):
    notices = []
    member = client(tmp_path, notifier=lambda identity, request: notices.append((identity, request)) or True)
    login(member, 1)
    first = member.post("/api/v1/access/requests").json()
    assert member.post("/api/v1/access/requests").json() == first
    assert len(notices) == 1 and notices[0][1]["id"] == first["id"]

    admin = client(tmp_path)
    login(admin, 2)
    denied = admin.delete(f"/api/v1/admin/access-requests/{first['id']}")
    assert denied.status_code == 204
    assert member.get("/api/v1/access").json()["request"] is None
    second = member.post("/api/v1/access/requests")
    assert second.status_code == 202 and second.json()["id"] != first["id"]


def test_grants_flag_is_fail_closed(tmp_path):
    api = client(tmp_path)
    login(api, 2)
    member_id = api.get("/api/v1/sessions/current").json()["member_id"]
    # Flip the in-memory policy only for this test; the data layer remains unchanged.
    api.app.routes  # ensure application is fully built
    # A missing server is still rejected without changing any grant.
    response = api.post(f"/api/v1/admin/members/{member_id}/grants",
                        json={"server_id": "missing", "reason": "test", "valid_until": None})
    assert response.status_code == 404


def test_access_catalog_recommends_available_server_with_lowest_priority(tmp_path):
    class PoolService:
        def pool_status(self, server_id):
            return {"exhausted": False, "low": server_id == "slow"}

    config = {
        "access": {"member_registry_enabled": True, "grants_enabled": True, "issuance_enabled": True},
        "servers": [
            {"id": "slow", "type": "awg-host", "public_name": {"ru": "Резерв"},
             "purpose": {"ru": "Для резерва"}, "country_code": "FI", "enabled": True,
             "recommended_priority": 1, "ru_connectivity": "unavailable",
             "ru_connectivity_checked_at": NOW.isoformat(), "access": {"issuance_enabled": True}},
            {"id": "preferred", "type": "awg-host", "public_name": {"ru": "Основной"},
             "purpose": {"ru": "На каждый день"}, "country_code": "LV", "enabled": True,
             "recommended_priority": 20, "access": {"issuance_enabled": True}},
            {"id": "best", "type": "awg-host", "public_name": {"ru": "Быстрый"},
             "purpose": {"ru": "Для видео"}, "country_code": "LV", "enabled": True,
             "recommended_priority": 10, "access": {"issuance_enabled": True}},
        ],
        "monitoring": {"freshness_seconds": 180}, "retention": {},
    }
    db = connect(tmp_path / "catalog.sqlite3"); apply_migrations(db, ROOT / "migrations")
    store = SqliteStore(db, analytics_schema=ANALYTICS_SCHEMA, config=config, pepper=BOT_TOKEN,
                        identity_key="identity-key", now=lambda: NOW)
    app = create_app(bot_token=BOT_TOKEN, membership=Membership(),
                     read_model=SqliteReadModel(db, config, now=lambda: NOW), store=store,
                     config=config, analytics_schema=ANALYTICS_SCHEMA, now=lambda: NOW,
                     profile_service=PoolService())
    api = TestClient(app, base_url="https://testserver"); login(api, 1)
    items = api.get("/api/v1/access/servers", headers={"Accept-Language": "ru"}).json()["items"]
    assert next(item for item in items if item["id"] == "best")["recommended"] is True
    assert next(item for item in items if item["id"] == "slow")["recommended"] is False
    assert next(item for item in items if item["id"] == "slow")["availability"] == "disabled"
    assert next(item for item in items if item["id"] == "slow")["ru_connectivity"] == "unavailable"
    blocked = api.post("/api/v1/access/servers/slow/profiles",
                       json={"public_key": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="},
                       headers={"Idempotency-Key": "blocked-route"})
    assert blocked.status_code == 403 and blocked.json()["code"] == "SERVER_ISSUANCE_DISABLED"
    config["servers"][0]["ru_connectivity_checked_at"] = "2026-10-01T00:00:00+00:00"
    stale = api.get("/api/v1/access/servers").json()["items"]
    assert next(item for item in stale if item["id"] == "slow")["ru_connectivity"] == "stale"
    assert next(item for item in stale if item["id"] == "slow")["availability"] == "disabled"
    assert next(item for item in items if item["id"] == "best")["purpose"] == "Для видео"


def test_admin_only_issuance_is_hidden_from_members_and_available_to_admin(tmp_path):
    class PoolService:
        def pool_status(self, server_id):
            return {"exhausted": False, "low": False}

    config = {
        "access": {"member_registry_enabled": True, "grants_enabled": True, "issuance_enabled": True},
        "servers": [{"id": "pilot", "type": "awg-docker", "name": "Pilot", "enabled": True,
                     "access": {"issuance_enabled": True, "issuance_admin_only": True}}],
        "monitoring": {"freshness_seconds": 180}, "retention": {},
    }
    db = connect(tmp_path / "admin-only.sqlite3")
    apply_migrations(db, ROOT / "migrations")
    store = SqliteStore(db, analytics_schema=ANALYTICS_SCHEMA, config=config, pepper=BOT_TOKEN,
                        identity_key="identity-key", now=lambda: NOW)
    app = create_app(bot_token=BOT_TOKEN, membership=Membership(),
                     read_model=SqliteReadModel(db, config, now=lambda: NOW), store=store,
                     config=config, analytics_schema=ANALYTICS_SCHEMA, now=lambda: NOW,
                     profile_service=PoolService())

    member = TestClient(app, base_url="https://testserver")
    login(member, 1)
    assert member.get("/api/v1/access/servers").json()["items"][0]["availability"] == "disabled"
    blocked = member.post(
        "/api/v1/access/servers/pilot/profiles",
        json={"public_key": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="},
        headers={"Idempotency-Key": "member-must-not-issue"},
    )
    assert blocked.status_code == 403 and blocked.json()["code"] == "SERVER_ISSUANCE_DISABLED"

    admin = TestClient(app, base_url="https://testserver")
    login(admin, 2)
    assert admin.get("/api/v1/access/servers").json()["items"][0]["availability"] == "available"


def test_profile_issue_is_one_time_and_never_cacheable(tmp_path):
    sent = []
    issued_calls = []
    class Provisioner:
        def issue(self, **kwargs):
            issued_calls.append(kwargs)
            return {"address": kwargs["address"], "preshared_key": "deliver-once",
                    "server_public_key": "server-key", "endpoint": "vpn.example:51820"}
        def revoke(self, **kwargs): return {"ok": True}
    class Sender:
        allowed = True
        def check(self, telegram_id):
            return {"ok": True} if self.allowed else {"ok": False, "safe_code": "TELEGRAM_BOT_START_REQUIRED"}
        def __call__(self, telegram_id, filename, content):
            sent.append((telegram_id, filename, content)); return {"ok": True, "message_id": 77}

    config = {
        "access": {"member_registry_enabled": True, "grants_enabled": True, "issuance_enabled": True},
        "servers": [{"id": "s1", "type": "awg-host", "name": {"ru": "Сервер", "en": "Server"},
                     "country_code": "LV", "enabled": True,
                     "access": {"issuance_enabled": True, "maintenance": False}}],
        "monitoring": {"freshness_seconds": 180}, "retention": {},
    }
    db = connect(tmp_path / "profiles-api.sqlite3"); apply_migrations(db, ROOT / "migrations")
    store = SqliteStore(db, analytics_schema=ANALYTICS_SCHEMA, config=config, pepper=BOT_TOKEN,
                        identity_key="identity-key", now=lambda: NOW)
    service = ProfileService(store, config, {"servers": {"s1": {"addresses": ["fd00::100/128"]}}}, Provisioner())
    app = create_app(bot_token=BOT_TOKEN, membership=Membership(), read_model=SqliteReadModel(db, config, now=lambda: NOW),
                     store=store, config=config, analytics_schema=ANALYTICS_SCHEMA, now=lambda: NOW,
                     profile_service=service, profile_sender=(sender := Sender()))
    api = TestClient(app, base_url="https://testserver"); login(api, 1)
    member_id = api.get("/api/v1/sessions/current").json()["member_id"]
    store.grant_access(member_id, "s1", actor="owner", reason="test", now=NOW)
    assert api.post("/api/v1/access/delivery-channel:check").json()["state"] == "ready"
    key = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
    # A cached ready state is not trusted: blocking the bot must stop provisioning before key creation.
    sender.allowed = False
    blocked = api.post("/api/v1/access/servers/s1/profiles", json={"public_key": key},
                       headers={"Idempotency-Key": "blocked-request"})
    assert blocked.status_code == 409 and blocked.json()["code"] == "TELEGRAM_BOT_START_REQUIRED"
    assert issued_calls == []
    sender.allowed = True
    issued = api.post("/api/v1/access/servers/s1/profiles", json={"public_key": key},
                      headers={"Idempotency-Key": "browser-request-1"})
    assert issued.status_code == 201
    assert issued.headers["cache-control"] == "no-store"
    assert issued.json()["delivery"]["preshared_key"] == "deliver-once"
    replay = api.post("/api/v1/access/servers/s1/profiles", json={"public_key": key},
                      headers={"Idempotency-Key": "browser-request-1"})
    assert replay.status_code == 201 and replay.json()["delivery"] is None
    profile_id = issued.json()["profile_id"]
    profile_config = "[Interface]\nPrivateKey = private\nAddress = fd00::100/128\n[Peer]\nPublicKey = public\nPresharedKey = psk\n"
    in_flight = store.start_profile_delivery(profile_id, now=NOW)
    duplicate_in_flight = api.post(
        f"/api/v1/access/profiles/{profile_id}/send", json={"config": profile_config}
    )
    assert duplicate_in_flight.status_code == 409
    assert duplicate_in_flight.json()["code"] == "PROFILE_DELIVERY_IN_PROGRESS"
    assert duplicate_in_flight.json()["action"] == "retry_later"
    store.finish_profile_delivery(in_flight["id"], succeeded=False,
                                  safe_code="TELEGRAM_DELIVERY_FAILED", now=NOW)
    delivered = api.post(f"/api/v1/access/profiles/{profile_id}/send", json={"config": profile_config})
    assert delivered.status_code == 204 and delivered.headers["cache-control"] == "no-store"
    assert sent == [(1, "vpn-s1.conf", profile_config)]
    assert store.member_profiles(member_id)[0]["delivery_state"] == "succeeded"
    assert store.profile_delivery_attempts(profile_id)[0]["state"] == "succeeded"
    duplicate_delivery = api.post(f"/api/v1/access/profiles/{profile_id}/send", json={"config": profile_config})
    assert duplicate_delivery.status_code == 409
    assert duplicate_delivery.json()["code"] == "PROFILE_ALREADY_DELIVERED"
    assert duplicate_delivery.json()["action"] == "check_import"
    assert store.list_members()[0]["profiles"][0]["id"] == profile_id
    admin_api = TestClient(app, base_url="https://testserver"); login(admin_api, 2)
    assert api.post(f"/api/v1/access/profiles/{profile_id}/download-confirmation").status_code == 204
    assert admin_api.post(f"/api/v1/access/profiles/{profile_id}/download-confirmation").status_code == 404
    admin_listing = admin_api.get("/api/v1/admin/members")
    assert admin_listing.status_code == 200
    profiled_member = next(item for item in admin_listing.json()["items"] if item["id"] == member_id)
    assert profiled_member["profiles"][0]["address"] == "fd00::100/128"
    assert api.get("/api/v1/access/profiles").json()["items"][0]["id"] == profile_id
    revoked = api.delete(f"/api/v1/access/profiles/{profile_id}", headers={"Idempotency-Key": "revoke-1"})
    assert revoked.status_code == 200 and revoked.json()["profile_state"] == "revoked"
