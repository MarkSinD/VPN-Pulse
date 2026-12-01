"""Durable, device-scoped issuance. Only the encrypted attachment contains client secrets."""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import re
import sqlite3
import threading
import uuid
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

from vpnpulse.access_policy import issuance_decision
from vpnpulse.artifact_store import ArtifactCorruptError, ArtifactIdentity, ArtifactStoreError
from vpnpulse.browser_access import BrowserAccess
from vpnpulse.profile_service import ProfileServiceError, rebuilt_storage_key

# Rebuilding a file for new server parameters is local and fast; one at a time in this process
# keeps two concurrent downloads from producing two versions.
_REBUILD = threading.Lock()


FIELDS = ("MTU", "Jc", "Jmin", "Jmax", "S1", "S2", "S3", "S4", "H1", "H2", "H3", "H4",
          "HeaderProtectionKey", "ContentPaddingAddition")


def scalar(value, field):
    if not isinstance(value, (str, int)) or not re.fullmatch(r"[A-Za-z0-9+./:=_-]{1,256}", str(value)):
        raise ProfileServiceError("invalid_config_" + field)
    return str(value)


def key32(value, field):
    try:
        if len(base64.b64decode(value, validate=True)) == 32:
            return value
    except (TypeError, ValueError):
        pass
    raise ProfileServiceError("invalid_" + field)


def settings(server):
    extra = server.get("profile") or {}
    if not isinstance(extra, dict):
        raise ProfileServiceError("invalid_config_profile")
    interface = {k: scalar(extra.get(k), k) for k in FIELDS}
    public = key32(server.get("server_public_key"), "server_public_key")
    try:
        endpoint = server["endpoint"]
        location = urlsplit("//" + endpoint)
        if not re.fullmatch(r"(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:]+\]):[0-9]+", endpoint) or not location.port:
            raise ValueError
        dns = server["dns"]
        if not isinstance(dns, list) or not dns:
            raise ValueError
        interface["DNS"] = ", ".join(str(ipaddress.ip_address(x)) for x in dns)
        allowed = extra["allowed_ips"]
        routes = allowed.split(",") if isinstance(allowed, str) else allowed
        if not routes:
            raise ValueError
        networks = [ipaddress.ip_network(x.strip()) for x in routes]
        routes = ", ".join(str(network) for network in networks)
        keepalive = int(extra["persistent_keepalive"])
        if not 0 <= keepalive <= 65535:
            raise ValueError
        pool = server["addresses"]
        if not isinstance(pool, list) or not pool:
            raise ValueError
        for address in pool:
            if ipaddress.IPv4Interface(address).network.prefixlen != 32:
                raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ProfileServiceError("invalid_endpoint_dns_routes_or_pool") from None
    # IPv6 always goes into the tunnel, otherwise it bypasses the VPN on dual-stack networks.
    # The client address only captures IPv6; the server keeps one IPv4 per peer and drops IPv6.
    if not {ipaddress.ip_network("0.0.0.0/0"), ipaddress.ip_network("::/0")} <= set(networks):
        raise ProfileServiceError("invalid_config_allowed_ips")
    try:
        prefix = ipaddress.IPv6Network(server["ula_prefix"])
        if prefix.prefixlen > 96 or not prefix.subnet_of(ipaddress.IPv6Network("fc00::/7")):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise ProfileServiceError("invalid_config_ula_prefix") from None
    return interface, {"PublicKey": public, "Endpoint": endpoint, "AllowedIPs": routes,
                       "PersistentKeepalive": str(keepalive)}, prefix, scalar(server.get("endpoint_revision"), "endpoint_revision")


def render(private, address, psk, interface, peer, prefix):
    ip = int(ipaddress.IPv4Interface(address).ip)
    address += ", " + str(ipaddress.IPv6Address(int(prefix.network_address) | ip)) + "/128"
    sections = (("Interface", {"PrivateKey": private, "Address": address, **interface}),
                ("Peer", {**peer, "PresharedKey": key32(psk, "preshared_key")}))
    return "\n\n".join("\n".join([f"[{title}]", *(f"{k} = {v}" for k, v in values.items())])
                       for title, values in sections).encode() + b"\n"


class BrowserIssuer:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        # One API process. Remote changes take the lock of their device only (service.device_lock),
        # so maintenance never compensates an in-flight call and no other request waits for SSH.

    def operation(self, member, operation):
        row = self.store.db.execute(
            """SELECT o.id,o.state,p.id,p.device_id,p.server_id FROM profile_operations o
               JOIN vpn_profiles p ON p.id=o.profile_id WHERE o.id=? AND p.member_id=?
               AND p.device_id IS NOT NULL""", (operation, member)).fetchone()
        if not row:
            raise ProfileServiceError("not_found")
        return dict(zip(("operation_id", "state", "profile_id", "device_id", "server_id"), row))

    def issue(self, member, device, server_id, idem):
        # Only the member's own device gets a lock entry; random ids never reach the lock map.
        if not self.store.db.execute("SELECT 1 FROM devices WHERE id=? AND member_id=?", (device, member)).fetchone():
            raise ProfileServiceError("not_found")
        with self.service.device_lock(device):
            cfg = self.service.config
            decision = issuance_decision(cfg, server_id)
            server_cfg = next((s for s in cfg.get("servers", []) if s["id"] == server_id), {})
            if not decision.allowed or (server_cfg.get("access") or {}).get("issuance_admin_only"):
                raise ProfileServiceError("issuance_disabled")
            if self.service.is_preprovisioned_reality(server_id) or self.service.artifact_store is None:
                raise ProfileServiceError("artifact_unavailable")
            if not self.store.db.execute("SELECT id FROM devices WHERE id=? AND member_id=? AND revoked_at IS NULL",
                                         (device, member)).fetchone():
                raise ProfileServiceError("not_found")
            server = self.service.deployment.get("servers", {}).get(server_id, {})
            interface, peer, prefix, revision = settings(server)
            if not BrowserAccess(self.store, server_id).bind_request(member, device, idem, "issue"):
                raise ProfileServiceError("idempotency_key_conflict")
            secret = X25519PrivateKey.generate()
            public = base64.b64encode(secret.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()
            try:
                reservation = self.store.reserve_profile(member, server_id, public, server["addresses"],
                                                         idempotency_key=idem, device_id=device)
            except ValueError as error:
                raise ProfileServiceError(str(error).replace(" ", "_")) from None
            op, profile = reservation["operation_id"], reservation["profile_id"]
            if reservation["replayed"]:
                if not op:
                    raise ProfileServiceError("device_already_has_profile")
                return self.operation(member, op)
            self.store.set_profile_operation(op, "applying")
            try:
                result = self.service.provisioner.issue(server_id=server_id, public_key=public,
                                                        address=reservation["address"], idempotency_key=idem)
                private = base64.b64encode(secret.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())).decode()
                content = render(private, reservation["address"], result["preshared_key"], interface, peer, prefix)
                identity = ArtifactIdentity(profile, member, server_id, 1, revision)
                blob = self.service.artifact_store.put(identity, content, storage_key=uuid.UUID(profile).hex + ".bin")
                artifact = self.store.add_profile_artifact(profile, version=1, endpoint_revision=revision,
                    filename=f"key-{profile[:8]}.conf", media_type="application/octet-stream", **blob)
                if not self.store.mark_profile_artifact_ready(artifact, op):
                    raise ProfileServiceError("artifact_unavailable")
            except Exception:
                self._remove(op, profile, server_id, public, "issue")
            return self.operation(member, op)

    def current_file(self, member, profile):
        """The device's ready file, rebuilt first if the server's endpoint_revision changed.

        A rebuild keeps the private key, PSK and address and takes the new server parameters, so
        the peer on the VPN server stays as it is and the server is not contacted. The old version
        stays ready until the new one is committed. Raises ArtifactCorruptError for a damaged or
        inconsistent old file, ArtifactStoreError or OSError for a temporary storage problem and
        ProfileServiceError for an invalid server configuration.
        """
        record = self.store.current_profile_artifact(profile, member_id=member)
        if not record or not self._stale(record):
            return record
        with _REBUILD:
            record = self.store.current_profile_artifact(profile, member_id=member)
            if not record or not self._stale(record):
                return record
            server = self.service.deployment.get("servers", {}).get(record["server_id"], {})
            interface, peer, prefix, revision = settings(server)
            store = self.service.artifact_store
            old = store.read(record["storage_key"], ArtifactIdentity(
                profile, member, record["server_id"], record["version"], record["endpoint_revision"]),
                sha256=record["sha256"], size_bytes=record["size_bytes"])
            private, address, psk = self._client_secrets(old, profile)
            content = render(private, address, psk, interface, peer, prefix)
            version = self.store.next_profile_artifact_version(profile)
            key = rebuilt_storage_key(profile, version)
            store.delete(key)  # leftovers of an interrupted rebuild of this version
            blob = store.put(ArtifactIdentity(profile, member, record["server_id"], version, revision),
                             content, storage_key=key)
            artifact = None
            try:
                artifact = self.store.add_profile_artifact(
                    profile, version=version, endpoint_revision=revision, filename=record["filename"],
                    media_type=record["media_type"], **blob)
                published = self.store.publish_rebuilt_artifact(artifact, record["id"])
            except BaseException:
                self._discard(artifact, key)
                raise
            if not published:  # revoked meanwhile
                self._discard(artifact, key)
            return self.store.current_profile_artifact(profile, member_id=member)

    def refresh_member_files(self, member):
        """Rebuild stale files before the device list is shown; failures surface on download."""
        rows = self.store.db.execute(
            """SELECT p.id,p.server_id,a.endpoint_revision FROM vpn_profiles p
               JOIN devices d ON d.id=p.device_id JOIN profile_artifacts a ON a.profile_id=p.id
               WHERE p.member_id=? AND d.revoked_at IS NULL AND a.state='ready'
               AND p.state IN ('applied','delivered','connected')""", (member,)).fetchall()
        for profile, server, revision in rows:
            if revision != self._revision(server):
                try:
                    self.current_file(member, profile)
                except (ArtifactStoreError, ProfileServiceError, OSError, sqlite3.Error):
                    pass  # the list still shows; the download reports the problem

    def _revision(self, server_id):
        # Same text as settings() stores, so a revision such as 0 is not stale forever.
        value = (self.service.deployment.get("servers", {}).get(server_id) or {}).get("endpoint_revision")
        return "" if value is None else str(value)

    def _stale(self, record):
        return record["endpoint_revision"] != self._revision(record["server_id"])

    def _client_secrets(self, content, profile):
        """Read back the client key, PSK and IPv4 address and check them against the registry."""
        try:
            values = dict(line.split(" = ", 1) for line in content.decode("utf-8").splitlines() if " = " in line)
            private, psk = values["PrivateKey"].strip(), values["PresharedKey"].strip()
            address = values["Address"].split(",")[0].strip()
            key = X25519PrivateKey.from_private_bytes(base64.b64decode(private, validate=True))
            public = base64.b64encode(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()
            row = self.store.db.execute("SELECT public_key,address FROM vpn_profiles WHERE id=?", (profile,)).fetchone()
            if not row or (public, address) != (row[0], row[1]) or len(base64.b64decode(psk, validate=True)) != 32:
                raise ValueError("file does not match its profile")
        except (KeyError, ValueError, UnicodeError) as error:
            raise ArtifactCorruptError("artifact does not match its profile") from error
        return private, address, psk

    def _discard(self, artifact, key):
        if artifact:
            self.store.discard_artifact(artifact)
        try:
            self.service.artifact_store.delete(key)
        except ArtifactStoreError:
            pass

    def _keep_or_finish(self, op, profile, server, public):
        """The member came back while a lifecycle removal was unconfirmed.

        A peer still present in both the file and the interface is kept with its profile and file.
        A peer already gone, or present in only one place, is removed for good; that device then
        needs a new file. Without a clear inspection nothing changes until the next pass.
        """
        try:
            observed = self.service.provisioner.inspect(server_id=server)
        except Exception:
            return
        disk, live = observed.get("fingerprints"), observed.get("live_fingerprints")
        if observed.get("live_checked") is not True or not isinstance(disk, list) or not isinstance(live, list):
            return
        fingerprint = hashlib.sha256(public.encode()).hexdigest()[:12]
        if fingerprint in disk and fingerprint in live:
            self.store.keep_profile_after_cancelled_revoke(op, profile)
        else:
            self._remove(op, profile, server, public, "revoke")

    def _remove(self, op, profile, server, public, action):
        self.store.set_profile_operation(op, "needs_review", error_code="REMOVAL_PENDING")
        try:
            untouched = self.service.remove_device_peer(server, public, "remove-" + op, profile)
        except Exception:
            return False
        hours = self.service.config.get("access", {}).get("address_quarantine_hours", 24)
        if action == "issue":
            # A failed attempt the helper never applied (changed: false, absent from file and
            # interface) returns its address at once; every other outcome keeps the quarantine.
            self.store.fail_profile_issue(op, error_code="ISSUE_FAILED", quarantine_hours=0 if untouched else hours)
        else:
            self.store.release_profile(profile, quarantine_hours=hours)
            self.store.set_profile_operation(op, "completed")
        return True

    def recover(self):
        """Finish unfinished operations and removals, one device at a time."""
        devices = self.store.db.execute(
            """SELECT p.device_id FROM profile_operations o JOIN vpn_profiles p ON p.id=o.profile_id
               WHERE p.device_id IS NOT NULL AND o.state IN ('reserved','applying','needs_review')
               UNION SELECT p.device_id FROM vpn_profiles p JOIN devices d ON d.id=p.device_id
               WHERE d.revoked_at IS NOT NULL AND p.state IN ('applied','connected','delivered','revoking')"""
        ).fetchall()
        from vpnpulse.xray_issuing import XrayIssuer
        for device in sorted({row[0] for row in devices} | set(XrayIssuer(self.service).pending_devices())):
            self.settle(device)

    def settle(self, device):
        """Bring one device's peer in line with the database; only this device waits."""
        with self.service.device_lock(device):
            # Re-read under the lock: an issue that held it may have finished meanwhile.
            rows = self.store.db.execute(
                """SELECT o.id,p.id,p.server_id,p.public_key,o.operation,o.idempotency_key,p.member_id,
                          d.revoked_at FROM profile_operations o JOIN vpn_profiles p ON p.id=o.profile_id
                   JOIN devices d ON d.id=p.device_id WHERE p.device_id=?
                   AND o.state IN ('reserved','applying','needs_review')""", (device,)).fetchall()
            for op, profile, server, public, operation, key, member, revoked in rows:
                # The member is back, or left again and a new grace is running: the new job decides.
                banned = self.store.db.execute("SELECT 1 FROM members WHERE id=? AND membership_state='banned'",
                                               (member,)).fetchone()
                if (operation == "revoke" and key.startswith("lifecycle:") and revoked is None and not banned
                        and (not self.store.revocation_due(member) or self.store.revoke_in_grace(member))):
                    self._keep_or_finish(op, profile, server, public)
                else:
                    self._remove(op, profile, server, public, operation)
            rows = self.store.db.execute(
                """SELECT p.member_id,p.id,p.server_id,p.public_key FROM vpn_profiles p
                   JOIN devices d ON d.id=p.device_id WHERE d.id=? AND d.revoked_at IS NOT NULL
                   AND p.state IN ('applied','connected','delivered','revoking')""", (device,)).fetchall()
            for member, profile, server, public in rows:
                reservation = self.store.reserve_profile_revoke(member, profile, idempotency_key="device-" + profile)
                if reservation["operation_id"]:
                    self._remove(reservation["operation_id"], profile, server, public, "revoke")
            from vpnpulse.xray_issuing import XrayIssuer
            XrayIssuer(self.service).settle_device(device)
