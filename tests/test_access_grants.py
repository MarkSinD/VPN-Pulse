from datetime import UTC, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from vpnpulse.auth import Identity
from vpnpulse.storage import SqliteStore, apply_migrations, connect

ROOT = Path(__file__).parents[1]
NOW = datetime(2026, 10, 22, tzinfo=UTC)


def setup(tmp_path):
    db = connect(tmp_path / "grants.sqlite3")
    apply_migrations(db, ROOT / "migrations")
    db.execute("INSERT INTO servers VALUES ('s1','s1','awg-host',1,1,?,?)", (NOW.isoformat(), NOW.isoformat()))
    repo = SqliteStore(db, analytics_schema=ROOT / "contracts" / "analytics-events.schema.json",
                       config={"access": {"member_registry_enabled": True}}, pepper="pepper",
                       identity_key="identity-key", now=lambda: NOW)
    member_id = repo.record_membership(Identity(42, "member"), "active", source="admin_import", now=NOW)
    return db, repo, member_id


def test_access_request_and_grant_are_idempotent(tmp_path):
    db, repo, member_id = setup(tmp_path)
    assert repo.request_access(member_id) == repo.request_access(member_id)
    first = repo.grant_access(member_id, "s1", actor="owner", reason="recommended")
    assert repo.grant_access(member_id, "s1", actor="owner", reason="again")["id"] == first["id"]
    assert db.execute("SELECT state FROM access_requests").fetchone()[0] == "approved"


def test_parallel_grants_return_the_same_live_grant(tmp_path):
    _, _, member_id = setup(tmp_path)

    def grant(_):
        db = connect(tmp_path / "grants.sqlite3")
        repo = SqliteStore(db, analytics_schema=ROOT / "contracts" / "analytics-events.schema.json",
                           pepper="pepper")
        try:
            return repo.grant_access(member_id, "s1", actor="membership", reason="automatic", now=NOW)
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        grants = list(pool.map(grant, range(8)))
    assert len({grant["id"] for grant in grants}) == 1


def test_group_membership_auto_grants_enabled_servers_and_closes_request(tmp_path):
    config = {"access": {"member_registry_enabled": True, "grants_enabled": True, "auto_grant_members": True},
              "servers": [
                  {"id": "s1", "access": {"issuance_enabled": True}},
                  {"id": "s2", "access": {"issuance_enabled": True, "maintenance": True}},
                  {"id": "s3", "enabled": False, "access": {"issuance_enabled": True}},
              ]}
    db = connect(tmp_path / "auto.sqlite3"); apply_migrations(db, ROOT / "migrations")
    for server_id in ("s1", "s2", "s3"):
        db.execute("INSERT INTO servers VALUES (?,?, 'awg-host',1,1,?,?)", (server_id, server_id, NOW.isoformat(), NOW.isoformat()))
    repo = SqliteStore(db, analytics_schema=ROOT / "contracts" / "analytics-events.schema.json", config=config, pepper="pepper",
                       identity_key="identity-key", now=lambda: NOW)
    member_id = repo.record_membership(Identity(42, "member"), "active", source="admin_import", now=NOW)
    repo.request_access(member_id, NOW)
    grants = repo.grant_membership_access(member_id, now=NOW)
    assert [(g["state"]) for g in grants] == ["active"]
    assert [g["server_id"] for g in repo.member_access(member_id, NOW)] == ["s1"]
    assert repo.pending_access_request(member_id) is None
    # A request created after an already-active grant is also resolved on the next membership sync.
    repo.request_access(member_id, NOW)
    assert repo.grant_membership_access(member_id, now=NOW)[0]["id"] == grants[0]["id"]
    assert repo.pending_access_request(member_id) is None


def test_grant_suspend_resume_revoke_and_expiry(tmp_path):
    _, repo, member_id = setup(tmp_path)
    grant = repo.grant_access(member_id, "s1", actor="owner", reason="temporary", valid_until=NOW + timedelta(hours=1))
    assert repo.set_grant_state(grant["id"], "suspended")
    assert repo.set_grant_state(grant["id"], "active")
    assert repo.member_access(member_id, NOW + timedelta(hours=2))[0]["state"] == "expired"
    with pytest.raises(ValueError):
        repo.grant_access(member_id, "s1", actor="owner", reason="old", valid_until=NOW)


def test_coverage_contains_no_personal_data(tmp_path):
    _, repo, member_id = setup(tmp_path)
    coverage = repo.member_coverage()
    assert member_id and coverage["known_total"] == 1 and coverage["known_active"] == 1
    assert coverage["known_stale"] == 0 and coverage["group_member_count_estimate"] is None
