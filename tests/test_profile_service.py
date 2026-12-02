from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from vpnpulse.auth import Identity
from vpnpulse.profile_service import ProfileService, ProfileServiceError
from vpnpulse.storage import SqliteStore, apply_migrations, connect

ROOT = Path(__file__).parents[1]
NOW = datetime(2026, 10, 22, tzinfo=UTC)
KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


class FakeProvisioner:
    def __init__(self, failure=None): self.calls, self.failure = 0, failure
    def issue(self, **kwargs):
        self.calls += 1
        if self.failure: raise self.failure
        return {"address": kwargs["address"], "preshared_key": "one-time-value", "server_public_key": "public"}
    def revoke(self, **kwargs):
        self.calls += 1
        if self.failure: raise self.failure
        return {"ok": True}
    def inspect(self, **kwargs): return {"ok": True, "live_checked": True, "fingerprints": [], "live_fingerprints": [], "live_peers": []}


def setup(tmp_path, provisioner):
    db = connect(tmp_path / "service.sqlite3"); apply_migrations(db, ROOT / "migrations")
    db.execute("INSERT INTO servers VALUES ('s1','s1','awg-host',1,1,?,?)", (NOW.isoformat(), NOW.isoformat()))
    config = {"access": {"member_registry_enabled": True, "grants_enabled": True, "issuance_enabled": True},
              "servers": [{"id": "s1", "access": {"issuance_enabled": True, "maintenance": False}}]}
    repo = SqliteStore(db, analytics_schema=ROOT / "contracts" / "analytics-events.schema.json",
                       config=config, pepper="pepper", identity_key="identity", now=lambda: NOW)
    member = repo.record_membership(Identity(1, "member"), "active", source="admin_import", now=NOW)
    repo.grant_access(member, "s1", actor="owner", reason="test", now=NOW)
    return db, ProfileService(repo, config, {"servers": {"s1": {"addresses": ["fd00::100/128"]}}}, provisioner), member


def test_delivery_secret_is_returned_once_and_never_persisted(tmp_path):
    db, service, member = setup(tmp_path, FakeProvisioner())
    result = service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="one")
    assert result["delivery"]["preshared_key"] == "one-time-value"
    replay = service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="one")
    assert replay["delivery"] is None
    dump = " ".join(str(row) for table in ("vpn_profiles", "profile_operations") for row in db.execute(f"SELECT * FROM {table}").fetchall())
    assert "one-time-value" not in dump


def test_unknown_provisioner_result_blocks_retry_for_review(tmp_path):
    db, service, member = setup(tmp_path, FakeProvisioner(TimeoutError()))
    with pytest.raises(ProfileServiceError, match="provisioner_result_unknown"):
        service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="timeout")
    assert db.execute("SELECT state FROM vpn_profiles").fetchone()[0] == "needs_review"


def test_definite_issue_failure_quarantines_address(tmp_path):
    db, service, member = setup(tmp_path, FakeProvisioner(RuntimeError("rejected")))
    with pytest.raises(ProfileServiceError, match="provisioner_failed"):
        service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="failed")
    assert db.execute("SELECT state FROM vpn_profiles").fetchone()[0] == "failed"
    assert db.execute("SELECT state FROM address_leases").fetchone()[0] == "quarantine"


def test_revoke_is_idempotent_and_quarantines_address(tmp_path):
    provisioner = FakeProvisioner()
    db, service, member = setup(tmp_path, provisioner)
    issued = service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="issue")
    revoked = service.revoke(member_id=member, profile_id=issued["profile_id"], idempotency_key="revoke")
    assert revoked["profile_state"] == "revoked"
    replay = service.revoke(member_id=member, profile_id=issued["profile_id"], idempotency_key="revoke")
    assert replay["replayed"] is True
    assert provisioner.calls == 2
    assert db.execute("SELECT state FROM address_leases").fetchone()[0] == "quarantine"


def test_reconciliation_reports_missing_and_never_deletes_unmanaged(tmp_path):
    provisioner = FakeProvisioner(); db, service, member = setup(tmp_path, provisioner)
    service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="issue")
    report = service.reconcile(server_id="s1")
    assert report["ok"] is False and len(report["missing_managed"]) == 1
    assert db.execute("SELECT state FROM vpn_profiles").fetchone()[0] == "applied"


def test_reconciliation_records_first_handshake_only_after_profile_creation(tmp_path):
    provisioner = FakeProvisioner(); db, service, member = setup(tmp_path, provisioner)
    issued = service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="issue")
    fingerprint = next(iter(service.store.managed_profiles("s1")))
    provisioner.inspect = lambda **_: {"ok": True, "live_checked": True,
        "fingerprints": [fingerprint], "live_fingerprints": [fingerprint], "live_peers": [{"fingerprint": fingerprint,
        "latest_handshake": int((NOW + timedelta(minutes=1)).timestamp())}]}
    report = service.reconcile(server_id="s1")
    profile = service.store.member_profiles(member)[0]
    assert report["connected_updated"] == 1 and profile["connection_state"] == "confirmed"
    assert profile["id"] == issued["profile_id"] and profile["first_handshake_at"] is not None


def test_reconcile_all_isolates_one_unavailable_server(tmp_path):
    provisioner = FakeProvisioner(); _db, service, _member = setup(tmp_path, provisioner)
    service.config["servers"].append({"id": "s2", "access": {"issuance_enabled": True}})
    original = provisioner.inspect
    provisioner.inspect = lambda **kw: (_ for _ in ()).throw(RuntimeError("offline")) if kw["server_id"] == "s2" else original(**kw)
    assert service.reconcile_all() == {"checked": 1, "failed": 1, "connected_updated": 0}


def test_orphan_cleanup_revokes_lost_one_time_profile(tmp_path):
    provisioner = FakeProvisioner(); db, service, member = setup(tmp_path, provisioner)
    service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="issue")
    db.execute("UPDATE vpn_profiles SET created_at=?,updated_at=?", (
        (NOW - timedelta(hours=1)).isoformat(), (NOW - timedelta(hours=1)).isoformat()))
    assert service.cleanup_orphan_profiles() == {"cleaned": 1, "failed": 0}
    assert service.store.member_profiles(member)[0]["state"] == "revoked"


def test_orphan_cleanup_never_revokes_ambiguous_legacy_delivery(tmp_path):
    provisioner = FakeProvisioner(); db, service, member = setup(tmp_path, provisioner)
    service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="issue")
    old = (NOW - timedelta(hours=1)).isoformat()
    db.execute("UPDATE vpn_profiles SET delivery_state='unknown_legacy',delivery_updated_at=?,created_at=?", (old, old))
    assert service.cleanup_orphan_profiles() == {"cleaned": 0, "failed": 0}
    assert service.store.member_profiles(member)[0]["state"] == "applied"


def test_ban_schedules_and_processes_immediate_revoke(tmp_path):
    db, service, member = setup(tmp_path, FakeProvisioner())
    issued = service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="issue")
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member", now=NOW)
    result = service.process_lifecycle_jobs()
    assert result == {"processed": 1, "failed": 0}
    assert service.store.member_profiles(member)[0]["state"] == "revoked"
    assert issued["profile_id"]


def test_failed_lifecycle_job_uses_retry_backoff(tmp_path):
    provisioner = FakeProvisioner()
    db, service, member = setup(tmp_path, provisioner)
    service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="issue")
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member", now=NOW)
    provisioner.failure = RuntimeError("offline")
    assert service.process_lifecycle_jobs() == {"processed": 0, "failed": 1}
    assert service.store.due_lifecycle_jobs(now=NOW) == []
    row = db.execute("SELECT state,attempts,due_at FROM access_lifecycle_jobs").fetchone()
    assert row[0] == "failed" and row[1] == 1 and row[2] > NOW.isoformat()
    service.store.record_membership(Identity(1, "member"), "active", source="chat_member", now=NOW)
    assert db.execute("SELECT state FROM access_lifecycle_jobs").fetchone()[0] == "cancelled"


def test_failed_lifecycle_revoke_retries_remote_operation_before_completing(tmp_path):
    provisioner = FakeProvisioner()
    db, service, member = setup(tmp_path, provisioner)
    service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="issue")
    service.store.record_membership(Identity(1, "member"), "banned", source="chat_member", now=NOW)

    provisioner.failure = RuntimeError("offline")
    assert service.process_lifecycle_jobs() == {"processed": 0, "failed": 1}
    assert service.store.member_profiles(member)[0]["state"] == "needs_review"

    provisioner.failure = None
    db.execute("UPDATE access_lifecycle_jobs SET due_at=?", (NOW.isoformat(),))
    assert service.process_lifecycle_jobs() == {"processed": 1, "failed": 0}
    assert service.store.member_profiles(member)[0]["state"] == "revoked"
    assert db.execute("SELECT state FROM access_lifecycle_jobs").fetchone()[0] == "completed"
    assert provisioner.calls == 3


def test_a_revoked_peer_or_client_back_on_the_host_is_not_in_order(tmp_path):
    """A restore from a copy older than a revocation must not pass the check before the entry opens."""
    import hashlib
    provisioner = FakeProvisioner(); db, service, member = setup(tmp_path, provisioner)
    service.issue(member_id=member, server_id="s1", public_key=KEY, idempotency_key="issue")
    fingerprint = next(iter(service.store.managed_profiles("s1")))
    db.execute("UPDATE vpn_profiles SET state='revoked'"); db.commit()
    now = NOW.isoformat()
    db.execute("INSERT INTO devices VALUES ('d1',?,'phone',?,?)", (member, now, now))
    db.execute("INSERT INTO devices VALUES ('d2',?,'laptop',?,NULL)", (member, now))
    for record, device, label, state in (("x1", "d1", "d-old", "removed"), ("x2", "d2", "d-live", "active")):
        db.execute("INSERT INTO device_xray(id,device_id,member_id,server_id,label,credential_ref,storage_key,sha256,"
                   "size_bytes,state,created_at,updated_at) VALUES (?,?,?,'s1',?,?,'k'||?,'h',1,?,?,?)",
                   (record, device, member, label, "c" + record, record, state, now, now))
    db.commit()
    ref = {label: hashlib.sha256(f"vpnpulse-{label}".encode()).hexdigest()[:12] for label in ("d-old", "d-live")}
    def inspect(peers, refs):
        return lambda **_: {"ok": True, "live_checked": True, "fingerprints": peers, "live_fingerprints": peers,
                            "live_peers": [], "xray_checked": True, "xray_credential_refs": refs}
    provisioner.inspect = inspect([], [ref["d-live"]])
    assert service.reconcile(server_id="s1")["ok"] is True
    provisioner.inspect = inspect([fingerprint], [ref["d-live"]])
    report = service.reconcile(server_id="s1")
    assert report["ok"] is False and report["revoked_present"] == [fingerprint]
    provisioner.inspect = inspect([], [ref["d-live"], ref["d-old"]])
    report = service.reconcile(server_id="s1")
    assert report["ok"] is False and report["xray_removed_present"] == [ref["d-old"]]
    provisioner.inspect = inspect([], [])
    report = service.reconcile(server_id="s1")
    assert report["ok"] is False and report["xray_missing"] == [ref["d-live"]]
