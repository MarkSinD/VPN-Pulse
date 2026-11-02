from datetime import UTC, datetime
import hashlib
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from test_api import ANALYTICS_SCHEMA, BOT_TOKEN, Membership, init_data
from vpnpulse.api import create_app
from vpnpulse.artifact_store import ArtifactIdentity, EncryptedArtifactStore
from vpnpulse.auth import Identity
from vpnpulse.profile_service import ProfileService, ProfileServiceError
from vpnpulse.owner_bundle import OwnerBundleStore
from vpnpulse.storage import SqliteReadModel, SqliteStore, apply_migrations, connect

ROOT = Path(__file__).parents[1]
NOW = datetime(2026, 11, 1, tzinfo=UTC)


class RealityProvisioner:
    def __init__(self):
        self.calls = []

    def issue_reality(self, **kwargs):
        self.calls.append(kwargs)
        return {"ok": True}

    def issue(self, **kwargs):  # pragma: no cover - compatibility protocol
        raise AssertionError("AWG issue must not be used")

    def revoke(self, **kwargs):
        return {"ok": True}

    def inspect(self, **kwargs):
        return {"ok": True, "persistent_checked": True,
                "credential_refs": [hashlib.sha256(call["client_id"].encode()).hexdigest()
                                    for call in self.calls]}


class MutableMembership(Membership):
    def __init__(self):
        self.roles = {1: "member", 2: "admin"}

    def role_for(self, user_id: int):
        return self.roles.get(user_id)


def setup(tmp_path):
    config = {
        "access": {"member_registry_enabled": True, "grants_enabled": True, "issuance_enabled": True,
                   "preprovisioned_profiles_enabled": True,
                   "preprovision_new_members_enabled": True},
        "servers": [{"id": "door", "type": "hiddify", "name": {"ru": "Защищённый доступ", "en": "Secure access"},
                     "country_code": "FI", "enabled": True, "recommended_priority": 1,
                     "access": {"issuance_enabled": True, "maintenance": False,
                                "profile_mode": "preprovisioned"}}],
        "monitoring": {"freshness_seconds": 180}, "retention": {},
    }
    deployment = {"servers": {"door": {
        "profile_mode": "preprovisioned_reality", "endpoint": "vpn.example:443",
        "endpoint_revision": "rev-1", "reality": {"public_key": "public-key", "short_id": "abcd1234",
        "server_name": "www.example.com", "fingerprint": "chrome", "flow": "xtls-rprx-vision"}}}}
    db = connect(tmp_path / "reality.sqlite3"); apply_migrations(db, ROOT / "migrations")
    db.execute("INSERT INTO servers VALUES ('door','Door','hiddify',1,1,?,?)", (NOW.isoformat(), NOW.isoformat()))
    store = SqliteStore(db, analytics_schema=ANALYTICS_SCHEMA, config=config, pepper=BOT_TOKEN,
                        identity_key="identity-key", now=lambda: NOW)
    artifact_store = EncryptedArtifactStore(tmp_path / "artifacts", b"a" * 32)
    provisioner = RealityProvisioner()
    service = ProfileService(store, config, deployment, provisioner, artifact_store=artifact_store)
    return db, store, service, provisioner, config


def test_preprovision_is_idempotent_and_secrets_never_enter_sqlite(tmp_path):
    db, store, service, provisioner, _ = setup(tmp_path)
    member = store.record_membership(Identity(101, "member", display_name="No username"), "active",
                                     source="admin_import", now=NOW)
    store.grant_access(member, "door", actor="owner", reason="confirmed roster", now=NOW)
    first = service.preprovision_reality(member_id=member, server_id="door", idempotency_key="one")
    second = service.preprovision_reality(member_id=member, server_id="door", idempotency_key="one")
    assert first["artifact_state"] == "ready" and second["replayed"] is True
    assert len(provisioner.calls) == 1
    client_id = provisioner.calls[0]["client_id"]
    database_dump = " ".join(str(row) for table in ("vpn_profiles", "profile_operations", "profile_artifacts")
                             for row in db.execute(f"SELECT * FROM {table}").fetchall())
    assert client_id not in database_dump and "vless://" not in database_dump
    artifact = store.current_profile_artifact(first["profile_id"], member_id=member)
    assert artifact and client_id.encode() not in (service.artifact_store.root / artifact["storage_key"]).read_bytes()


def test_failure_after_remote_apply_is_needs_review_and_never_issues_second_uuid(tmp_path, monkeypatch):
    db, store, service, provisioner, _ = setup(tmp_path)
    member = store.record_membership(Identity(101, "member"), "active",
                                     source="admin_import", now=NOW)
    store.grant_access(member, "door", actor="owner", reason="test", now=NOW)
    original = store.mark_profile_artifact_ready

    def fail_commit(*_args, **_kwargs):
        raise OSError("injected database failure")

    monkeypatch.setattr(store, "mark_profile_artifact_ready", fail_commit)
    with pytest.raises(ProfileServiceError, match="provisioner_result_unknown"):
        service.preprovision_reality(
            member_id=member, server_id="door", idempotency_key="post-apply-failure")
    monkeypatch.setattr(store, "mark_profile_artifact_ready", original)

    operation = db.execute(
        "SELECT state,error_code FROM profile_operations WHERE idempotency_key=?",
        ("post-apply-failure",),
    ).fetchone()
    assert tuple(operation) == ("needs_review", "ARTIFACT_COMMIT_FAILED")
    with pytest.raises(ProfileServiceError, match="provisioner_result_unknown"):
        service.preprovision_reality(
            member_id=member, server_id="door", idempotency_key="post-apply-failure")
    assert len(provisioner.calls) == 1


def test_confirmed_roster_batch_resumes_without_duplicate_credentials(tmp_path):
    db, store, service, provisioner, _ = setup(tmp_path)
    for telegram_id in (101, 102):
        store.record_membership(Identity(telegram_id, "member"), "active", source="admin_import", now=NOW)
    store.record_membership(Identity(103, "member"), "left", source="admin_import", now=NOW)
    preview = store.create_roster_preview(actor="owner", now=NOW)
    assert preview == {"id": preview["id"], "state": "preview", "known_active": 2,
                       "unknown": 0, "left": 1, "banned": 0, "included": 2}
    store.confirm_roster(preview["id"], now=NOW)
    batch = store.create_profile_batch("door", preview["id"], "rev-1", actor="owner", now=NOW)
    result = service.run_reality_batch(batch["id"], actor="owner")
    again = service.run_reality_batch(batch["id"], actor="owner")
    assert result["counts"] == {"ready": 2} and again["processed"] == 0
    assert len(provisioner.calls) == 2
    assert db.execute("SELECT count(*) FROM vpn_profiles WHERE profile_kind='reality'").fetchone()[0] == 2


def test_new_active_member_is_converged_once_by_background_preprovisioning(tmp_path):
    _db, store, service, provisioner, _config = setup(tmp_path)
    member = store.record_membership(Identity(101, "member"), "active", source="chat_member", now=NOW)
    store.grant_access(member, "door", actor="group-membership", reason="auto", now=NOW)
    first = service.preprovision_missing_active_members()
    second = service.preprovision_missing_active_members()
    assert first == {"processed": 1, "failed": 0}
    assert second == {"processed": 0, "failed": 0}
    assert len(provisioner.calls) == 1


def test_preprovisioning_circuit_breaker_blocks_direct_and_resumed_mutations(tmp_path):
    _db, store, service, provisioner, config = setup(tmp_path)
    member = store.record_membership(Identity(101, "member"), "active",
                                     source="admin_import", now=NOW)
    store.grant_access(member, "door", actor="owner", reason="test", now=NOW)
    preview = store.create_roster_preview(actor="owner", now=NOW)
    store.confirm_roster(preview["id"], now=NOW)
    batch = store.create_profile_batch("door", preview["id"], "rev-1", actor="owner", now=NOW)

    config["access"]["preprovisioned_profiles_enabled"] = False

    with pytest.raises(ProfileServiceError, match="reality_preprovisioning_disabled"):
        service.preprovision_reality(member_id=member, server_id="door", idempotency_key="disabled")
    with pytest.raises(ProfileServiceError, match="reality_preprovisioning_disabled"):
        service.run_reality_batch(batch["id"], actor="owner")
    with pytest.raises(ProfileServiceError, match="reality_preprovisioning_disabled"):
        service.refresh_reality_artifacts("door")
    assert service.preprovision_missing_active_members() == {"processed": 0, "failed": 0}
    assert provisioner.calls == []


def test_new_member_preprovisioning_has_an_independent_default_off_gate(tmp_path):
    _db, store, service, provisioner, config = setup(tmp_path)
    member = store.record_membership(Identity(101, "member"), "active",
                                     source="chat_member", now=NOW)
    store.grant_access(member, "door", actor="group-membership", reason="auto", now=NOW)

    config["access"]["preprovision_new_members_enabled"] = False

    assert service.preprovision_missing_active_members() == {"processed": 0, "failed": 0}
    assert provisioner.calls == []


def test_member_can_repeat_server_owned_send_and_download_but_not_another_profile(tmp_path):
    _db, store, service, _provisioner, config = setup(tmp_path)
    sent = []
    app = create_app(bot_token=BOT_TOKEN, membership=Membership(),
                     read_model=SqliteReadModel(store.db, config, now=lambda: NOW), store=store,
                     config=config, analytics_schema=ANALYTICS_SCHEMA, now=lambda: NOW,
                     profile_service=service,
                     profile_sender=lambda telegram_id, filename, content:
                         sent.append((telegram_id, filename, content)) or {"ok": True, "message_id": len(sent)})
    member = TestClient(app, base_url="https://testserver")
    assert member.post("/api/v1/sessions", json={"init_data": init_data(1, at=NOW)}).status_code == 204
    member_id = member.get("/api/v1/sessions/current").json()["member_id"]
    store.grant_access(member_id, "door", actor="owner", reason="test", now=NOW)
    ready = service.preprovision_reality(member_id=member_id, server_id="door", idempotency_key="member-1")
    profile_id = ready["profile_id"]
    assert member.post(f"/api/v1/access/profiles/{profile_id}/send").status_code == 204
    assert member.post(f"/api/v1/access/profiles/{profile_id}/send").status_code == 204
    downloaded = member.get(f"/api/v1/access/profiles/{profile_id}/file")
    assert downloaded.status_code == 200 and downloaded.content.startswith(b"vless://")
    assert downloaded.headers["cache-control"].startswith("no-store") and len(sent) == 2

    other_id = store.record_membership(Identity(9, "member"), "active", source="admin_import", now=NOW)
    store.grant_access(other_id, "door", actor="owner", reason="test", now=NOW)
    other = service.preprovision_reality(member_id=other_id, server_id="door", idempotency_key="member-9")
    assert member.get(f"/api/v1/access/profiles/{other['profile_id']}/file").status_code == 404
    assert member.post(f"/api/v1/access/profiles/{other['profile_id']}/send").status_code == 404


def test_left_or_banned_live_membership_blocks_repeat_delivery(tmp_path):
    _db, store, service, _provisioner, config = setup(tmp_path)
    membership = MutableMembership()
    app = create_app(bot_token=BOT_TOKEN, membership=membership,
                     read_model=SqliteReadModel(store.db, config, now=lambda: NOW), store=store,
                     config=config, analytics_schema=ANALYTICS_SCHEMA, now=lambda: NOW,
                     profile_service=service,
                     profile_sender=lambda *_args: {"ok": True, "message_id": 1})
    client = TestClient(app, base_url="https://testserver")
    assert client.post("/api/v1/sessions", json={"init_data": init_data(1, at=NOW)}).status_code == 204
    member_id = client.get("/api/v1/sessions/current").json()["member_id"]
    store.grant_access(member_id, "door", actor="owner", reason="test", now=NOW)
    profile = service.preprovision_reality(
        member_id=member_id, server_id="door", idempotency_key="membership-loss")
    for live_state in (None, "banned"):
        membership.roles[1] = live_state
        assert client.get(f"/api/v1/access/profiles/{profile['profile_id']}/file").status_code == 403
        assert client.post(f"/api/v1/access/profiles/{profile['profile_id']}/send").status_code == 403


def test_member_role_cannot_create_or_download_owner_bundle(tmp_path):
    _db, store, service, _provisioner, config = setup(tmp_path)
    app = create_app(bot_token=BOT_TOKEN, membership=Membership(),
                     read_model=SqliteReadModel(store.db, config, now=lambda: NOW), store=store,
                     config=config, analytics_schema=ANALYTICS_SCHEMA, now=lambda: NOW,
                     profile_service=service)
    client = TestClient(app, base_url="https://testserver")
    assert client.post("/api/v1/sessions", json={"init_data": init_data(1, at=NOW)}).status_code == 204
    opaque_id = "00000000-0000-0000-0000-000000000000"
    assert client.post(f"/api/v1/admin/profile-batches/{opaque_id}/owner-bundle").status_code == 403
    assert client.get(f"/api/v1/admin/owner-bundles/{opaque_id}/file").status_code == 403


def test_owner_bundle_is_encrypted_and_recovery_key_is_not_persisted(tmp_path):
    db, store, service, _provisioner, _config = setup(tmp_path)
    member = store.record_membership(Identity(101, "member", display_name="Алиса"), "active",
                                     source="admin_import", now=NOW)
    preview = store.create_roster_preview(actor="owner", now=NOW); store.confirm_roster(preview["id"], now=NOW)
    batch = store.create_profile_batch("door", preview["id"], "rev-1", actor="owner", now=NOW)
    service.run_reality_batch(batch["id"], actor="owner")
    result = service.create_owner_bundle(batch["id"], actor="owner")
    record = store.owner_bundle(result["id"], now=NOW)
    blob = service.owner_bundle_store.read_encrypted(record["storage_key"])
    assert not blob.startswith(b"PK") and b"vless://" not in blob
    archive = OwnerBundleStore.decrypt(blob, result["id"], result["recovery_key"])
    with ZipFile(BytesIO(archive)) as zipped:
        assert "manifest.json" in zipped.namelist()
        assert any(name.endswith(".txt") for name in zipped.namelist())
        assert b"vless://" in zipped.read(next(name for name in zipped.namelist() if name.endswith(".txt")))
        assert b"101" not in zipped.read("manifest.json")
    database_dump = " ".join(str(row) for row in db.execute("SELECT * FROM owner_bundles").fetchall())
    assert result["recovery_key"] not in database_dump and member not in blob.decode("latin1", errors="ignore")


def test_endpoint_revision_refresh_keeps_uuid_and_old_artifact_until_atomic_switch(tmp_path):
    _db, store, service, provisioner, _config = setup(tmp_path)
    member = store.record_membership(Identity(101, "member"), "active", source="admin_import", now=NOW)
    store.grant_access(member, "door", actor="owner", reason="test", now=NOW)
    issued = service.preprovision_reality(member_id=member, server_id="door", idempotency_key="refresh")
    profile_id = issued["profile_id"]
    before = store.current_profile_artifact(profile_id, member_id=member)
    before_content = service.artifact_store.read(
        before["storage_key"],
        ArtifactIdentity(profile_id, member, "door", before["version"], before["endpoint_revision"]),
        sha256=before["sha256"], size_bytes=before["size_bytes"])
    client_id = provisioner.calls[0]["client_id"]
    service.deployment["servers"]["door"]["endpoint"] = "new.example:443"
    service.deployment["servers"]["door"]["endpoint_revision"] = "rev-2"
    refreshed = service.refresh_reality_artifacts("door")
    after = store.current_profile_artifact(profile_id, member_id=member)
    after_content = service.artifact_store.read(
        after["storage_key"],
        ArtifactIdentity(profile_id, member, "door", after["version"], after["endpoint_revision"]),
        sha256=after["sha256"], size_bytes=after["size_bytes"])
    assert refreshed == {"server_id": "door", "endpoint_revision": "rev-2",
                         "updated": 1, "skipped": 0, "failed": 0, "ok": True}
    assert client_id.encode() in before_content and client_id.encode() in after_content
    assert b"@new.example:443" in after_content and after["version"] == before["version"] + 1
    assert len(provisioner.calls) == 1
    assert service.reconcile(server_id="door")["ok"] is True
