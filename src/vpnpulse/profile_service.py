"""Transactional profile orchestration independent of SSH transport."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import json
import logging
import re
import subprocess
import threading
from typing import Protocol
import weakref
from urllib.parse import quote, unquote, urlencode, urlsplit
import uuid

from vpnpulse.access_policy import issuance_decision
from vpnpulse.artifact_store import ArtifactIdentity, ArtifactStoreError, EncryptedArtifactStore
from vpnpulse.owner_bundle import OwnerBundleError, OwnerBundleStore
from vpnpulse.storage.store import SqliteStore

log = logging.getLogger(__name__)


class Provisioner(Protocol):
    def issue(self, *, server_id: str, public_key: str, address: str, idempotency_key: str) -> dict: ...
    def revoke(self, *, server_id: str, public_key: str, idempotency_key: str) -> dict: ...
    def inspect(self, *, server_id: str) -> dict: ...
    def issue_reality(self, *, server_id: str, client_id: str, label: str,
                      idempotency_key: str) -> dict: ...


def rebuilt_storage_key(profile_id: str, version: int) -> str:
    """Deterministic name of a rebuilt device file, so an interrupted write is found again."""
    return hashlib.sha256(f"{profile_id}:{version}".encode()).hexdigest()[:32] + ".bin"


@dataclass(frozen=True)
class ProfileServiceError(RuntimeError):
    code: str

    def __str__(self) -> str:
        return self.code


class ProfileService:
    def __init__(self, store: SqliteStore, config: dict, deployment: dict, provisioner: Provisioner,
                 artifact_store: EncryptedArtifactStore | None = None,
                 owner_bundle_store: OwnerBundleStore | None = None) -> None:
        self.store, self.config, self.deployment, self.provisioner = store, config, deployment, provisioner
        self.artifact_store = artifact_store
        self.owner_bundle_store = owner_bundle_store or (
            OwnerBundleStore(artifact_store.root / "owner-bundles") if artifact_store else None)
        # Weak values: a device's lock exists only while someone holds or waits for it.
        self._device_locks: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
        self._device_locks_guard = threading.Lock()

    def device_lock(self, device_id: str | None):
        """Lock that serializes remote changes of one device in this process.

        Only work on the same device waits; reads, downloads and other devices never wait for an
        SSH call. The lock object is returned as is (not a generator context) so a frozen
        ProfileServiceError passes through.
        """
        if not device_id:
            return nullcontext()
        with self._device_locks_guard:
            return self._device_locks.setdefault(device_id, threading.RLock())

    def is_preprovisioned_reality(self, server_id: str) -> bool:
        server = (self.deployment.get("servers") or {}).get(server_id) or {}
        return server.get("profile_mode") == "preprovisioned_reality"

    def preprovisioning_enabled(self) -> bool:
        """Return the global circuit-breaker state for durable Reality profiles."""
        return (self.config.get("access") or {}).get("preprovisioned_profiles_enabled") is True

    def _require_preprovisioning_enabled(self) -> None:
        if not self.preprovisioning_enabled():
            raise ProfileServiceError("reality_preprovisioning_disabled")

    @staticmethod
    def _reality_uri(server: dict, client_id: str, label: str) -> bytes:
        reality = server.get("reality") or {}
        endpoint = str(server.get("endpoint") or "")
        if ":" not in endpoint or any(char in endpoint for char in "\r\n/?#"):
            raise ProfileServiceError("invalid_reality_deployment")
        required = {"public_key": reality.get("public_key"), "short_id": reality.get("short_id"),
                    "server_name": reality.get("server_name")}
        if not all(isinstance(value, str) and value for value in required.values()):
            raise ProfileServiceError("invalid_reality_deployment")
        query = urlencode({"encryption": "none", "flow": reality.get("flow", "xtls-rprx-vision"),
                           "fp": reality.get("fingerprint", "chrome"), "pbk": required["public_key"],
                           "security": "reality", "sid": required["short_id"],
                           "sni": required["server_name"], "type": "tcp"})
        uri = f"vless://{client_id}@{endpoint}?{query}#{quote(label, safe='-_.~')}\n"
        return uri.encode("utf-8")

    def preprovision_reality(self, *, member_id: str, server_id: str,
                             idempotency_key: str) -> dict:
        self._require_preprovisioning_enabled()
        if not self.is_preprovisioned_reality(server_id) or self.artifact_store is None:
            raise ProfileServiceError("reality_preprovisioning_disabled")
        server = (self.deployment.get("servers") or {}).get(server_id) or {}
        endpoint_revision = str(server.get("endpoint_revision") or "")
        if not endpoint_revision or len(endpoint_revision) > 80:
            raise ProfileServiceError("invalid_endpoint_revision")
        existing = self.store.db.execute(
            """SELECT p.id,p.state,o.state FROM vpn_profiles p JOIN profile_operations o ON o.profile_id=p.id
               WHERE o.idempotency_key=?""", (idempotency_key,),
        ).fetchone()
        if existing:
            artifact = self.store.current_profile_artifact(existing[0], member_id=member_id)
            if artifact:
                return {"profile_id": existing[0], "profile_state": existing[1],
                        "artifact_state": "ready", "replayed": True}
            if existing[2] == "failed":
                raise ProfileServiceError("provisioner_failed")
            # The UUID is intentionally absent from SQLite.  Without a ready
            # artifact we cannot prove whether a previous remote apply
            # happened, and must never generate a second credential.
            raise ProfileServiceError("provisioner_result_unknown")
        client_id = str(uuid.uuid4())
        credential_ref = hashlib.sha256(client_id.encode()).hexdigest()
        try:
            reservation = self.store.reserve_reality_profile(
                member_id, server_id, credential_ref, idempotency_key=idempotency_key)
        except ValueError as error:
            raise ProfileServiceError(str(error).replace(" ", "_")) from error
        if reservation["replayed"]:
            artifact = self.store.current_profile_artifact(reservation["profile_id"], member_id=member_id)
            if artifact:
                return {**reservation, "artifact_state": "ready"}
            raise ProfileServiceError("provisioner_result_unknown")
        profile_id, operation_id = reservation["profile_id"], reservation["operation_id"]
        label_data = self.store.member_label(member_id) or {}
        support_id = str(label_data.get("support_id") or member_id[:8])
        label = f"VPN Pulse {support_id}"
        content = self._reality_uri(server, client_id, label)
        identity = ArtifactIdentity(profile_id, member_id, server_id, 1, endpoint_revision)
        metadata = self.artifact_store.put(identity, content)
        filename = f"vpn-{server_id}-{support_id}.txt"
        artifact_id = self.store.add_profile_artifact(
            profile_id, version=1, endpoint_revision=endpoint_revision, filename=filename,
            media_type="text/plain; charset=utf-8", **metadata)
        self.store.set_profile_operation(operation_id, "applying")
        try:
            self.provisioner.issue_reality(server_id=server_id, client_id=client_id,
                                           label=support_id, idempotency_key=idempotency_key)
        except TimeoutError as error:
            self.store.set_profile_operation(operation_id, "needs_review", error_code="PROVISIONER_TIMEOUT")
            raise ProfileServiceError("provisioner_result_unknown") from error
        except Exception as error:
            self.store.set_profile_operation(operation_id, "failed", error_code="PROVISIONER_FAILED")
            raise ProfileServiceError("provisioner_failed") from error
        try:
            committed = self.store.mark_profile_artifact_ready(artifact_id, operation_id)
            if not committed:
                raise RuntimeError("artifact state changed")
        except Exception as error:
            # Xray has already accepted the credential.  Preserve the same
            # UUID/artifact and force reconciliation instead of retrying with
            # another UUID.
            self.store.set_profile_operation(
                operation_id, "needs_review", error_code="ARTIFACT_COMMIT_FAILED")
            raise ProfileServiceError("provisioner_result_unknown") from error
        return {"profile_id": profile_id, "profile_state": "applied", "artifact_state": "ready",
                "artifact_version": 1, "replayed": False}

    def run_reality_batch(self, batch_id: str, *, actor: str) -> dict:
        self._require_preprovisioning_enabled()
        status = self.store.batch_status(batch_id)
        if not status:
            raise ProfileServiceError("batch_not_found")
        server_id = status["server_id"]
        processed = 0
        for item in self.store.batch_members(batch_id):
            member_id = item["member_id"]
            self.store.set_batch_item(batch_id, member_id, "provisioning")
            try:
                self.store.grant_access(member_id, server_id, actor=actor,
                                        reason="confirmed roster preprovision")
                result = self.preprovision_reality(
                    member_id=member_id, server_id=server_id,
                    idempotency_key=f"batch:{batch_id}:{member_id}")
                self.store.set_batch_item(batch_id, member_id, "ready", profile_id=result["profile_id"])
                processed += 1
            except ProfileServiceError as error:
                state = "needs_review" if error.code == "provisioner_result_unknown" else "failed"
                self.store.set_batch_item(batch_id, member_id, state, safe_error_code=error.code.upper())
        return {"processed": processed, **(self.store.batch_status(batch_id) or {})}

    def refresh_reality_artifacts(self, server_id: str) -> dict:
        """Rebuild durable files for an endpoint revision without changing any client UUID."""
        self._require_preprovisioning_enabled()
        if not self.is_preprovisioned_reality(server_id) or self.artifact_store is None:
            raise ProfileServiceError("reality_preprovisioning_disabled")
        server = (self.deployment.get("servers") or {}).get(server_id) or {}
        endpoint_revision = str(server.get("endpoint_revision") or "")
        if not endpoint_revision or len(endpoint_revision) > 80:
            raise ProfileServiceError("invalid_endpoint_revision")
        updated = skipped = failed = 0
        for profile in self.store.reality_profiles(server_id):
            current = self.store.current_profile_artifact(profile["id"], member_id=profile["member_id"])
            if current is None:
                failed += 1
                continue
            if current["endpoint_revision"] == endpoint_revision:
                skipped += 1
                continue
            try:
                old_content = self.artifact_store.read(
                    current["storage_key"],
                    ArtifactIdentity(profile["id"], profile["member_id"], server_id,
                                     current["version"], current["endpoint_revision"]),
                    sha256=current["sha256"], size_bytes=current["size_bytes"])
                parsed = urlsplit(old_content.decode("utf-8").strip())
                if parsed.scheme != "vless" or parsed.password is not None or parsed.username is None:
                    raise ValueError("invalid durable profile")
                parsed_id = uuid.UUID(parsed.username)
                if parsed_id.version != 4:
                    raise ValueError("durable profile is not UUIDv4")
                client_id = str(parsed_id)
                if not hashlib.sha256(client_id.encode()).hexdigest() == profile["credential_ref"]:
                    raise ValueError("credential reference mismatch")
                label = unquote(parsed.fragment) or f"VPN Pulse {profile['support_id']}"
                content = self._reality_uri(server, client_id, label)
                version = self.store.next_profile_artifact_version(profile["id"])
                identity = ArtifactIdentity(profile["id"], profile["member_id"], server_id,
                                            version, endpoint_revision)
                metadata = self.artifact_store.put(identity, content)
                try:
                    artifact_id = self.store.add_profile_artifact(
                        profile["id"], version=version, endpoint_revision=endpoint_revision,
                        filename=current["filename"], media_type=current["media_type"], **metadata)
                    if not self.store.mark_profile_artifact_ready(artifact_id, None):
                        raise RuntimeError("artifact state changed")
                except Exception:
                    self.artifact_store.delete(metadata["storage_key"])
                    raise
                updated += 1
            except (ArtifactStoreError, UnicodeError, ValueError, RuntimeError):
                failed += 1
        return {"server_id": server_id, "endpoint_revision": endpoint_revision,
                "updated": updated, "skipped": skipped, "failed": failed,
                "ok": failed == 0}

    def create_owner_bundle(self, batch_id: str, *, actor: str, ttl_hours: int = 24) -> dict:
        if self.artifact_store is None or self.owner_bundle_store is None:
            raise ProfileServiceError("artifact_store_unavailable")
        status = self.store.batch_status(batch_id)
        if not status or status["state"] != "completed":
            raise ProfileServiceError("completed_batch_required")
        entries, manifest = [], []
        for row in self.store.owner_bundle_entries(batch_id):
            artifact = self.store.current_profile_artifact(row["profile_id"], member_id=row["member_id"])
            if artifact is None:
                raise ProfileServiceError("artifact_not_ready")
            try:
                content = self.artifact_store.read(
                    artifact["storage_key"],
                    ArtifactIdentity(row["profile_id"], row["member_id"], status["server_id"],
                                     artifact["version"], artifact["endpoint_revision"]),
                    sha256=artifact["sha256"], size_bytes=artifact["size_bytes"])
            except ArtifactStoreError as error:
                raise ProfileServiceError("artifact_unavailable") from error
            entries.append((artifact["filename"], content))
            manifest.append({"support_id": row["support_id"], "display_name": row["display_name"],
                             "filename": artifact["filename"], "artifact_version": artifact["version"]})
        now = self.store.now()
        bundle_id = self.store.create_owner_bundle_record(
            batch_id, actor=actor, expires_at=now + timedelta(hours=ttl_hours), now=now)
        try:
            result = self.owner_bundle_store.create(bundle_id, entries, manifest)
        except (ArtifactStoreError, OwnerBundleError, OSError) as error:
            raise ProfileServiceError("owner_bundle_write_failed") from error
        self.store.finish_owner_bundle(bundle_id, storage_key=result["storage_key"],
                                       sha256=result["sha256"], size_bytes=result["size_bytes"], now=now)
        return {"id": bundle_id, "state": "ready", "files": len(entries),
                "recovery_key": result["recovery_key"],
                "expires_at": self.store.owner_bundle(bundle_id, now=now)["expires_at"]}

    def issue(self, *, member_id: str, server_id: str, public_key: str, idempotency_key: str) -> dict:
        decision = issuance_decision(self.config, server_id)
        if not decision.allowed:
            raise ProfileServiceError(decision.code or "issuance_disabled")
        server = (self.deployment.get("servers") or {}).get(server_id) or {}
        addresses = list(server.get("addresses") or [])
        if not addresses:
            raise ProfileServiceError("pool_unavailable")
        try:
            reservation = self.store.reserve_profile(member_id, server_id, public_key, addresses,
                                                       idempotency_key=idempotency_key)
        except ValueError as error:
            raise ProfileServiceError(str(error).replace(" ", "_")) from error
        if reservation["replayed"]:
            return {**reservation, "delivery": None, "recoverability": "regenerate_required"}
        operation_id = reservation["operation_id"]
        self.store.set_profile_operation(operation_id, "applying")
        try:
            delivery = self.provisioner.issue(server_id=server_id, public_key=public_key,
                                               address=reservation["address"], idempotency_key=idempotency_key)
        except TimeoutError as error:
            self.store.set_profile_operation(operation_id, "needs_review", error_code="PROVISIONER_TIMEOUT")
            raise ProfileServiceError("provisioner_result_unknown") from error
        except Exception as error:
            hours = int((self.config.get("access") or {}).get("address_quarantine_hours", 24))
            self.store.fail_profile_issue(operation_id, error_code="PROVISIONER_FAILED", quarantine_hours=hours)
            raise ProfileServiceError("provisioner_failed") from error
        self.store.set_profile_operation(operation_id, "applied")
        # Secret material remains ephemeral. Telegram delivery is a later, independently recorded fact.
        return {**reservation, "profile_state": "applied", "operation_state": "applied",
                "delivery": delivery, "recoverability": "client_memory"}

    def pool_status(self, server_id: str) -> dict:
        if self.is_preprovisioned_reality(server_id):
            enabled = self.artifact_store is not None and (
                self.config.get("access") or {}).get("preprovisioned_profiles_enabled") is True
            return {"total": 0, "free": 0, "used_or_quarantined": 0, "leased": 0,
                    "quarantine": 0, "exhausted": not enabled, "low": False}
        server = (self.deployment.get("servers") or {}).get(server_id) or {}
        status = self.store.profile_pool_status(server_id, list(server.get("addresses") or []))
        access = self.config.get("access") or {}
        percent = max(0, min(100, int(access.get("pool_low_percent", 10))))
        absolute = max(0, int(access.get("pool_low_free_addresses", 3)))
        status["low"] = status["total"] > 0 and (
            status["free"] <= absolute or status["free"] / status["total"] * 100 <= percent
        )
        return status

    def remove_device_peer(self, server_id: str, public_key: str, request_id: str, profile_id: str) -> bool:
        """Remove a device peer and confirm it is gone from both the file and the interface.

        Returns True only when the helper explicitly reported that this removal changed nothing
        (``changed: false``) and the peer is confirmed absent; any other answer, including a
        missing field, returns False. A retried removal may also report ``changed: false``, so
        callers rely on it only where no file was ever handed out (a failed issue).
        """
        result = self.provisioner.revoke(server_id=server_id, public_key=public_key,
                                         idempotency_key=request_id)
        if result.get("ok") is not True or result.get("dry_run"):
            raise ProfileServiceError("removal_unconfirmed")
        observed = self.provisioner.inspect(server_id=server_id)
        fp = hashlib.sha256(public_key.encode()).hexdigest()[:12]
        if (observed.get("live_checked") is not True or not isinstance(observed.get("fingerprints"), list)
                or not isinstance(observed.get("live_fingerprints"), list)
                or fp in observed["fingerprints"] or fp in observed["live_fingerprints"]):
            raise ProfileServiceError("removal_unconfirmed")
        if self.artifact_store is not None:
            # Every version goes: the first file, rebuilt versions and a rebuild that never committed.
            keys = {uuid.UUID(profile_id).hex + ".bin", *self.store.profile_artifact_storage_keys(profile_id),
                    rebuilt_storage_key(profile_id, self.store.next_profile_artifact_version(profile_id))}
            for key in sorted(keys):
                self.artifact_store.delete(key)
            with self.store.db:
                self.store.db.execute("UPDATE profile_artifacts SET state='deleted' WHERE profile_id=? "
                                      "AND state<>'deleted'", (profile_id,))
        return result.get("changed") is False

    def revoke(self, *, member_id: str, profile_id: str, idempotency_key: str) -> dict:
        try:
            operation = self.store.reserve_profile_revoke(member_id, profile_id, idempotency_key=idempotency_key)
        except ValueError as error:
            raise ProfileServiceError(str(error).replace(" ", "_")) from error
        # Only a completed revoke (or an already revoked/failed profile) is a
        # safe no-op replay.  A reserved, applying or needs_review revoke may
        # have stopped before the peer was removed (timeout, crash, restart),
        # so the same idempotent removal runs again before any caller may treat
        # the profile as revoked.
        if operation["replayed"] and (operation["operation_id"] is None
                                      or operation["operation_state"] == "completed"):
            return {key: value for key, value in operation.items() if key != "public_key"}
        operation_id = operation["operation_id"]
        row = self.store.db.execute("SELECT device_id FROM vpn_profiles WHERE id=?", (profile_id,)).fetchone()
        device_id = row[0] if row else None
        with self.device_lock(device_id):
            state = self.store.db.execute("SELECT state FROM vpn_profiles WHERE id=?", (profile_id,)).fetchone()
            if state and state[0] in {"revoked", "failed"}:
                # Another worker finished this device while we waited for its lock.
                self.store.set_profile_operation(operation_id, "completed")
                return {"operation_id": operation_id, "operation_state": "completed",
                        "server_id": operation["server_id"], "profile_state": state[0],
                        "replayed": operation["replayed"]}
            self.store.set_profile_operation(operation_id, "applying")
            try:
                if device_id:
                    self.remove_device_peer(operation["server_id"], operation["public_key"], "remove-" + operation_id, profile_id)
                else:
                    result = self.provisioner.revoke(server_id=operation["server_id"], public_key=operation["public_key"],
                                                     idempotency_key=idempotency_key)
                    if result.get("ok") is not True or result.get("dry_run"):
                        raise RuntimeError("removal was not confirmed")
            except TimeoutError as error:
                self.store.set_profile_operation(operation_id, "needs_review", error_code="PROVISIONER_TIMEOUT")
                raise ProfileServiceError("provisioner_result_unknown") from error
            except Exception as error:
                self.store.set_profile_operation(operation_id, "needs_review", error_code="PROVISIONER_FAILED")
                raise ProfileServiceError("provisioner_failed") from error
            hours = int((self.config.get("access") or {}).get("address_quarantine_hours", 24))
            self.store.release_profile(profile_id, quarantine_hours=hours)
            self.store.set_profile_operation(operation_id, "completed")
        return {"operation_id": operation_id, "operation_state": "completed", "server_id": operation["server_id"],
                "profile_state": "revoked", "replayed": operation["replayed"]}

    def reconcile(self, *, server_id: str) -> dict:
        observed = self.provisioner.inspect(server_id=server_id)
        if self.is_preprovisioned_reality(server_id):
            if observed.get("persistent_checked") is not True:
                raise ProfileServiceError("persistent_inspection_unavailable")
            actual = set(observed.get("credential_refs") or [])
            managed_profiles = self.store.managed_reality_profiles(server_id)
            expected = set(managed_profiles)
            missing = sorted(expected - actual)
            unmanaged = sorted(actual - expected)
            return {"server_id": server_id, "managed": len(expected), "observed": len(actual),
                    "missing_managed": missing, "unmanaged": unmanaged,
                    "connected_updated": 0,
                    "inventory": {"kind": "xray-reality", "client_count": len(actual)},
                    "ok": not missing}
        if observed.get("live_checked") is not True or not isinstance(observed.get("live_fingerprints"), list):
            raise ProfileServiceError("live_inspection_unavailable")
        inventory = self.store.sync_peer_inventory(server_id, observed)
        actual = set(observed["live_fingerprints"])
        disk = set(observed["fingerprints"])
        managed_profiles = self.store.managed_profiles(server_id)
        managed = {fingerprint: profile["state"] for fingerprint, profile in managed_profiles.items()}
        expected = set(managed)
        connected = 0
        for peer in observed.get("live_peers") or []:
            profile = managed_profiles.get(str(peer.get("fingerprint") or ""))
            handshake = peer.get("latest_handshake")
            if not profile or not isinstance(handshake, int) or handshake <= 0:
                continue
            if self.store.mark_profile_connected(
                profile["id"], datetime.fromtimestamp(handshake, UTC)
            ):
                connected += 1
        # Unknown peers are legacy/unmanaged and are report-only by policy; never remove them here.
        # A peer or client the site revoked is different: back on the host (a restore from an older copy),
        # it gives a removed person their access again, so the host is not in order.
        revoked_present = sorted(self.store.revoked_fingerprints(server_id) & (actual | disk))
        xray: dict = {}
        if observed.get("xray_checked") is True:
            present = set(observed.get("xray_credential_refs") or [])
            known = self.store.device_xray_references(server_id)
            xray = {"xray_removed_present": sorted(ref for ref in present if known.get(ref) == "removed"),
                    "xray_missing": sorted(ref for ref, state in known.items() if state == "active" and ref not in present),
                    "xray_unmanaged": sorted(present - set(known))}
        return {"server_id": server_id, "managed": len(expected), "observed": len(actual),
                "missing_managed": sorted(expected - (actual & disk)), "unmanaged": sorted((actual | disk) - expected),
                "missing_live": sorted(expected - actual), "missing_disk": sorted(expected - disk),
                "disk_live_drift": sorted(actual ^ disk), "revoked_present": revoked_present, **xray,
                "connected_updated": connected, "inventory": inventory,
                "ok": (expected <= (actual & disk) and actual == disk and not revoked_present
                       and not xray.get("xray_removed_present") and not xray.get("xray_missing"))}

    def reconcile_all(self) -> dict:
        checked = failed = connected_updated = 0
        for server in self.config.get("servers", []):
            access = server.get("access") or {}
            if server.get("enabled", True) is False or access.get("issuance_enabled") is not True:
                continue
            try:
                result = self.reconcile(server_id=server["id"])
                checked += 1
                failed += int(not result["ok"])
                connected_updated += result["connected_updated"]
            except Exception:
                failed += 1
        return {"checked": checked, "failed": failed, "connected_updated": connected_updated}

    def process_lifecycle_jobs(self) -> dict:
        """Revoke every live AWG profile of members whose access ended.

        Each profile is revoked on its own: an unreachable server or one failing
        profile must not leave the member's other devices working.  Reality
        credentials are durable by design and have no revoke path, so they are
        skipped instead of blocking AWG.  The job stays open, with a pause that
        grows to 60 minutes, while any AWG profile of the member is still live.
        A member who is back in the group stops the job before the next device.
        """
        processed = failed = 0
        for job in self.store.due_lifecycle_jobs():
            errors = []
            for profile in self.store.member_profiles(job["member_id"]):
                if profile["profile_kind"] != "awg" or profile["state"] in {"revoked", "failed"}:
                    continue
                # A return cancels this job; a later leave gets its own job and its own grace.
                if not self.store.lifecycle_job_running(job["id"]) or not self.store.revocation_due(job["member_id"]):
                    break
                try:
                    self.revoke(member_id=job["member_id"], profile_id=profile["id"],
                                idempotency_key=f"lifecycle:{job['id']}:{profile['id']}")
                except Exception as error:
                    errors.append(error.code.upper() if isinstance(error, ProfileServiceError)
                                  else type(error).__name__)
            if not self.store.lifecycle_job_running(job["id"]):
                continue
            # Per-device Xray clients end together with the AWG peers.
            from vpnpulse.xray_issuing import XrayIssuer
            xray = XrayIssuer(self)
            if self.store.revocation_due(job["member_id"]) and xray.live_count(job["member_id"]):
                errors.extend(xray.remove_member(job["member_id"]))
            if not self.store.revocation_due(job["member_id"]):
                self.store.cancel_lifecycle_job(job["id"])
            elif errors or self.store.live_awg_profile_count(job["member_id"]) or xray.live_count(job["member_id"]):
                self.store.finish_lifecycle_job(job["id"], error=(errors or ["PROFILES_REMAINING"])[0])
                failed += 1
            else:
                self.store.finish_lifecycle_job(job["id"])
                processed += 1
        return {"processed": processed, "failed": failed}

    def preprovision_missing_active_members(self, *, limit_per_server: int = 20) -> dict:
        """Converge new active group members to one durable profile per Reality server."""
        access = self.config.get("access") or {}
        if not self.preprovisioning_enabled() or access.get("preprovision_new_members_enabled") is not True:
            return {"processed": 0, "failed": 0}
        processed = failed = 0
        for server_id, server in (self.deployment.get("servers") or {}).items():
            if server.get("profile_mode") != "preprovisioned_reality":
                continue
            for member_id in self.store.members_missing_profile(server_id, limit=limit_per_server):
                try:
                    self.preprovision_reality(
                        member_id=member_id, server_id=server_id,
                        idempotency_key=f"auto:{server_id}:{member_id}")
                    processed += 1
                except ProfileServiceError:
                    failed += 1
        return {"processed": processed, "failed": failed}

    def cleanup_orphan_profiles(self, *, limit: int = 20) -> dict:
        """Revoke profiles whose secret config was lost before Telegram delivery.

        A private key is generated only in the WebView and is never stored. Once that WebView is
        gone there is nothing useful to resend, so deterministic revoke + a fresh issue is the only
        safe recovery path.
        """
        access = self.config.get("access") or {}
        age = int(access.get("orphan_profile_ttl_minutes", 30))
        cleaned = failed = 0
        for profile in self.store.orphan_profiles_due(older_than_minutes=age, limit=limit):
            try:
                self.revoke(member_id=profile["member_id"], profile_id=profile["id"],
                            idempotency_key=f"orphan-cleanup:{profile['id']}")
                cleaned += 1
            except Exception:
                failed += 1
        return {"cleaned": cleaned, "failed": failed}


class SshProvisioner:
    """Calls only the provisioner's forced command; server details come from root-owned deployment JSON."""

    _ALIAS = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

    def __init__(self, deployment: dict, *, timeout_seconds: int = 20) -> None:
        self.deployment = deployment
        self.timeout_seconds = timeout_seconds

    def issue(self, *, server_id: str, public_key: str, address: str, idempotency_key: str) -> dict:
        remote, server = self._call(server_id, {"operation": "issue", "public_key": public_key,
                                               "allowed_ip": address, "idempotency_key": idempotency_key,
                                               "dry_run": False})
        psk = remote.get("preshared_key")
        if not isinstance(psk, str) or not psk:
            raise RuntimeError("provisioner omitted one-time secret")
        return {"address": address, "preshared_key": psk,
                "server_public_key": server["server_public_key"], "endpoint": server["endpoint"],
                "dns": list(server.get("dns") or []), "extra": dict(server.get("profile") or {})}

    def revoke(self, *, server_id: str, public_key: str, idempotency_key: str) -> dict:
        remote, _ = self._call(server_id, {"operation": "revoke", "public_key": public_key,
                                           "idempotency_key": idempotency_key, "dry_run": False})
        return remote

    def inspect(self, *, server_id: str) -> dict:
        remote, _ = self._call(server_id, {"operation": "inspect"})
        return remote

    def issue_reality(self, *, server_id: str, client_id: str, label: str,
                      idempotency_key: str) -> dict:
        remote, _ = self._call(server_id, {"operation": "reality_issue", "client_id": client_id,
                                           "label": label, "idempotency_key": idempotency_key,
                                           "dry_run": False})
        return remote

    def xray_add(self, *, server_id: str, client_id: str, label: str, idempotency_key: str) -> dict:
        remote, _ = self._call(server_id, {"operation": "xray_add", "client_id": client_id, "label": label,
                                           "idempotency_key": idempotency_key, "dry_run": False})
        return remote

    def xray_remove(self, *, server_id: str, label: str, idempotency_key: str) -> dict:
        remote, _ = self._call(server_id, {"operation": "xray_remove", "label": label,
                                           "idempotency_key": idempotency_key, "dry_run": False})
        return remote

    def _call(self, server_id: str, request: dict) -> tuple[dict, dict]:
        server = (self.deployment.get("servers") or {}).get(server_id) or {}
        alias = server.get("ssh_alias")
        if not isinstance(alias, str) or not self._ALIAS.fullmatch(alias):
            raise ValueError("invalid provisioner ssh alias")
        try:
            result = subprocess.run(
                ["ssh", "-T", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={self.timeout_seconds}",
                 alias, "vpn-pulse-provisioner"],
                input=json.dumps(request, separators=(",", ":")), text=True, capture_output=True,
                timeout=self.timeout_seconds + 5, check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise TimeoutError("provisioner timeout") from error
        if result.returncode != 0:
            raise RuntimeError("provisioner rejected request")
        try:
            remote = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise RuntimeError("invalid provisioner response") from error
        if remote.get("ok") is not True or remote.get("dry_run") is True:
            raise RuntimeError("provisioner did not apply request")
        if remote.get("backup_cleanup") == "failed":
            log.warning("provisioner on %s could not remove old backups", server_id)
        return remote, server
