"""Per-device VLESS clients (XHTTP and Reality) beside the device's AWG peer.

One UUID per device serves both inbounds. It is a credential, so it exists only in the encrypted
artifact store and on the VPN host; the database keeps a one-way reference and a neutral label.
Links are built on request from the deployment file, so new server parameters need no new client.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import uuid
from urllib.parse import quote, urlencode

from vpnpulse.artifact_store import ArtifactIdentity, ArtifactStoreError
from vpnpulse.profile_service import ProfileServiceError
from vpnpulse.storage.store import _iso

HOST = re.compile(r"^[A-Za-z0-9.-]{1,253}$")
TOKEN = re.compile(r"^[A-Za-z0-9._~-]{1,128}$")
PATH = re.compile(r"^/[A-Za-z0-9._~-]{1,128}/$")
B64URL = re.compile(r"^[A-Za-z0-9_-]{43}$")
SHORT_ID = re.compile(r"^(?:[0-9a-f]{2}){1,8}$")
LIVE = ("applying", "active", "removing")


def _port(value):
    if not isinstance(value, int) or not 1 <= value <= 65535:
        raise ValueError
    return value


def xray_settings(server: dict) -> dict:
    """Validate the `xray` block of one server in the deployment file."""
    block = server.get("xray")
    try:
        host = block["host"]
        xhttp, reality = block["xhttp"], block["reality"]
        if not HOST.fullmatch(host):
            raise ValueError
        result = {
            "host": host,
            "xhttp": {"port": _port(xhttp["port"]), "path": xhttp["path"], "mode": xhttp.get("mode", "stream-up"),
                      "sni": xhttp.get("sni", host), "alpn": xhttp.get("alpn", "h2"),
                      "fp": xhttp.get("fingerprint", "chrome")},
            "reality": {"port": _port(reality["port"]), "sni": reality.get("server_name", host),
                        "pbk": reality["public_key"], "sid": reality["short_id"],
                        "flow": reality.get("flow", "xtls-rprx-vision-udp443"),
                        "fp": reality.get("fingerprint", "chrome")},
        }
        if not PATH.fullmatch(result["xhttp"]["path"]) or not B64URL.fullmatch(result["reality"]["pbk"]) \
                or not SHORT_ID.fullmatch(result["reality"]["sid"]):
            raise ValueError
        for section in ("xhttp", "reality"):
            for key, value in result[section].items():
                if key not in {"port", "path"} and not (isinstance(value, str) and TOKEN.fullmatch(value)):
                    raise ValueError
        if not HOST.fullmatch(result["xhttp"]["sni"]) or not HOST.fullmatch(result["reality"]["sni"]):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ProfileServiceError("invalid_config_xray") from None
    return result


def links(client_id: str, settings: dict, name: str) -> dict:
    """vless:// links for both transports; the fragment is only the name shown in the client."""
    host, x, r = settings["host"], settings["xhttp"], settings["reality"]
    xhttp = urlencode({"encryption": "none", "security": "tls", "sni": x["sni"], "fp": x["fp"], "alpn": x["alpn"],
                       "type": "xhttp", "path": x["path"], "mode": x["mode"]}, quote_via=quote)
    reality = urlencode({"encryption": "none", "flow": r["flow"], "security": "reality", "sni": r["sni"],
                         "fp": r["fp"], "pbk": r["pbk"], "sid": r["sid"], "type": "tcp"}, quote_via=quote)
    label = quote(name, safe="")
    return {"xhttp": f"vless://{client_id}@{host}:{x['port']}?{xhttp}#{label}%20XHTTP",
            "reality": f"vless://{client_id}@{host}:{r['port']}?{reality}#{label}%20Reality"}


class XrayIssuer:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.db = service.store.db

    def available(self, server_id: str) -> bool:
        server = (self.service.deployment.get("servers") or {}).get(server_id) or {}
        return bool(server.get("xray")) and self.service.artifact_store is not None \
            and hasattr(self.service.provisioner, "xray_add")

    def _row(self, device: str, server_id: str):
        return self.db.execute(
            "SELECT id,member_id,label,state,storage_key,sha256,size_bytes FROM device_xray "
            "WHERE device_id=? AND server_id=? AND state<>'removed'", (device, server_id)).fetchone()

    def state(self, device: str, server_id: str) -> str | None:
        row = self._row(device, server_id)
        return row[3] if row else None

    def issue(self, member: str, device: str, server_id: str) -> str:
        """Create (or return) the device's live client. Raises ProfileServiceError."""
        if not self.available(server_id):
            raise ProfileServiceError("xray_unavailable")
        settings = (self.service.deployment.get("servers") or {})[server_id]
        xray_settings(settings)  # refuse before any change when the deployment is wrong
        with self.service.device_lock(device):
            if not self.db.execute("SELECT 1 FROM devices WHERE id=? AND member_id=? AND revoked_at IS NULL",
                                   (device, member)).fetchone():
                raise ProfileServiceError("not_found")
            row = self._row(device, server_id)
            if row and row[3] == "active":
                return "active"
            if row:  # an earlier attempt did not finish: clean it up first, then start over
                if not self._remove(row[0], server_id):
                    raise ProfileServiceError("xray_unavailable")
            record, client = str(uuid.uuid4()), str(uuid.uuid4())
            label = "d-" + secrets.token_hex(5)
            try:
                blob = self.service.artifact_store.put(
                    ArtifactIdentity(record, member, server_id, 1, "xray"), client.encode(),
                    storage_key=hashlib.sha256(f"xray:{record}".encode()).hexdigest()[:32] + ".bin")
            except (ArtifactStoreError, OSError):
                raise ProfileServiceError("xray_unavailable") from None
            now = _iso(self.store.now())
            with self.db:
                self.db.execute(
                    "INSERT INTO device_xray(id,device_id,member_id,server_id,label,credential_ref,storage_key,"
                    "sha256,size_bytes,state,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,'applying',?,?)",
                    (record, device, member, server_id, label, hashlib.sha256(client.encode()).hexdigest()[:12],
                     blob["storage_key"], blob["sha256"], blob["size_bytes"], now, now))
            try:
                self.service.provisioner.xray_add(server_id=server_id, client_id=client, label=label,
                                                  idempotency_key=f"xray-add:{record}")
            except Exception:
                self._remove(record, server_id)
                raise ProfileServiceError("xray_unavailable") from None
            self._set(record, "active", only_from="applying")
            # The device may have been removed, or the member banned and the whole leave pass done,
            # while the call ran: nothing else would remove this client afterwards.
            if (self.db.execute("SELECT revoked_at FROM devices WHERE id=?", (device,)).fetchone()[0]
                    or self.store.revocation_due(member)):
                self._remove(record, server_id)
                raise ProfileServiceError("not_found")
            return "active"

    def links(self, member: str, device: str, server_id: str, name: str) -> dict:
        row = self.db.execute(
            "SELECT x.id,x.storage_key,x.sha256,x.size_bytes FROM device_xray x JOIN devices d ON d.id=x.device_id "
            "WHERE x.device_id=? AND x.member_id=? AND x.server_id=? AND x.state='active' AND d.revoked_at IS NULL",
            (device, member, server_id)).fetchone()
        if not row:
            raise ProfileServiceError("not_found")
        settings = xray_settings((self.service.deployment.get("servers") or {}).get(server_id) or {})
        client = self.service.artifact_store.read(row[1], ArtifactIdentity(row[0], member, server_id, 1, "xray"),
                                                  sha256=row[2], size_bytes=row[3]).decode()
        return links(str(uuid.UUID(client)), settings, name)

    def feed_token(self, member: str, device: str, server_id: str) -> str:
        """The device's subscription token, created on first use. Raises ProfileServiceError."""
        with self.service.device_lock(device):
            row = self.db.execute(
                "SELECT x.id,x.feed_storage_key,x.feed_sha256,x.feed_size_bytes FROM device_xray x "
                "JOIN devices d ON d.id=x.device_id WHERE x.device_id=? AND x.member_id=? AND x.server_id=? "
                "AND x.state='active' AND d.revoked_at IS NULL", (device, member, server_id)).fetchone()
            if not row:
                raise ProfileServiceError("not_found")
            record, key, digest, size = row
            identity = ArtifactIdentity(record, member, server_id, 1, "feed")
            store = self.service.artifact_store
            if key:
                return store.read(key, identity, sha256=digest, size_bytes=size).decode()
            token = secrets.token_urlsafe(32)
            blob = store.put(identity, token.encode(),
                             storage_key=hashlib.sha256(f"feed:{record}".encode()).hexdigest()[:32] + ".bin")
            with self.db:
                self.db.execute("UPDATE device_xray SET feed_hash=?,feed_storage_key=?,feed_sha256=?,feed_size_bytes=?,"
                                "updated_at=? WHERE id=? AND feed_hash IS NULL",
                                (hashlib.sha256(token.encode()).hexdigest(), blob["storage_key"], blob["sha256"],
                                 blob["size_bytes"], _iso(self.store.now()), record))
            return token

    def feed(self, token: str, eligible) -> tuple[bool, list[str]]:
        """(known, links) for a subscription token. A removed device or a member without access gets
        an empty list, so a client that refreshes drops the servers instead of keeping them."""
        row = self.db.execute(
            "SELECT x.id,x.member_id,x.device_id,x.server_id,x.state,d.revoked_at,d.name FROM device_xray x "
            "JOIN devices d ON d.id=x.device_id WHERE x.feed_hash=?", (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
        if not row:
            return False, []
        record, member, device, server_id, state, revoked, name = row
        if state != "active" or revoked or not eligible(member):
            return True, []
        try:
            pair = self.links(member, device, server_id, name)
        except (ProfileServiceError, ArtifactStoreError, OSError, ValueError):
            return True, []
        return True, [pair["xhttp"], pair["reality"]]

    def settle_device(self, device: str) -> None:
        """Remove the clients of a removed device and finish interrupted work."""
        with self.service.device_lock(device):
            rows = self.db.execute(
                "SELECT x.id,x.server_id,x.state,d.revoked_at FROM device_xray x JOIN devices d ON d.id=x.device_id "
                "WHERE x.device_id=? AND x.state IN ('applying','active','removing')", (device,)).fetchall()
            for record, server_id, state, revoked in rows:
                if revoked or state != "active":
                    self._remove(record, server_id)

    def remove_member(self, member: str) -> list[str]:
        """Remove every live client of a member whose access ended; returns error codes."""
        errors = []
        devices = self.db.execute("SELECT DISTINCT device_id FROM device_xray WHERE member_id=? AND state IN "
                                  "('applying','active','removing')", (member,)).fetchall()
        for (device,) in devices:
            with self.service.device_lock(device):
                for record, server_id in self.db.execute(
                        "SELECT id,server_id FROM device_xray WHERE device_id=? AND state IN "
                        "('applying','active','removing')", (device,)).fetchall():
                    if not self._remove(record, server_id):
                        errors.append("XRAY_REMOVAL_PENDING")
        return errors

    def live_count(self, member: str) -> int:
        return self.db.execute("SELECT count(*) FROM device_xray WHERE member_id=? AND state IN "
                               "('applying','active','removing')", (member,)).fetchone()[0]

    def pending_devices(self) -> list[str]:
        return [row[0] for row in self.db.execute(
            "SELECT DISTINCT x.device_id FROM device_xray x JOIN devices d ON d.id=x.device_id "
            "WHERE x.state IN ('applying','removing') OR (x.state='active' AND d.revoked_at IS NOT NULL)").fetchall()]

    def _set(self, record: str, state: str, *, only_from: str | None = None) -> None:
        with self.db:
            self.db.execute(f"UPDATE device_xray SET state=?,updated_at=? WHERE id=?"
                            f"{' AND state=?' if only_from else ''}",
                            (state, _iso(self.store.now()), record, *((only_from,) if only_from else ())))

    def _remove(self, record: str, server_id: str) -> bool:
        """Take the client off the host, then forget it. False leaves it for the next pass."""
        row = self.db.execute("SELECT label,storage_key,state FROM device_xray WHERE id=?", (record,)).fetchone()
        if not row or row[2] == "removed":
            return True
        label, key, _ = row
        self._set(record, "removing")
        try:
            # The label is enough: removal never needs the credential, even from a damaged file.
            self.service.provisioner.xray_remove(server_id=server_id, label=label,
                                                 idempotency_key=f"xray-remove:{record}")
        except Exception:
            return False
        self._set(record, "removed")
        feed_key = self.db.execute("SELECT feed_storage_key FROM device_xray WHERE id=?", (record,)).fetchone()[0]
        for blob in filter(None, (key, feed_key)):
            try:
                self.service.artifact_store.delete(blob)
            except ArtifactStoreError:
                pass
        return True
