"""SqliteStore — everything the API writes, in the database (no in-memory state in the app).

- web sessions: `web_sessions` keyed by the SHA-256 of the cookie token; the Telegram user id is
  stored only as a peppered hash
- enrollment codes: `probe_enrollments` keyed by the SHA-256 of the one-time code (10 minutes,
  single use)
- probes: `probes` with the SHA-256 of the bearer token and a short prefix for support
- reports: `probe_reports` (idempotent by report_id) turned into `observations` per target
  server, which the read model and the evaluator consume
- administrator note: `admin_notes` (active / replaced / deleted)
- product analytics: `product_events` through SqliteAnalyticsRepository
- audit: `audit_entries` for every administrator action
- retention: `sweep()` deletes what the configuration says has expired

Secrets never touch the database in clear text; tokens are returned once to the caller.
"""
from __future__ import annotations

import hashlib
import hmac
import base64
import json
import ipaddress
import secrets
import sqlite3
import unicodedata
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography.fernet import Fernet

from vpnpulse.analytics import SqliteAnalyticsRepository
from vpnpulse.auth import Identity, Session

PROTOCOL_OF_TYPE = {"awg-host": "amneziawg", "awg-docker": "amneziawg", "hiddify": "xray_reality"}
SOURCE_OF_PROBE = {"pc": "pc", "android": "mobile", "abroad": "abroad", "watchdog": "collector"}
SCOPE_OF_PROBE = {"pc": "country", "android": "country", "abroad": "abroad", "watchdog": "all"}
FULL_TEST_CHECKS = {"handshake", "https"}
PROBE_CHECKS = {"pc": ["control_internet", "handshake", "https"], "android": ["dns", "tcp"], "abroad": ["handshake"], "watchdog": []}


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z") if value else None


def _dt(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _sha(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


def _peer_record_id(server_id: str, peer_id: str) -> str:
    return hashlib.sha256(f"{server_id}:{peer_id}".encode()).hexdigest()[:32]


def _directory_text(*values: object) -> str:
    """Stable, locale-neutral search key shared by writes and directory queries."""
    parts = []
    for value in values:
        if value is None:
            continue
        normalized = unicodedata.normalize("NFKC", str(value)).casefold().replace("@", " ")
        parts.extend(normalized.split())
    return " ".join(parts)


def _address_sort_key(allowed_ips: list[str]) -> str:
    if not allowed_ips:
        return "9:"
    try:
        address = ipaddress.ip_interface(str(allowed_ips[0])).ip
        width = 8 if address.version == 4 else 32
        return f"{address.version}:{int(address):0{width}x}"
    except ValueError:
        return "9:" + _directory_text(allowed_ips[0])


def _unique_conflict(error: sqlite3.IntegrityError, *columns: str) -> bool:
    """True only for the expected UNIQUE collision; never hide FK/CHECK corruption."""
    message = str(error).lower()
    return "unique constraint failed" in message and all(column.lower() in message for column in columns)


def sync_servers(connection: sqlite3.Connection, config: dict, now: datetime | None = None) -> None:
    """Mirror config servers/protocols into the tables that reference them (config stays the source of truth).

    Idempotent; a server that left the configuration is disabled, never deleted — its history stays.
    """
    now = now or datetime.now(UTC)
    configured = {s["id"] for s in config.get("servers", [])}
    with connection:
        for order, s in enumerate(config.get("servers", [])):
            connection.execute(
                """
                INSERT INTO servers(id, public_id, type, enabled, display_order, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET type=excluded.type, enabled=excluded.enabled, display_order=excluded.display_order, updated_at=excluded.updated_at
                """,
                (s["id"], s["id"], s["type"], 1 if s.get("enabled", True) else 0, order + 1, _iso(now), _iso(now)),
            )
            kind = PROTOCOL_OF_TYPE.get(s["type"], "amneziawg")
            connection.execute(
                """
                INSERT INTO protocols(id, server_id, kind, label_key, enabled, coverage_state, created_at, updated_at) VALUES (?, ?, ?, ?, 1, 'complete', ?, ?)
                ON CONFLICT(id) DO UPDATE SET enabled=1, updated_at=excluded.updated_at
                """,
                (f"{s['id']}:{kind}", s["id"], kind, f"server.protocol.{kind}", _iso(now), _iso(now)),
            )
        for (server_id,) in connection.execute("SELECT id FROM servers WHERE enabled = 1").fetchall():
            if server_id not in configured:
                connection.execute("UPDATE servers SET enabled = 0, updated_at = ? WHERE id = ?", (_iso(now), server_id))


class SqliteStore:
    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        analytics_schema: Path,
        config: dict | None = None,
        pepper: str = "",
        identity_key: str | bytes | None = None,
        now: Callable[[], datetime] | None = None,
        session_minutes: int = 30,
        enrollment_minutes: int = 10,
    ) -> None:
        self.db = connection
        self.config = config or {}
        self.pepper = pepper
        raw_identity_key = identity_key.encode() if isinstance(identity_key, str) else identity_key
        self.identity_cipher = Fernet(base64.urlsafe_b64encode(hashlib.sha256(raw_identity_key).digest())) if raw_identity_key else None
        self.now = now or (lambda: datetime.now(UTC))
        self.session_ttl = timedelta(minutes=session_minutes)
        self.enrollment_ttl = timedelta(minutes=enrollment_minutes)
        retention = self.config.get("retention") or {}
        self.retention = {
            "observations_days": retention.get("observations_days", 7),
            "events_days": retention.get("events_days", 180),
            "analytics_raw_days": retention.get("analytics_raw_days", 30),
            "audit_days": retention.get("audit_days", 365),
        }
        monitoring = self.config.get("monitoring") or {}
        self.freshness = timedelta(seconds=monitoring.get("freshness_seconds", 180))
        self.analytics = SqliteAnalyticsRepository(analytics_schema, connection, retention_days=self.retention["analytics_raw_days"])
        if (self.config.get("access") or {}).get("member_registry_enabled") is True:
            self._backfill_support_ids()
        self._backfill_directory_keys()

    # ---------- sessions ----------
    @staticmethod
    def _cipher(key: str | bytes) -> Fernet:
        raw = key.encode() if isinstance(key, str) else key
        return Fernet(base64.urlsafe_b64encode(hashlib.sha256(raw).digest()))

    def _member_hash(self, telegram_user_id: int) -> bytes:
        return hmac.new(self.pepper.encode(), str(telegram_user_id).encode(), hashlib.sha256).digest()

    @staticmethod
    def _support_id_candidate(member_id: str, length: int) -> str:
        digest = hashlib.sha256(("vpn-pulse-support:" + member_id).encode()).digest()
        return base64.b32encode(digest).decode().rstrip("=")[:length]

    def _ensure_support_id(self, member_id: str) -> str:
        existing = self.db.execute("SELECT support_id FROM members WHERE id=?", (member_id,)).fetchone()
        if existing and existing[0]:
            self._refresh_member_directory_keys(member_id)
            return existing[0]
        for length in range(6, 13):
            candidate = self._support_id_candidate(member_id, length)
            try:
                changed = self.db.execute(
                    "UPDATE members SET support_id=? WHERE id=? AND support_id IS NULL", (candidate, member_id)
                ).rowcount
            except sqlite3.IntegrityError as error:
                if _unique_conflict(error, "members.support_id"):
                    continue
                raise
            if changed or self.db.execute("SELECT support_id FROM members WHERE id=?", (member_id,)).fetchone()[0]:
                support_id = self.db.execute("SELECT support_id FROM members WHERE id=?", (member_id,)).fetchone()[0]
                self._refresh_member_directory_keys(member_id)
                return support_id
        raise RuntimeError("support id collision")

    def _refresh_member_directory_keys(self, member_id: str) -> None:
        try:
            row = self.db.execute(
                "SELECT display_name,username,support_id FROM members WHERE id=?", (member_id,)
            ).fetchone()
            if not row:
                return
            name_key = _directory_text(row[0] or row[1] or row[2] or member_id)
            search_key = _directory_text(row[0], row[1], row[2], member_id)
            self.db.execute(
                "UPDATE members SET search_text_norm=?,name_sort_key=? WHERE id=? "
                "AND (search_text_norm<>? OR name_sort_key<>?)",
                (search_key, name_key, member_id, search_key, name_key),
            )
        except sqlite3.OperationalError as error:
            if "search_text_norm" not in str(error) and "name_sort_key" not in str(error):
                raise

    def _backfill_directory_keys(self) -> None:
        """Populate additive schema-12 sort/search keys after migration or upgrade."""
        try:
            with self.db:
                for (member_id,) in self.db.execute("SELECT id FROM members").fetchall():
                    self._refresh_member_directory_keys(member_id)
                for peer_id, fingerprint, label, allowed_json in self.db.execute(
                    "SELECT id,fingerprint,client_label,allowed_ips_json FROM vpn_peer_inventory"
                ).fetchall():
                    allowed = json.loads(allowed_json or "[]")
                    search_key = _directory_text(fingerprint, label, *allowed)
                    address_key = _address_sort_key(allowed)
                    self.db.execute(
                        "UPDATE vpn_peer_inventory SET search_text_norm=?,address_sort_key=? WHERE id=? "
                        "AND (search_text_norm<>? OR address_sort_key<>?)",
                        (search_key, address_key, peer_id, search_key, address_key),
                    )
        except sqlite3.OperationalError as error:
            if "search_text_norm" not in str(error) and "address_sort_key" not in str(error):
                raise

    def _backfill_support_ids(self) -> None:
        try:
            with self.db:
                for (member_id,) in self.db.execute("SELECT id FROM members WHERE support_id IS NULL").fetchall():
                    self._ensure_support_id(member_id)
        except sqlite3.OperationalError as error:
            # A caller constructing the store before migrations remains a clear migration error elsewhere.
            if "support_id" not in str(error):
                raise

    def upsert_member(self, identity: Identity, now: datetime | None = None, *, source: str = "session") -> str:
        if self.identity_cipher is None:
            raise RuntimeError("member registry requires a separate identity encryption key")
        now = now or self.now()
        lookup = self._member_hash(identity.telegram_user_id)
        ciphertext = self.identity_cipher.encrypt(str(identity.telegram_user_id).encode())
        with self.db:
            # Read and write in one immediate transaction: a ban written by the bot meanwhile wins.
            if not self.db.in_transaction:
                self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT id, membership_state FROM members WHERE telegram_user_hash = ?", (lookup,)).fetchone()
            member_id = row[0] if row else str(uuid.uuid4())
            previous = row[1] if row else None
            if row and source == "session" and self.explicitly_removed(member_id):
                self._touch_member(member_id, identity, now)
                return member_id
            self.db.execute(
                """
                INSERT INTO members(id, telegram_id_ciphertext, telegram_user_hash, display_name, username,
                                    membership_state, first_seen_at, last_seen_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?)
                ON CONFLICT(telegram_user_hash) DO UPDATE SET
                  telegram_id_ciphertext=excluded.telegram_id_ciphertext,
                  display_name=COALESCE(excluded.display_name, members.display_name),
                  username=COALESCE(excluded.username, members.username),
                  membership_state='active', last_seen_at=excluded.last_seen_at, updated_at=excluded.updated_at
                """,
                (member_id, ciphertext, lookup, identity.display_name, identity.username, _iso(now), _iso(now), _iso(now)),
            )
            if previous != "active":
                self.db.execute(
                    "INSERT INTO membership_events VALUES (?, ?, ?, ?, 'active', NULL, ?, ?)",
                    (str(uuid.uuid4()), member_id, source, previous, _iso(now), _iso(now)),
                )
            self.db.execute("UPDATE access_lifecycle_jobs SET state='cancelled',updated_at=? WHERE member_id=? AND state IN ('pending','failed','running')",
                            (_iso(now), member_id))
            self._ensure_support_id(member_id)
        return member_id

    def record_membership(
        self,
        identity: Identity,
        state: str,
        *,
        source: str,
        external_event_id: str | None = None,
        now: datetime | None = None,
        expected_state: str | None = None,
    ) -> str:
        """Apply an idempotent membership event and return the member id.

        This is the single rule set for bot events, fresh Telegram answers seen by the browser site
        (``source="chat_member"``), owner imports and Mini App logins: leaving denies access at once
        and schedules revocation after ``leave_grace_hours``; a ban revokes at once and ends the
        member's sessions. An owner import always records a return. A Mini App login (``session``)
        may rest on a cached or outage-time Telegram answer, so it never undoes an explicit leave or
        ban; only a bot event, a fresh Telegram answer or the owner can.

        The API and the bot may write at the same time, so the read and the write share one
        immediate transaction. ``expected_state`` (the browser site) applies the answer only if the
        state is still the one seen before Telegram was asked: a ban recorded meanwhile wins. An
        explicit join or leave older than the newest explicit event (a delayed bot update) is kept in
        the journal but does not change the state or the revoke jobs. A ban is always applied: its
        Telegram date may precede a site observation made while Telegram was being asked, and a later
        unban reaches the bot after it in the same ordered update stream.
        """
        if state not in {"active", "left", "banned", "unknown"}:
            raise ValueError("invalid membership state")
        if source not in {"session", "chat_member", "admin_import"}:
            raise ValueError("invalid membership source")
        if self.identity_cipher is None:
            raise RuntimeError("member registry requires a separate identity encryption key")
        now = now or self.now()
        lookup = self._member_hash(identity.telegram_user_id)
        ciphertext = self.identity_cipher.encrypt(str(identity.telegram_user_id).encode())
        explicit = source in self.EXPLICIT_MEMBERSHIP_SOURCES
        with self.db:
            if not self.db.in_transaction:
                self.db.execute("BEGIN IMMEDIATE")
            if external_event_id:
                existing = self.db.execute("SELECT member_id FROM membership_events WHERE external_event_id = ?", (external_event_id,)).fetchone()
                if existing:
                    return existing[0]
            row = self.db.execute("SELECT id, membership_state FROM members WHERE telegram_user_hash = ?", (lookup,)).fetchone()
            member_id = row[0] if row else str(uuid.uuid4())
            previous = row[1] if row else None
            if expected_state is not None and previous != expected_state:
                return member_id  # changed while Telegram was asked; the newer record stands
            last = self._last_explicit_event(member_id) if row else None
            if row and source == "session" and state == "active" and last and last[0] in {"left", "banned"}:
                self._touch_member(member_id, identity, now)
                return member_id
            if row and explicit and last and state != "banned" and now < _dt(last[1]):
                # A delayed event: journal it, keep the newer explicit state and its jobs.
                self.db.execute(
                    "INSERT INTO membership_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (str(uuid.uuid4()), member_id, source, previous, state, external_event_id, _iso(now), _iso(self.now())),
                )
                self._touch_member(member_id, identity, now)
                return member_id
            # Eligibility reads the latest explicit event, so an explicit observation that differs from
            # it is recorded even when the stored state already matches.
            explicit_change = explicit and (last[0] if last else None) != state
            self.db.execute(
                """
                INSERT INTO members(id, telegram_id_ciphertext, telegram_user_hash, display_name, username,
                                    membership_state, first_seen_at, last_seen_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(telegram_user_hash) DO UPDATE SET
                  telegram_id_ciphertext=excluded.telegram_id_ciphertext,
                  display_name=COALESCE(excluded.display_name, members.display_name),
                  username=COALESCE(excluded.username, members.username),
                  membership_state=excluded.membership_state,
                  last_seen_at=excluded.last_seen_at, updated_at=excluded.updated_at
                """,
                (member_id, ciphertext, lookup, identity.display_name, identity.username,
                 state, _iso(now), _iso(now), _iso(now)),
            )
            if previous != state or external_event_id or source == "admin_import" or explicit_change:
                self.db.execute(
                    "INSERT INTO membership_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (str(uuid.uuid4()), member_id, source, previous, state, external_event_id, _iso(now), _iso(now)),
                )
            if state == "active":
                self.db.execute("UPDATE access_lifecycle_jobs SET state='cancelled',updated_at=? WHERE member_id=? AND state IN ('pending','failed','running')",
                                (_iso(now), member_id))
            elif state in {"left", "banned"} and (previous != state or external_event_id or explicit_change):
                grace = 0 if state == "banned" else int((self.config.get("access") or {}).get("leave_grace_hours", 24))
                self._open_revoke_job(member_id, due=now + timedelta(hours=grace), now=now)
                if state == "banned":
                    self.db.execute("UPDATE web_sessions SET revoked_at=? WHERE member_id=? AND revoked_at IS NULL",
                                    (_iso(now), member_id))
            self._ensure_support_id(member_id)
        return member_id

    EXPLICIT_MEMBERSHIP_SOURCES = ("admin_import", "chat_member")

    def _last_explicit_event(self, member_id: str) -> tuple[str, str] | None:
        row = self.db.execute(
            """SELECT new_state,occurred_at FROM membership_events WHERE member_id=?
               AND source IN ('admin_import','chat_member') ORDER BY occurred_at DESC,rowid DESC LIMIT 1""",
            (member_id,),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def last_explicit_membership(self, member_id: str) -> str | None:
        last = self._last_explicit_event(member_id)
        return last[0] if last else None

    def explicitly_removed(self, member_id: str) -> bool:
        return self.last_explicit_membership(member_id) in {"left", "banned"}

    def _touch_member(self, member_id: str, identity: Identity, now: datetime) -> None:
        """Refresh names and the last-seen time; the caller owns the transaction."""
        self.db.execute(
            "UPDATE members SET display_name=COALESCE(?,display_name),username=COALESCE(?,username),"
            "last_seen_at=MAX(last_seen_at,?),updated_at=? WHERE id=?",
            (identity.display_name, identity.username, _iso(now), _iso(now), member_id),
        )

    def _open_revoke_job(self, member_id: str, *, due: datetime, now: datetime) -> None:
        """Keep exactly one open revoke job; a ban moves an already waiting job to now.

        A repeated ban must never be lost: when a job is already open (pending, retrying or
        running) it is reused, and an interrupted running job is picked up again by
        ``due_lifecycle_jobs`` after ``LIFECYCLE_STALE_MINUTES``.
        """
        row = self.db.execute(
            "SELECT id FROM access_lifecycle_jobs WHERE member_id=? AND kind='revoke_all' "
            "AND state IN ('pending','running','failed') ORDER BY created_at DESC LIMIT 1", (member_id,),
        ).fetchone()
        if row is None:
            self.db.execute(
                "INSERT OR IGNORE INTO access_lifecycle_jobs(id,member_id,kind,due_at,state,created_at,updated_at) VALUES (?,?,'revoke_all',?,'pending',?,?)",
                (str(uuid.uuid4()), member_id, _iso(due), _iso(now), _iso(now)),
            )
        else:
            self.db.execute(
                "UPDATE access_lifecycle_jobs SET due_at=?,updated_at=? WHERE id=? AND state IN ('pending','failed') AND due_at>?",
                (_iso(due), _iso(now), row[0], _iso(due)),
            )

    def record_bot_contact(
        self, identity: Identity, *, state: str = "ready", source: str = "bot_start",
        now: datetime | None = None,
    ) -> str:
        """Record the private messaging channel without changing group membership."""
        if state not in {"unknown", "ready", "blocked"}:
            raise ValueError("invalid bot contact state")
        if source not in {"unknown", "bot_start", "write_access", "delivery_success", "delivery_failure", "admin_import"}:
            raise ValueError("invalid bot contact source")
        if self.identity_cipher is None:
            raise RuntimeError("member registry requires a separate identity encryption key")
        now = now or self.now()
        lookup = self._member_hash(identity.telegram_user_id)
        row = self.db.execute("SELECT id FROM members WHERE telegram_user_hash=?", (lookup,)).fetchone()
        member_id = row[0] if row else str(uuid.uuid4())
        ciphertext = self.identity_cipher.encrypt(str(identity.telegram_user_id).encode())
        with self.db:
            self.db.execute(
                """INSERT INTO members(id,telegram_id_ciphertext,telegram_user_hash,display_name,username,
                       membership_state,first_seen_at,last_seen_at,updated_at)
                   VALUES (?,?,?,?,?,'unknown',?,?,?)
                   ON CONFLICT(telegram_user_hash) DO UPDATE SET
                     telegram_id_ciphertext=excluded.telegram_id_ciphertext,
                     display_name=COALESCE(excluded.display_name,members.display_name),
                     username=COALESCE(excluded.username,members.username),
                     last_seen_at=excluded.last_seen_at,updated_at=excluded.updated_at""",
                (member_id, ciphertext, lookup, identity.display_name, identity.username,
                 _iso(now), _iso(now), _iso(now)),
            )
            self._ensure_support_id(member_id)
            self.db.execute(
                """INSERT INTO member_channels(member_id,bot_state,source,checked_at,updated_at)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(member_id) DO UPDATE SET bot_state=excluded.bot_state,
                     source=excluded.source,checked_at=excluded.checked_at,updated_at=excluded.updated_at""",
                (member_id, state, source, _iso(now), _iso(now)),
            )
        return member_id

    def set_bot_contact_state(
        self, member_id: str, state: str, *, source: str, now: datetime | None = None,
    ) -> None:
        if state not in {"unknown", "ready", "blocked"}:
            raise ValueError("invalid bot contact state")
        now = now or self.now()
        with self.db:
            self.db.execute(
                """INSERT INTO member_channels(member_id,bot_state,source,checked_at,updated_at)
                   VALUES (?,?,?,?,?) ON CONFLICT(member_id) DO UPDATE SET
                     bot_state=excluded.bot_state,source=excluded.source,
                     checked_at=excluded.checked_at,updated_at=excluded.updated_at""",
                (member_id, state, source, _iso(now), _iso(now)),
            )

    def bot_contact(self, member_id: str) -> dict:
        row = self.db.execute(
            "SELECT bot_state,source,checked_at FROM member_channels WHERE member_id=?", (member_id,)
        ).fetchone()
        return {"state": row[0], "source": row[1], "checked_at": row[2]} if row else {
            "state": "unknown", "source": "unknown", "checked_at": None,
        }

    def telegram_id_for_member(self, member_id: str) -> int | None:
        if self.identity_cipher is None:
            return None
        row = self.db.execute("SELECT telegram_id_ciphertext FROM members WHERE id = ?", (member_id,)).fetchone()
        return int(self.identity_cipher.decrypt(row[0]).decode()) if row else None

    def rotate_identity_key(self, new_key: str | bytes) -> int:
        if self.identity_cipher is None:
            raise RuntimeError("member registry requires the current identity encryption key")
        replacement = self._cipher(new_key)
        rows = self.db.execute("SELECT id, telegram_id_ciphertext FROM members").fetchall()
        with self.db:
            for member_id, ciphertext in rows:
                plaintext = self.identity_cipher.decrypt(ciphertext)
                self.db.execute("UPDATE members SET telegram_id_ciphertext = ? WHERE id = ?", (replacement.encrypt(plaintext), member_id))
        self.identity_cipher = replacement
        return len(rows)

    def create_session(self, identity: Identity, now: datetime | None = None) -> Session:
        now = now or self.now()
        token = secrets.token_urlsafe(32)
        expires = now + self.session_ttl
        member_id = identity.member_id
        if (self.config.get("access") or {}).get("member_registry_enabled") is True:
            member_id = self.upsert_member(identity, now)
            identity = Identity(identity.telegram_user_id, identity.role, member_id, identity.display_name, identity.username)
            self.grant_membership_access(member_id, now=now)
        with self.db:
            self.db.execute(
                "INSERT INTO web_sessions(id_hash, role, telegram_user_hash, created_at, expires_at, last_membership_check_at, revoked_at, member_id) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)",
                (_sha(token), identity.role, self._member_hash(identity.telegram_user_id), _iso(now), _iso(expires), _iso(now), member_id),
            )
        return Session(token, identity, expires)

    def grant_membership_access(self, member_id: str, *, now: datetime | None = None) -> list[dict]:
        """Idempotently grant every self-service server when group membership is the policy."""
        access = self.config.get("access") or {}
        if access.get("auto_grant_members") is not True or access.get("grants_enabled") is not True:
            return []
        grants = []
        for server in self.config.get("servers", []):
            server_access = server.get("access") or {}
            if (server.get("enabled", True) is False or server.get("ru_connectivity") == "unavailable"
                    or server_access.get("issuance_enabled") is not True or server_access.get("maintenance") is True):
                continue
            previous = self.db.execute("SELECT state FROM access_grants WHERE member_id=? AND server_id=? "
                                       "ORDER BY created_at DESC,rowid DESC LIMIT 1", (member_id, server["id"])).fetchone()
            if previous and previous[0] in {"revoked", "expired"}:
                continue
            grants.append(self.grant_access(member_id, server["id"], actor="telegram_group_membership",
                                            reason="telegram_group_membership", now=now))
        return grants

    def get_session(self, token: str | None, now: datetime | None = None) -> Session | None:
        if not token:
            return None
        now = now or self.now()
        row = self.db.execute("SELECT role, expires_at, revoked_at, member_id FROM web_sessions WHERE id_hash = ? AND auth_method='telegram'", (_sha(token),)).fetchone()
        if row is None or row[2] is not None:
            return None
        expires = _dt(row[1])
        if expires is None or expires <= now:
            return None
        # the Telegram id is stored only as a hash; the session carries the role, which is all routes need
        return Session(token, Identity(0, row[0], row[3]), expires)

    def revoke_session(self, token: str | None, now: datetime | None = None) -> None:
        if not token:
            return
        with self.db:
            self.db.execute("UPDATE web_sessions SET revoked_at = ? WHERE id_hash = ? AND revoked_at IS NULL", (_iso(now or self.now()), _sha(token)))

    # ---------- member access ----------
    def request_access(self, member_id: str, now: datetime | None = None) -> dict:
        now = now or self.now()
        existing = self.db.execute(
            "SELECT id, state, created_at FROM access_requests WHERE member_id = ? AND state = 'pending'", (member_id,)
        ).fetchone()
        if existing:
            return {"id": existing[0], "state": existing[1], "created_at": existing[2]}
        request_id = str(uuid.uuid4())
        with self.db:
            self.db.execute(
                "INSERT INTO access_requests(id, member_id, state, message, created_at) VALUES (?, ?, 'pending', NULL, ?)",
                (request_id, member_id, _iso(now)),
            )
        return {"id": request_id, "state": "pending", "created_at": _iso(now)}

    def grant_access(
        self, member_id: str, server_id: str, *, actor: str, reason: str,
        valid_until: datetime | None = None, now: datetime | None = None,
    ) -> dict:
        now = now or self.now()
        if valid_until is not None and valid_until <= now:
            raise ValueError("grant expiry must be in the future")
        existing = self.db.execute(
            "SELECT id, state, valid_until FROM access_grants WHERE member_id = ? AND server_id = ? AND state IN ('active','suspended')",
            (member_id, server_id),
        ).fetchone()
        if existing:
            if existing[1] == "active":
                # A previous manual request must not stay pending after membership auto-grant
                # confirms that access is already active.
                with self.db:
                    self.db.execute(
                        "UPDATE access_requests SET state='approved', decided_at=?, decided_by_hash=? "
                        "WHERE member_id=? AND state='pending'",
                        (_iso(now), _sha(f"{self.pepper}:{actor}"), member_id),
                    )
            return {"id": existing[0], "state": existing[1], "valid_until": existing[2]}
        grant_id = str(uuid.uuid4())
        try:
            with self.db:
                self.db.execute(
                    """INSERT INTO access_grants(id, member_id, server_id, state, reason, valid_until,
                       granted_by_hash, created_at, updated_at, revoked_at)
                       VALUES (?, ?, ?, 'active', ?, ?, ?, ?, ?, NULL)""",
                    (grant_id, member_id, server_id, reason[:240], _iso(valid_until), _sha(f"{self.pepper}:{actor}"), _iso(now), _iso(now)),
                )
                self.db.execute(
                    "UPDATE access_requests SET state='approved', decided_at=?, decided_by_hash=? WHERE member_id=? AND state='pending'",
                    (_iso(now), _sha(f"{self.pepper}:{actor}"), member_id),
                )
        except sqlite3.IntegrityError as error:
            # Two session requests can auto-grant the same new member at the same time.
            # The partial unique index is the final arbiter; return the winner idempotently.
            if not _unique_conflict(error, "access_grants.member_id", "access_grants.server_id"):
                raise
            existing = self.db.execute(
                "SELECT id,state,valid_until FROM access_grants WHERE member_id=? AND server_id=? "
                "AND state IN ('active','suspended')", (member_id, server_id),
            ).fetchone()
            if not existing:
                raise
            return {"id": existing[0], "state": existing[1], "valid_until": existing[2]}
        return {"id": grant_id, "state": "active", "valid_until": _iso(valid_until)}

    def set_grant_state(self, grant_id: str, state: str, *, now: datetime | None = None) -> bool:
        if state not in {"active", "suspended", "revoked"}:
            raise ValueError("invalid grant state")
        now = now or self.now()
        with self.db:
            changed = self.db.execute(
                "UPDATE access_grants SET state=?, updated_at=?, revoked_at=? WHERE id=? AND state != 'expired'",
                (state, _iso(now), _iso(now) if state == "revoked" else None, grant_id),
            ).rowcount
        return changed == 1

    def grant_context(self, grant_id: str) -> dict | None:
        row = self.db.execute("SELECT member_id,server_id,state FROM access_grants WHERE id=?", (grant_id,)).fetchone()
        return {"member_id": row[0], "server_id": row[1], "state": row[2]} if row else None

    def member_access(self, member_id: str, now: datetime | None = None) -> list[dict]:
        now = now or self.now()
        with self.db:
            self.db.execute(
                "UPDATE access_grants SET state='expired', updated_at=? WHERE member_id=? AND state='active' AND valid_until IS NOT NULL AND valid_until <= ?",
                (_iso(now), member_id, _iso(now)),
            )
        return [
            {"id": row[0], "server_id": row[1], "state": row[2], "valid_until": row[3], "reason": row[4]}
            for row in self.db.execute(
                "SELECT id, server_id, state, valid_until, reason FROM access_grants WHERE member_id=? ORDER BY server_id", (member_id,)
            ).fetchall()
        ]

    def pending_access_request(self, member_id: str) -> dict | None:
        row = self.db.execute(
            "SELECT id,state,created_at FROM access_requests WHERE member_id=? AND state='pending' ORDER BY created_at DESC LIMIT 1",
            (member_id,),
        ).fetchone()
        return {"id": row[0], "state": row[1], "created_at": row[2]} if row else None

    def member_label(self, member_id: str) -> dict | None:
        row = self.db.execute(
            "SELECT display_name,username,support_id FROM members WHERE id=?", (member_id,)
        ).fetchone()
        return {"display_name": row[0], "username": row[1], "support_id": row[2]} if row else None

    def deny_access_request(self, request_id: str, *, actor: str, now: datetime | None = None) -> bool:
        now = now or self.now()
        with self.db:
            changed = self.db.execute(
                "UPDATE access_requests SET state='denied',decided_at=?,decided_by_hash=? WHERE id=? AND state='pending'",
                (_iso(now), _sha(f"{self.pepper}:{actor}"), request_id),
            ).rowcount
        return changed == 1

    def member_coverage(self) -> dict:
        rows = dict(self.db.execute("SELECT membership_state, count(*) FROM members GROUP BY membership_state").fetchall())
        known = sum(rows.values())
        snapshot = self.db.execute(
            "SELECT group_member_count,checked_at FROM registry_coverage_snapshots WHERE id=1"
        ).fetchone()
        return {"known": known, "active": rows.get("active", 0), "left": rows.get("left", 0),
                "banned": rows.get("banned", 0), "unknown": rows.get("unknown", 0),
                "known_total": known, "known_active": rows.get("active", 0),
                "known_stale": rows.get("left", 0) + rows.get("banned", 0) + rows.get("unknown", 0),
                "group_member_count_estimate": snapshot[0] if snapshot else None,
                "group_count_checked_at": snapshot[1] if snapshot else None}

    def record_member_coverage_snapshot(self, group_member_count: int, *, now: datetime | None = None) -> None:
        now = now or self.now()
        with self.db:
            self.db.execute(
                """INSERT INTO registry_coverage_snapshots(id,group_member_count,checked_at) VALUES (1,?,?)
                   ON CONFLICT(id) DO UPDATE SET group_member_count=excluded.group_member_count,
                     checked_at=excluded.checked_at""",
                (max(0, int(group_member_count)), _iso(now)),
            )

    def list_members(self) -> list[dict]:
        items = [
            {"id": row[0], "support_id": row[1], "display_name": row[2], "username": row[3],
             "membership_state": row[4], "first_seen_at": row[5], "last_seen_at": row[6],
             "bot_contact": {"state": "unknown", "source": "unknown", "checked_at": None},
             "grants": [], "profiles": [], "access_request": None}
            for row in self.db.execute(
                "SELECT id,support_id,display_name,username,membership_state,first_seen_at,last_seen_at "
                "FROM members ORDER BY COALESCE(display_name,username,id)"
            ).fetchall()
        ]
        by_id = {item["id"]: item for item in items}
        for row in self.db.execute(
            "SELECT id,member_id,server_id,state,valid_until,reason FROM access_grants ORDER BY server_id"
        ).fetchall():
            if row[1] in by_id:
                by_id[row[1]]["grants"].append({"id": row[0], "server_id": row[2], "state": row[3],
                                                 "valid_until": row[4], "reason": row[5]})
        for row in self.db.execute(
            "SELECT id,member_id,server_id,address,state,created_at,first_handshake_at,delivery_state,connection_state,delivery_updated_at,profile_kind FROM vpn_profiles "
            "WHERE state NOT IN ('revoked','failed') ORDER BY created_at DESC"
        ).fetchall():
            if row[1] in by_id:
                artifact = self.current_profile_artifact(row[0]) if row[10] == "reality" else None
                by_id[row[1]]["profiles"].append({"id": row[0], "server_id": row[2], "address": row[3],
                                                   "state": row[4], "created_at": row[5],
                                                   "first_handshake_at": row[6], "delivery_state": row[7],
                                                   "connection_state": row[8], "delivery_updated_at": row[9],
                                                   "profile_kind": row[10],
                                                   "artifact_state": "ready" if artifact else "none",
                                                   "artifact_version": artifact["version"] if artifact else None,
                                                   "artifact_updated_at": artifact["updated_at"] if artifact else None,
                                                   "recovery_action": ("none" if artifact else self._recovery_action(row[4], row[7], row[8]))})
        for row in self.db.execute(
            "SELECT member_id,bot_state,source,checked_at FROM member_channels"
        ).fetchall():
            if row[0] in by_id:
                by_id[row[0]]["bot_contact"] = {"state": row[1], "source": row[2], "checked_at": row[3]}
        for row in self.db.execute(
            "SELECT member_id,id,state,created_at FROM access_requests WHERE state='pending' ORDER BY created_at"
        ).fetchall():
            if row[0] in by_id:
                by_id[row[0]]["access_request"] = {"id": row[1], "state": row[2], "created_at": row[3]}
        return items

    # ---------- administrator peer inventory ----------
    def sync_peer_inventory(self, server_id: str, observed: dict, *, now: datetime | None = None) -> dict:
        """Mirror a safe provisioner inspection and record reset-safe traffic deltas.

        Missing peers are retained for investigation. Unknown peers are never revoked here.
        """
        now = now or self.now()
        persistent = {str(p.get("peer_id")): dict(p) for p in observed.get("persistent_peers") or []
                      if p.get("peer_id")}
        live = {str(p.get("peer_id")): dict(p) for p in observed.get("live_peers") or []
                if p.get("peer_id")}
        # Older provisioners expose only a short fingerprint. Keep reconciliation compatible,
        # but do not invent a durable identity suitable for manual linking.
        if not persistent and not live:
            for short in observed.get("fingerprints") or []:
                persistent[f"legacy-short:{short}"] = {"fingerprint": short, "allowed_ips": []}
            for peer in observed.get("live_peers") or []:
                short = str(peer.get("fingerprint") or "")
                if short:
                    live[f"legacy-short:{short}"] = dict(peer)
        seen = set(persistent) | set(live)
        profiles: dict[str, tuple] = {}
        for row in self.db.execute(
            "SELECT id,member_id,public_key,state FROM vpn_profiles WHERE server_id=? AND state NOT IN ('revoked','failed')",
            (server_id,),
        ).fetchall():
            profiles[hashlib.sha256(row[2].encode()).hexdigest()] = row
        inserted = updated = resets = samples = 0
        with self.db:
            for identifier in sorted(seen):
                base, current = persistent.get(identifier, {}), live.get(identifier, {})
                fingerprint_short = str(current.get("fingerprint") or base.get("fingerprint") or identifier[-12:])[:64]
                allowed_ips = current.get("allowed_ips") or base.get("allowed_ips") or []
                allowed_ips = [str(value)[:128] for value in allowed_ips if value]
                profile = profiles.get(identifier)
                source = "managed" if profile else "legacy"
                record_id = _peer_record_id(server_id, identifier)
                before = self.db.execute(
                    "SELECT rx_bytes,tx_bytes,counter_epoch FROM vpn_peer_inventory WHERE id=?", (record_id,)
                ).fetchone()
                handshake = current.get("latest_handshake")
                handshake_at = (_iso(datetime.fromtimestamp(handshake, UTC))
                                if isinstance(handshake, int) and handshake > 0 else None)
                rx = current.get("rx_bytes") if isinstance(current.get("rx_bytes"), int) else None
                tx = current.get("tx_bytes") if isinstance(current.get("tx_bytes"), int) else None
                epoch = int(before[2]) if before else 0
                rx_delta = tx_delta = 0
                reset = 0
                if rx is not None and tx is not None and before and before[0] is not None and before[1] is not None:
                    if rx >= before[0] and tx >= before[1]:
                        rx_delta, tx_delta = rx - before[0], tx - before[1]
                    else:
                        epoch += 1
                        reset = 1
                        resets += 1
                        # The current counters belong to the new interface epoch.
                        rx_delta, tx_delta = rx, tx
                self.db.execute(
                    """INSERT INTO vpn_peer_inventory(
                         id,server_id,peer_id,fingerprint,allowed_ips_json,client_label,source,state,
                         profile_id,first_seen_at,last_seen_at,missing_since,latest_handshake_at,
                         rx_bytes,tx_bytes,counter_epoch,search_text_norm,address_sort_key)
                       VALUES (?,?,?,?,?,?,?,'present',?,?,?,NULL,?,?,?,?,?,?)
                       ON CONFLICT(server_id,peer_id) DO UPDATE SET
                         fingerprint=excluded.fingerprint,allowed_ips_json=excluded.allowed_ips_json,
                         client_label=COALESCE(excluded.client_label,vpn_peer_inventory.client_label),
                         source=excluded.source,state='present',profile_id=excluded.profile_id,
                         last_seen_at=excluded.last_seen_at,missing_since=NULL,
                         latest_handshake_at=COALESCE(excluded.latest_handshake_at,vpn_peer_inventory.latest_handshake_at),
                         rx_bytes=COALESCE(excluded.rx_bytes,vpn_peer_inventory.rx_bytes),
                         tx_bytes=COALESCE(excluded.tx_bytes,vpn_peer_inventory.tx_bytes),
                         counter_epoch=excluded.counter_epoch,
                         search_text_norm=excluded.search_text_norm,address_sort_key=excluded.address_sort_key""",
                    (record_id, server_id, identifier, fingerprint_short,
                     json.dumps(allowed_ips, separators=(",", ":")), base.get("client_label"), source,
                     profile[0] if profile else None, _iso(now), _iso(now), handshake_at, rx, tx, epoch,
                     _directory_text(fingerprint_short, base.get("client_label"), *allowed_ips),
                     _address_sort_key(allowed_ips)),
                )
                inserted += 0 if before else 1
                updated += 1 if before else 0
                if rx is not None and tx is not None:
                    cursor = self.db.execute(
                        "INSERT OR IGNORE INTO vpn_peer_usage_samples VALUES (?,?,?,?,?,?,?)",
                        (record_id, _iso(now), rx, tx, rx_delta, tx_delta, epoch),
                    )
                    if cursor.rowcount:
                        samples += 1
                        self.db.execute(
                            """INSERT INTO vpn_peer_usage_daily(peer_record_id,day,rx_bytes,tx_bytes,samples,reset_count)
                               VALUES (?,?,?,?,1,?)
                               ON CONFLICT(peer_record_id,day) DO UPDATE SET
                                 rx_bytes=rx_bytes+excluded.rx_bytes,tx_bytes=tx_bytes+excluded.tx_bytes,
                                 samples=samples+1,reset_count=reset_count+excluded.reset_count""",
                            (record_id, now.astimezone(UTC).date().isoformat(), rx_delta, tx_delta, reset),
                        )
                if profile:
                    active = self.db.execute(
                        "SELECT id,member_id,method FROM vpn_peer_assignments WHERE peer_record_id=? AND unassigned_at IS NULL",
                        (record_id,),
                    ).fetchone()
                    if not active or active[1] != profile[1] or active[2] != "managed":
                        self.db.execute(
                            "UPDATE vpn_peer_assignments SET unassigned_at=? WHERE peer_record_id=? AND unassigned_at IS NULL",
                            (_iso(now), record_id),
                        )
                        self.db.execute(
                            "INSERT INTO vpn_peer_assignments VALUES (?,?,?,?,?,?,?,NULL)",
                            (str(uuid.uuid4()), record_id, profile[1], "primary", "managed", None, _iso(now)),
                        )
            if seen:
                placeholders = ",".join("?" for _ in seen)
                self.db.execute(
                    f"""UPDATE vpn_peer_inventory SET state='missing',missing_since=COALESCE(missing_since,?)
                        WHERE server_id=? AND state='present' AND peer_id NOT IN ({placeholders})""",
                    (_iso(now), server_id, *sorted(seen)),
                )
            else:
                self.db.execute(
                    "UPDATE vpn_peer_inventory SET state='missing',missing_since=COALESCE(missing_since,?) WHERE server_id=? AND state='present'",
                    (_iso(now), server_id),
                )
        return {"seen": len(seen), "inserted": inserted, "updated": updated,
                "samples": samples, "counter_resets": resets}

    def list_peer_inventory(self, *, query: str | None = None, state: str | None = None,
                            server_id: str | None = None, assignment: str | None = None,
                            limit: int = 100, offset: int = 0, now: datetime | None = None) -> dict:
        now = now or self.now()
        since = (now.astimezone(UTC).date() - timedelta(days=29)).isoformat()
        rows = self.db.execute(
            """SELECT p.id,p.server_id,p.fingerprint,p.allowed_ips_json,p.client_label,p.source,p.state,
                      p.profile_id,p.first_seen_at,p.last_seen_at,p.missing_since,p.latest_handshake_at,
                      a.member_id,a.role,a.method,m.display_name,m.username,m.support_id,
                      COALESCE(SUM(u.rx_bytes+u.tx_bytes),0),COUNT(DISTINCT u.day),MIN(u.day)
               FROM vpn_peer_inventory p
               LEFT JOIN vpn_peer_assignments a ON a.peer_record_id=p.id AND a.unassigned_at IS NULL
               LEFT JOIN members m ON m.id=a.member_id
               LEFT JOIN vpn_peer_usage_daily u ON u.peer_record_id=p.id AND u.day>=?
               GROUP BY p.id ORDER BY p.server_id,p.fingerprint""", (since,)
        ).fetchall()
        items = []
        for row in rows:
            item = {"id": row[0], "server_id": row[1], "fingerprint": row[2],
                    "allowed_ips": json.loads(row[3] or "[]"), "client_label": row[4],
                    "source": row[5], "state": row[6], "profile_id": row[7],
                    "first_seen_at": row[8], "last_seen_at": row[9], "missing_since": row[10],
                    "latest_handshake_at": row[11], "member_id": row[12],
                    "assignment_role": row[13], "assignment_method": row[14],
                    "member_display_name": row[15], "member_username": row[16],
                    "member_support_id": row[17], "usage_30d_bytes": row[18] if row[19] else None,
                    "usage_observed_days": row[19], "usage_period_start": row[20],
                    "usage_state": "ready" if row[19] else "collecting"}
            items.append(item)
        if query:
            needle = query.casefold().strip()
            items = [item for item in items if needle in " ".join(str(value or "") for value in (
                item["fingerprint"], item["client_label"], *item["allowed_ips"],
                item["member_display_name"], item["member_username"], item["member_support_id"]
            )).casefold()]
        if state:
            items = [item for item in items if item["state"] == state]
        if server_id:
            items = [item for item in items if item["server_id"] == server_id]
        if assignment == "linked":
            items = [item for item in items if item["member_id"]]
        elif assignment == "unlinked":
            items = [item for item in items if not item["member_id"]]
        total = len(items)
        return {"items": items[offset:offset + limit], "total": total,
                "next_cursor": str(offset + limit) if offset + limit < total else None}

    def peer_detail(self, peer_record_id: str, *, now: datetime | None = None) -> dict | None:
        page = self.list_peer_inventory(limit=10000, now=now)
        peer = next((item for item in page["items"] if item["id"] == peer_record_id), None)
        if peer is None:
            return None
        usage = self.db.execute(
            "SELECT day,rx_bytes,tx_bytes,samples,reset_count FROM vpn_peer_usage_daily WHERE peer_record_id=? ORDER BY day DESC LIMIT 90",
            (peer_record_id,),
        ).fetchall()
        return {**peer, "usage": [{"day": row[0], "rx_bytes": row[1], "tx_bytes": row[2],
                                    "samples": row[3], "reset_count": row[4]} for row in usage]}

    def assign_peer(self, peer_record_id: str, member_id: str, *, actor: str,
                    role: str = "legacy", now: datetime | None = None) -> dict:
        now = now or self.now()
        if role not in {"primary", "reserve", "legacy"}:
            raise ValueError("invalid assignment role")
        peer = self.db.execute("SELECT source FROM vpn_peer_inventory WHERE id=?", (peer_record_id,)).fetchone()
        if not peer:
            raise LookupError("peer not found")
        if not self.db.execute("SELECT 1 FROM members WHERE id=?", (member_id,)).fetchone():
            raise LookupError("member not found")
        current = self.db.execute(
            "SELECT id,member_id,method FROM vpn_peer_assignments WHERE peer_record_id=? AND unassigned_at IS NULL",
            (peer_record_id,),
        ).fetchone()
        if current and current[1] == member_id:
            return {"id": current[0], "peer_id": peer_record_id, "member_id": member_id,
                    "role": role, "method": current[2], "replayed": True}
        if current:
            raise ValueError("peer already assigned")
        assignment_id = str(uuid.uuid4())
        with self.db:
            self.db.execute(
                "INSERT INTO vpn_peer_assignments VALUES (?,?,?,?,?,?,?,NULL)",
                (assignment_id, peer_record_id, member_id, role, "manual",
                 _sha(f"{self.pepper}:{actor}"), _iso(now)),
            )
        return {"id": assignment_id, "peer_id": peer_record_id, "member_id": member_id,
                "role": role, "method": "manual", "replayed": False}

    def unassign_peer(self, peer_record_id: str, *, now: datetime | None = None) -> bool:
        now = now or self.now()
        row = self.db.execute(
            "SELECT method FROM vpn_peer_assignments WHERE peer_record_id=? AND unassigned_at IS NULL",
            (peer_record_id,),
        ).fetchone()
        if not row:
            return False
        if row[0] == "managed":
            raise ValueError("managed assignment cannot be unlinked")
        with self.db:
            changed = self.db.execute(
                "UPDATE vpn_peer_assignments SET unassigned_at=? WHERE peer_record_id=? AND unassigned_at IS NULL",
                (_iso(now), peer_record_id),
            ).rowcount
        return changed == 1

    def member_usage(self, member_id: str, *, days: int = 30, now: datetime | None = None) -> dict:
        now = now or self.now()
        since = (now.astimezone(UTC).date() - timedelta(days=max(0, days - 1))).isoformat()
        rows = self.db.execute(
            """SELECT u.day,SUM(u.rx_bytes),SUM(u.tx_bytes),SUM(u.samples)
               FROM vpn_peer_assignments a JOIN vpn_peer_usage_daily u ON u.peer_record_id=a.peer_record_id
               WHERE a.member_id=? AND a.unassigned_at IS NULL AND u.day>=?
               GROUP BY u.day ORDER BY u.day""", (member_id, since)
        ).fetchall()
        items = [{"day": row[0], "rx_bytes": row[1], "tx_bytes": row[2]} for row in rows]
        return {"range_days": days, "state": "ready" if rows else "collecting", "items": items,
                "rx_bytes": sum(row[1] for row in rows) if rows else None,
                "tx_bytes": sum(row[2] for row in rows) if rows else None,
                "total_bytes": sum(row[1] + row[2] for row in rows) if rows else None}

    def admin_dashboard_summary(self, *, now: datetime | None = None) -> dict:
        coverage = self.member_coverage()
        peer_counts = dict(self.db.execute("SELECT state,count(*) FROM vpn_peer_inventory GROUP BY state").fetchall())
        unlinked = self.db.execute(
            """SELECT count(*) FROM vpn_peer_inventory p LEFT JOIN vpn_peer_assignments a
               ON a.peer_record_id=p.id AND a.unassigned_at IS NULL
               WHERE p.state='present' AND a.id IS NULL"""
        ).fetchone()[0]
        pending = self.db.execute("SELECT count(*) FROM access_requests WHERE state='pending'").fetchone()[0]
        traffic = self.db.execute(
            "SELECT SUM(rx_bytes+tx_bytes),COUNT(*) FROM vpn_peer_usage_daily WHERE day>=?",
            (((now or self.now()).astimezone(UTC).date() - timedelta(days=29)).isoformat(),),
        ).fetchone()
        return {"people_total": coverage["known_total"], "people_active": coverage["known_active"],
                "pending_requests": pending, "peers_total": sum(peer_counts.values()),
                "peers_present": peer_counts.get("present", 0), "peers_missing": peer_counts.get("missing", 0),
                "peers_unlinked": unlinked, "attention_total": pending + unlinked + peer_counts.get("missing", 0),
                "traffic_30d_bytes": traffic[0] if traffic[1] else None,
                "traffic_state": "ready" if traffic[1] else "collecting"}

    # ---------- profile reservations (no secret material) ----------
    def reserve_profile(
        self, member_id: str, server_id: str, public_key: str, addresses: list[str],
        *, idempotency_key: str, device_id: str | None = None, now: datetime | None = None,
    ) -> dict:
        """Reserve one profile and address atomically; safe to retry with the same key."""
        now = now or self.now()
        existing_op = self.db.execute(
            "SELECT p.id, p.address, p.state, o.id, o.state, p.member_id, o.operation, p.server_id, p.device_id, p.profile_kind FROM profile_operations o JOIN vpn_profiles p ON p.id=o.profile_id WHERE o.idempotency_key=?",
            (idempotency_key,),
        ).fetchone()
        if existing_op:
            if existing_op[5] != member_id or tuple(existing_op[6:]) != ("issue", server_id, device_id, "awg"):
                raise ValueError("idempotency key conflict")
            return {"profile_id": existing_op[0], "address": existing_op[1], "profile_state": existing_op[2],
                    "operation_id": existing_op[3], "operation_state": existing_op[4], "replayed": True}
        grant = self.db.execute(
            "SELECT id FROM access_grants WHERE member_id=? AND server_id=? AND state='active' AND (valid_until IS NULL OR valid_until>?)",
            (member_id, server_id, _iso(now)),
        ).fetchone()
        if not grant:
            raise ValueError("active grant required")
        current = self.db.execute(
            "SELECT id, address, state FROM vpn_profiles WHERE member_id=? AND server_id=? AND device_id IS ? AND profile_kind='awg' AND state IN ('reserved','applied','delivered','connected','revoking','needs_review')",
            (member_id, server_id, device_id),
        ).fetchone()
        if current:
            return {"profile_id": current[0], "address": current[1], "profile_state": current[2],
                    "operation_id": None, "operation_state": "completed", "replayed": True}
        unavailable = {
            row[0] for row in self.db.execute(
                "SELECT address FROM address_leases WHERE server_id=? AND (state='leased' OR quarantine_until>?)",
                (server_id, _iso(now)),
            ).fetchall()
        }
        candidates = [candidate for candidate in addresses if candidate not in unavailable]
        if not candidates:
            raise ValueError("address pool exhausted")
        fp = hashlib.sha256(public_key.encode()).hexdigest()[:12]
        for address in candidates:
            profile_id, operation_id = str(uuid.uuid4()), str(uuid.uuid4())
            try:
                with self.db:
                    self.db.execute(
                        "INSERT INTO vpn_profiles(id,member_id,server_id,grant_id,public_key,public_key_fingerprint,address,state,created_at,updated_at,device_id) VALUES (?,?,?,?,?,?,?,'reserved',?,?,?)",
                        (profile_id, member_id, server_id, grant[0], public_key, fp, address, _iso(now), _iso(now), device_id),
                    )
                    lease = self.db.execute(
                        """INSERT INTO address_leases(server_id,address,profile_id,state,leased_at)
                           VALUES (?, ?, ?, 'leased', ?)
                           ON CONFLICT(server_id,address) DO UPDATE SET
                             profile_id=excluded.profile_id,state='leased',leased_at=excluded.leased_at,
                             released_at=NULL,quarantine_until=NULL
                           WHERE address_leases.state!='leased'
                             AND (address_leases.quarantine_until IS NULL OR address_leases.quarantine_until<=excluded.leased_at)""",
                        (server_id, address, profile_id, _iso(now)),
                    )
                    if lease.rowcount != 1:
                        raise sqlite3.IntegrityError("address lease conflict")
                    self.db.execute(
                        "INSERT INTO profile_operations(id,idempotency_key,profile_id,operation,state,created_at,updated_at) VALUES (?, ?, ?, 'issue', 'reserved', ?, ?)",
                        (operation_id, idempotency_key, profile_id, _iso(now), _iso(now)),
                    )
                return {"profile_id": profile_id, "address": address, "profile_state": "reserved",
                        "operation_id": operation_id, "operation_state": "reserved", "replayed": False}
            except sqlite3.IntegrityError as error:
                current = self.db.execute(
                    "SELECT id,address,state FROM vpn_profiles WHERE member_id=? AND server_id=? AND device_id IS ? AND profile_kind='awg' AND state IN ('reserved','applied','delivered','connected','revoking','needs_review')",
                    (member_id, server_id, device_id),
                ).fetchone()
                if current:
                    return {"profile_id": current[0], "address": current[1], "profile_state": current[2],
                            "operation_id": None, "operation_state": "completed", "replayed": True}
                # Another process may have won this address after our preliminary SELECT.
                if str(error) == "address lease conflict" or _unique_conflict(
                    error, "address_leases.server_id", "address_leases.address"
                ):
                    continue
                raise
        raise ValueError("address pool exhausted")

    def reserve_reality_profile(
        self, member_id: str, server_id: str, credential_ref: str, *,
        idempotency_key: str, now: datetime | None = None,
    ) -> dict:
        """Reserve one durable Reality credential without storing its UUID.

        ``credential_ref`` is a one-way fingerprint.  The encrypted artifact is the only durable
        source containing the actual client credential.
        """
        now = now or self.now()
        existing_op = self.db.execute(
            """SELECT p.id,p.state,o.id,o.state,p.member_id,o.operation,p.server_id,p.profile_kind
                 FROM profile_operations o JOIN vpn_profiles p ON p.id=o.profile_id
                WHERE o.idempotency_key=?""", (idempotency_key,),
        ).fetchone()
        if existing_op:
            if existing_op[4] != member_id or tuple(existing_op[5:]) != ("issue", server_id, "reality"):
                raise ValueError("idempotency key conflict")
            return {"profile_id": existing_op[0], "profile_state": existing_op[1],
                    "operation_id": existing_op[2], "operation_state": existing_op[3],
                    "replayed": True}
        grant = self.db.execute(
            """SELECT id FROM access_grants WHERE member_id=? AND server_id=? AND state='active'
               AND (valid_until IS NULL OR valid_until>?)""", (member_id, server_id, _iso(now)),
        ).fetchone()
        if not grant:
            raise ValueError("active grant required")
        current = self.db.execute(
            """SELECT id,state FROM vpn_profiles WHERE member_id=? AND server_id=? AND profile_kind='reality'
               AND state IN ('reserved','applied','delivered','connected','revoking','needs_review')""",
            (member_id, server_id),
        ).fetchone()
        if current:
            return {"profile_id": current[0], "profile_state": current[1],
                    "operation_id": None, "operation_state": "completed", "replayed": True}
        profile_id, operation_id = str(uuid.uuid4()), str(uuid.uuid4())
        safe_public = "reality:" + credential_ref
        try:
            with self.db:
                self.db.execute(
                    """INSERT INTO vpn_profiles(
                         id,member_id,server_id,grant_id,public_key,public_key_fingerprint,address,
                         state,created_at,updated_at,profile_kind,credential_ref
                       ) VALUES (?,?,?,?,?,?,?,'reserved',?,?, 'reality',?)""",
                    (profile_id, member_id, server_id, grant[0], safe_public,
                     credential_ref[:12], "reality", _iso(now), _iso(now), credential_ref),
                )
                self.db.execute(
                    """INSERT INTO profile_operations(
                         id,idempotency_key,profile_id,operation,state,created_at,updated_at
                       ) VALUES (?, ?, ?, 'issue', 'reserved', ?, ?)""",
                    (operation_id, idempotency_key, profile_id, _iso(now), _iso(now)),
                )
        except sqlite3.IntegrityError as error:
            current = self.db.execute(
                """SELECT id,state FROM vpn_profiles WHERE member_id=? AND server_id=? AND profile_kind='reality'
                   AND state IN ('reserved','applied','delivered','connected','revoking','needs_review')""",
                (member_id, server_id),
            ).fetchone()
            if current:
                return {"profile_id": current[0], "profile_state": current[1],
                        "operation_id": None, "operation_state": "completed", "replayed": True}
            raise error
        return {"profile_id": profile_id, "profile_state": "reserved",
                "operation_id": operation_id, "operation_state": "reserved", "replayed": False}

    def add_profile_artifact(
        self, profile_id: str, *, version: int, endpoint_revision: str, storage_key: str,
        sha256: str, size_bytes: int, filename: str, media_type: str,
        now: datetime | None = None,
    ) -> str:
        now = now or self.now()
        artifact_id = str(uuid.uuid4())
        with self.db:
            self.db.execute(
                """INSERT INTO profile_artifacts(
                     id,profile_id,version,endpoint_revision,state,storage_key,sha256,size_bytes,
                     filename,media_type,created_at,updated_at
                   ) VALUES (?,?,?,?,'writing',?,?,?,?,?,?,?)""",
                (artifact_id, profile_id, version, endpoint_revision, storage_key, sha256,
                 size_bytes, filename[:180], media_type[:100], _iso(now), _iso(now)),
            )
        return artifact_id

    def mark_profile_artifact_ready(self, artifact_id: str, operation_id: str | None, *,
                                    now: datetime | None = None) -> bool:
        now = now or self.now()
        with self.db:
            if not self.db.in_transaction:
                self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT profile_id FROM profile_artifacts WHERE id=? AND state='writing'", (artifact_id,),
            ).fetchone()
            if not row:
                return False
            usable = self.db.execute("""SELECT 1 FROM vpn_profiles p WHERE p.id=? AND (p.device_id IS NULL
                OR (p.state='reserved' AND EXISTS (SELECT 1 FROM profile_operations o WHERE o.profile_id=p.id
                    AND o.id=? AND o.state='applying') AND EXISTS (SELECT 1 FROM devices d JOIN members m
                    ON m.id=d.member_id JOIN access_grants g ON g.id=p.grant_id WHERE d.id=p.device_id
                    AND d.revoked_at IS NULL AND m.membership_state='active' AND g.state='active'
                    AND (g.valid_until IS NULL OR g.valid_until>?))))""", (row[0], operation_id, _iso(now))).fetchone()
            if not usable:
                return False
            self.db.execute(
                "UPDATE profile_artifacts SET state='superseded',updated_at=? "
                "WHERE profile_id=? AND state='ready' AND id<>?",
                (_iso(now), row[0], artifact_id),
            )
            self.db.execute("UPDATE profile_artifacts SET state='ready',updated_at=? WHERE id=?",
                            (_iso(now), artifact_id))
            self.db.execute("UPDATE vpn_profiles SET state='applied',updated_at=? WHERE id=?",
                            (_iso(now), row[0]))
            if operation_id is not None:
                self.db.execute(
                    "UPDATE profile_operations SET state='applied',error_code=NULL,updated_at=? WHERE id=?",
                    (_iso(now), operation_id),
                )
        return True

    def current_profile_artifact(self, profile_id: str, *, member_id: str | None = None) -> dict | None:
        parameters: list[object] = [profile_id]
        owner = ""
        if member_id is not None:
            owner = " AND p.member_id=?"
            parameters.append(member_id)
        row = self.db.execute(
            """SELECT a.id,a.profile_id,p.member_id,p.server_id,a.version,a.endpoint_revision,
                      a.storage_key,a.sha256,a.size_bytes,a.filename,a.media_type,a.telegram_file_id,
                      a.created_at,a.updated_at
                 FROM profile_artifacts a JOIN vpn_profiles p ON p.id=a.profile_id
                WHERE a.profile_id=? AND a.state='ready' AND (p.device_id IS NULL OR
                  (p.state IN ('applied','delivered','connected') AND EXISTS (
                      SELECT 1 FROM devices d WHERE d.id=p.device_id AND d.revoked_at IS NULL)))""" + owner,
            tuple(parameters),
        ).fetchone()
        if not row:
            return None
        keys = ("id", "profile_id", "member_id", "server_id", "version", "endpoint_revision",
                "storage_key", "sha256", "size_bytes", "filename", "media_type",
                "telegram_file_id", "created_at", "updated_at")
        return dict(zip(keys, row, strict=True))

    def publish_rebuilt_artifact(self, artifact_id: str, previous_id: str, *,
                                 now: datetime | None = None) -> bool:
        """Replace a device profile's ready file with a rebuilt version in one transaction.

        Succeeds only while ``previous_id`` is still the ready version, the profile is live and its
        device is not revoked: concurrent rebuilds publish one version and a revoke always wins.
        """
        now = now or self.now()
        with self.db:
            if not self.db.in_transaction:
                self.db.execute("BEGIN IMMEDIATE")
            usable = self.db.execute(
                """SELECT 1 FROM profile_artifacts a JOIN profile_artifacts b ON b.profile_id=a.profile_id
                     JOIN vpn_profiles p ON p.id=a.profile_id JOIN devices d ON d.id=p.device_id
                    WHERE a.id=? AND a.state='writing' AND b.id=? AND b.state='ready'
                      AND p.state IN ('applied','delivered','connected') AND d.revoked_at IS NULL""",
                (artifact_id, previous_id),
            ).fetchone()
            if not usable:
                return False
            self.db.execute("UPDATE profile_artifacts SET state='superseded',updated_at=? WHERE id=?",
                            (_iso(now), previous_id))
            self.db.execute("UPDATE profile_artifacts SET state='ready',updated_at=? WHERE id=?",
                            (_iso(now), artifact_id))
        return True

    def discard_artifact(self, artifact_id: str, *, now: datetime | None = None) -> None:
        now = now or self.now()
        with self.db:
            self.db.execute("UPDATE profile_artifacts SET state='deleted',updated_at=? WHERE id=? AND state='writing'",
                            (_iso(now), artifact_id))

    def record_artifact_download(self, profile_id: str, artifact_id: str, *, now: datetime | None = None) -> None:
        now = now or self.now()
        with self.db:
            self.db.execute("UPDATE vpn_profiles SET delivered_at=COALESCE(delivered_at,?),"
                            "delivery_state='succeeded' WHERE id=?", (_iso(now), profile_id))
            self.db.execute("UPDATE profile_artifacts SET downloaded_at=COALESCE(downloaded_at,?) WHERE id=?",
                            (_iso(now), artifact_id))

    def profile_artifact_storage_keys(self, profile_id: str) -> list[str]:
        return [row[0] for row in self.db.execute(
            "SELECT storage_key FROM profile_artifacts WHERE profile_id=?", (profile_id,)).fetchall()]

    def next_profile_artifact_version(self, profile_id: str) -> int:
        row = self.db.execute(
            "SELECT COALESCE(max(version),0)+1 FROM profile_artifacts WHERE profile_id=?",
            (profile_id,),
        ).fetchone()
        return int(row[0])

    def set_artifact_telegram_file_id(self, artifact_id: str, file_id: str,
                                      *, now: datetime | None = None) -> None:
        now = now or self.now()
        with self.db:
            self.db.execute(
                "UPDATE profile_artifacts SET telegram_file_id=?,updated_at=? WHERE id=? AND state='ready'",
                (file_id[:512], _iso(now), artifact_id),
            )

    def create_roster_preview(self, *, actor: str, now: datetime | None = None) -> dict:
        now = now or self.now()
        rows = self.db.execute("SELECT id,membership_state FROM members ORDER BY id").fetchall()
        counts = {state: 0 for state in ("active", "unknown", "left", "banned")}
        for _, state in rows:
            counts[state] = counts.get(state, 0) + 1
        snapshot_id = str(uuid.uuid4())
        with self.db:
            self.db.execute(
                """INSERT INTO roster_snapshots(
                     id,state,known_active,unknown_count,left_count,banned_count,created_by,created_at
                   ) VALUES (?,'preview',?,?,?,?,?,?)""",
                (snapshot_id, counts["active"], counts["unknown"], counts["left"], counts["banned"],
                 actor[:128], _iso(now)),
            )
            self.db.executemany(
                """INSERT INTO roster_snapshot_members(snapshot_id,member_id,membership_state,included)
                   VALUES (?,?,?,?)""",
                [(snapshot_id, member_id, state, 1 if state == "active" else 0)
                 for member_id, state in rows],
            )
        return {"id": snapshot_id, "state": "preview", "known_active": counts["active"],
                "unknown": counts["unknown"], "left": counts["left"], "banned": counts["banned"],
                "included": counts["active"]}

    def confirm_roster(self, snapshot_id: str, *, now: datetime | None = None) -> dict:
        now = now or self.now()
        with self.db:
            changed = self.db.execute(
                "UPDATE roster_snapshots SET state='confirmed',confirmed_at=? WHERE id=? AND state='preview'",
                (_iso(now), snapshot_id),
            ).rowcount
            if not changed:
                row = self.db.execute("SELECT state FROM roster_snapshots WHERE id=?", (snapshot_id,)).fetchone()
                if not row:
                    raise ValueError("roster snapshot not found")
                if row[0] != "confirmed":
                    raise ValueError("roster snapshot unavailable")
            count = self.db.execute(
                "SELECT count(*) FROM roster_snapshot_members WHERE snapshot_id=? AND included=1",
                (snapshot_id,),
            ).fetchone()[0]
        return {"id": snapshot_id, "state": "confirmed", "included": count}

    def create_profile_batch(self, server_id: str, snapshot_id: str, endpoint_revision: str,
                             *, actor: str, now: datetime | None = None) -> dict:
        now = now or self.now()
        snapshot = self.db.execute(
            "SELECT state FROM roster_snapshots WHERE id=?", (snapshot_id,),
        ).fetchone()
        if not snapshot or snapshot[0] != "confirmed":
            raise ValueError("confirmed roster required")
        batch_id = str(uuid.uuid4())
        members = [row[0] for row in self.db.execute(
            "SELECT member_id FROM roster_snapshot_members WHERE snapshot_id=? AND included=1 ORDER BY member_id",
            (snapshot_id,),
        ).fetchall()]
        with self.db:
            self.db.execute(
                """INSERT INTO profile_batches(
                     id,server_id,roster_snapshot_id,endpoint_revision,state,created_by,created_at,updated_at
                   ) VALUES (?,?,?,?,'pending',?,?,?)""",
                (batch_id, server_id, snapshot_id, endpoint_revision, actor[:128], _iso(now), _iso(now)),
            )
            self.db.executemany(
                """INSERT INTO profile_batch_items(batch_id,member_id,state,updated_at)
                   VALUES (?,?,'pending',?)""", [(batch_id, member_id, _iso(now)) for member_id in members],
            )
        return {"id": batch_id, "state": "pending", "total": len(members)}

    def batch_status(self, batch_id: str) -> dict | None:
        row = self.db.execute(
            "SELECT id,server_id,roster_snapshot_id,endpoint_revision,state,created_at,updated_at FROM profile_batches WHERE id=?",
            (batch_id,),
        ).fetchone()
        if not row:
            return None
        counts = dict(self.db.execute(
            "SELECT state,count(*) FROM profile_batch_items WHERE batch_id=? GROUP BY state", (batch_id,),
        ).fetchall())
        return {"id": row[0], "server_id": row[1], "roster_snapshot_id": row[2],
                "endpoint_revision": row[3], "state": row[4], "created_at": row[5],
                "updated_at": row[6], "counts": counts, "total": sum(counts.values())}

    def batch_members(self, batch_id: str, *, states: tuple[str, ...] = ("pending", "failed")) -> list[dict]:
        placeholders = ",".join("?" for _ in states)
        rows = self.db.execute(
            f"SELECT member_id,state,attempts,profile_id FROM profile_batch_items WHERE batch_id=? AND state IN ({placeholders}) ORDER BY member_id",
            (batch_id, *states),
        ).fetchall()
        return [{"member_id": row[0], "state": row[1], "attempts": row[2], "profile_id": row[3]}
                for row in rows]

    def set_batch_item(self, batch_id: str, member_id: str, state: str, *,
                       profile_id: str | None = None, safe_error_code: str | None = None,
                       now: datetime | None = None) -> None:
        if state not in {"provisioning", "ready", "needs_review", "failed", "skipped"}:
            raise ValueError("invalid batch item state")
        now = now or self.now()
        with self.db:
            self.db.execute(
                """UPDATE profile_batch_items SET state=?,profile_id=COALESCE(?,profile_id),
                     attempts=attempts+CASE WHEN ?='provisioning' THEN 1 ELSE 0 END,
                     safe_error_code=?,updated_at=? WHERE batch_id=? AND member_id=?""",
                (state, profile_id, state, safe_error_code, _iso(now), batch_id, member_id),
            )
            counts = dict(self.db.execute(
                "SELECT state,count(*) FROM profile_batch_items WHERE batch_id=? GROUP BY state", (batch_id,),
            ).fetchall())
            terminal = sum(counts.get(value, 0) for value in ("ready", "needs_review", "skipped"))
            total = sum(counts.values())
            batch_state = "completed" if total and terminal == total else "running"
            self.db.execute("UPDATE profile_batches SET state=?,updated_at=? WHERE id=?",
                            (batch_state, _iso(now), batch_id))

    def owner_bundle_entries(self, batch_id: str) -> list[dict]:
        rows = self.db.execute(
            """SELECT i.member_id,i.profile_id,m.support_id,m.display_name
                 FROM profile_batch_items i JOIN members m ON m.id=i.member_id
                WHERE i.batch_id=? AND i.state='ready' AND i.profile_id IS NOT NULL
                ORDER BY m.support_id""", (batch_id,),
        ).fetchall()
        return [{"member_id": row[0], "profile_id": row[1], "support_id": row[2],
                 "display_name": row[3]} for row in rows]

    def create_owner_bundle_record(self, batch_id: str, *, actor: str, expires_at: datetime,
                                   now: datetime | None = None) -> str:
        now = now or self.now(); bundle_id = str(uuid.uuid4())
        with self.db:
            self.db.execute(
                """INSERT INTO owner_bundles(
                     id,batch_id,state,expires_at,created_by,created_at,updated_at
                   ) VALUES (?,?,'writing',?,?,?,?)""",
                (bundle_id, batch_id, _iso(expires_at), actor[:128], _iso(now), _iso(now)),
            )
        return bundle_id

    def finish_owner_bundle(self, bundle_id: str, *, storage_key: str, sha256: str,
                            size_bytes: int, now: datetime | None = None) -> None:
        now = now or self.now()
        with self.db:
            self.db.execute(
                """UPDATE owner_bundles SET state='ready',storage_key=?,sha256=?,size_bytes=?,updated_at=?
                   WHERE id=? AND state='writing'""",
                (storage_key, sha256, size_bytes, _iso(now), bundle_id),
            )

    def owner_bundle(self, bundle_id: str, *, now: datetime | None = None) -> dict | None:
        now = now or self.now()
        with self.db:
            self.db.execute(
                "UPDATE owner_bundles SET state='expired',updated_at=? WHERE id=? AND state='ready' AND expires_at<=?",
                (_iso(now), bundle_id, _iso(now)),
            )
        row = self.db.execute(
            """SELECT id,batch_id,state,storage_key,sha256,size_bytes,expires_at,created_at,updated_at
               FROM owner_bundles WHERE id=?""", (bundle_id,),
        ).fetchone()
        if not row:
            return None
        keys = ("id", "batch_id", "state", "storage_key", "sha256", "size_bytes",
                "expires_at", "created_at", "updated_at")
        return dict(zip(keys, row, strict=True))

    def delete_owner_bundle(self, bundle_id: str, *, now: datetime | None = None) -> str | None:
        now = now or self.now()
        row = self.db.execute("SELECT storage_key FROM owner_bundles WHERE id=?", (bundle_id,)).fetchone()
        if not row:
            return None
        with self.db:
            self.db.execute("UPDATE owner_bundles SET state='deleted',updated_at=? WHERE id=?",
                            (_iso(now), bundle_id))
        return row[0]

    def set_profile_operation(self, operation_id: str, state: str, *, error_code: str | None = None,
                              now: datetime | None = None) -> None:
        if state not in {"applying", "applied", "delivered", "completed", "failed", "needs_review"}:
            raise ValueError("invalid operation state")
        now = now or self.now()
        profile_state = {"applied": "applied", "delivered": "applied",
                         "failed": "failed", "needs_review": "needs_review"}.get(state)
        with self.db:
            self.db.execute("UPDATE profile_operations SET state=?, error_code=?, updated_at=? WHERE id=?",
                            (state, error_code, _iso(now), operation_id))
            if profile_state:
                self.db.execute("UPDATE vpn_profiles SET state=?, updated_at=? WHERE id=(SELECT profile_id FROM profile_operations WHERE id=?) "
                                "AND state<>'revoked'", (profile_state, _iso(now), operation_id))

    def fail_profile_issue(self, operation_id: str, *, error_code: str,
                           now: datetime | None = None, quarantine_hours: int = 24) -> None:
        """Fail a known-unsuccessful issue and quarantine its address atomically."""
        now = now or self.now()
        until = now + timedelta(hours=quarantine_hours)
        with self.db:
            self.db.execute(
                "UPDATE profile_operations SET state='failed', error_code=?, updated_at=? WHERE id=? AND operation='issue'",
                (error_code, _iso(now), operation_id),
            )
            self.db.execute(
                "UPDATE vpn_profiles SET state='failed', updated_at=? WHERE id=(SELECT profile_id FROM profile_operations WHERE id=? AND operation='issue')",
                (_iso(now), operation_id),
            )
            self.db.execute(
                "UPDATE address_leases SET state='quarantine', released_at=?, quarantine_until=? WHERE profile_id=(SELECT profile_id FROM profile_operations WHERE id=? AND operation='issue')",
                (_iso(now), _iso(until), operation_id),
            )

    def mark_profile_connected(self, profile_id: str, handshake_at: datetime, *, now: datetime | None = None) -> bool:
        now = now or self.now()
        with self.db:
            changed = self.db.execute(
                """UPDATE vpn_profiles SET connection_state='confirmed',
                     first_handshake_at=?,updated_at=?
                   WHERE id=? AND state IN ('applied','delivered','connected')
                     AND first_handshake_at IS NULL AND created_at<=?""",
                (_iso(handshake_at), _iso(now), profile_id, _iso(handshake_at)),
            ).rowcount
        return changed == 1

    def release_profile(self, profile_id: str, *, now: datetime | None = None, quarantine_hours: int = 24) -> bool:
        now = now or self.now()
        until = now + timedelta(hours=quarantine_hours)
        with self.db:
            changed = self.db.execute(
                "UPDATE vpn_profiles SET state='revoked', revoked_at=?, updated_at=? WHERE id=? AND state NOT IN ('revoked','failed')",
                (_iso(now), _iso(now), profile_id),
            ).rowcount
            if changed:
                self.db.execute(
                    "UPDATE address_leases SET state='quarantine', released_at=?, quarantine_until=? WHERE profile_id=?",
                    (_iso(now), _iso(until), profile_id),
                )
        return changed == 1

    def profile_pool_status(self, server_id: str, addresses: list[str], *, now: datetime | None = None) -> dict:
        now = now or self.now()
        configured = set(addresses)
        rows = self.db.execute(
            "SELECT address,state,quarantine_until FROM address_leases WHERE server_id=?", (server_id,)
        ).fetchall()
        leased = sum(1 for address, state, _ in rows if address in configured and state == "leased")
        quarantine = sum(1 for address, state, until in rows if address in configured and state == "quarantine" and until and until > _iso(now))
        unavailable = leased + quarantine
        total = len(configured)
        free = max(0, total - unavailable)
        return {"total": total, "free": free, "used_or_quarantined": unavailable,
                "leased": leased, "quarantine": quarantine,
                "exhausted": free == 0, "low": total > 0 and (free <= 3 or free / total <= 0.10)}

    def start_profile_delivery(self, profile_id: str, *, now: datetime | None = None,
                               allow_repeat: bool = False) -> dict:
        now = now or self.now()
        attempt_id, trace_id = str(uuid.uuid4()), secrets.token_hex(8)
        with self.db:
            profile = self.db.execute(
                "SELECT state,delivery_state FROM vpn_profiles WHERE id=?", (profile_id,)
            ).fetchone()
            if not profile or profile[0] in {"revoked", "failed"}:
                raise ValueError("profile not found")
            if profile[1] == "succeeded" and not allow_repeat:
                raise ValueError("profile already delivered")
            # Telegram may take several seconds to accept a document.  Serialise sends per
            # profile so a double tap or an HTTP retry cannot deliver two copies.  A process
            # crash deliberately leaves the result ambiguous: the safe recovery is to revoke
            # and regenerate, never to assume that Telegram did not receive the first request.
            pending = self.db.execute(
                "SELECT 1 FROM profile_delivery_attempts WHERE profile_id=? AND state='pending' LIMIT 1",
                (profile_id,),
            ).fetchone()
            if pending:
                raise ValueError("profile delivery in progress")
            try:
                self.db.execute(
                    """INSERT INTO profile_delivery_attempts(
                         id,profile_id,ordinal,state,safe_code,telegram_message_id,trace_id,started_at,finished_at
                       ) SELECT ?,?,COALESCE(MAX(ordinal),0)+1,'pending',NULL,NULL,?,?,NULL
                           FROM profile_delivery_attempts WHERE profile_id=?""",
                    (attempt_id, profile_id, trace_id, _iso(now), profile_id),
                )
            except sqlite3.IntegrityError as error:
                # The partial unique index is the cross-process guard.  The read above gives
                # callers a friendly error in the common case; this branch closes the race.
                raise ValueError("profile delivery in progress") from error
            ordinal = self.db.execute(
                "SELECT ordinal FROM profile_delivery_attempts WHERE id=?", (attempt_id,)
            ).fetchone()[0]
            self.db.execute(
                """UPDATE vpn_profiles SET
                     delivery_state=CASE WHEN delivery_state='succeeded' THEN 'succeeded' ELSE 'pending' END,
                     delivery_updated_at=?,updated_at=? WHERE id=?""",
                (_iso(now), _iso(now), profile_id),
            )
        return {"id": attempt_id, "ordinal": ordinal, "trace_id": trace_id, "state": "pending"}

    def finish_profile_delivery(
        self, attempt_id: str, *, succeeded: bool, safe_code: str | None = None,
        telegram_message_id: int | None = None, now: datetime | None = None,
    ) -> bool:
        now = now or self.now()
        state = "succeeded" if succeeded else "failed"
        with self.db:
            row = self.db.execute(
                "SELECT profile_id FROM profile_delivery_attempts WHERE id=? AND state='pending'", (attempt_id,)
            ).fetchone()
            if not row:
                return False
            self.db.execute(
                """UPDATE profile_delivery_attempts SET state=?,safe_code=?,telegram_message_id=?,finished_at=?
                   WHERE id=? AND state='pending'""",
                (state, None if succeeded else (safe_code or "TELEGRAM_DELIVERY_FAILED"),
                 telegram_message_id if succeeded else None, _iso(now), attempt_id),
            )
            attempt_states = [item[0] for item in self.db.execute(
                "SELECT state FROM profile_delivery_attempts WHERE profile_id=?", (row[0],)
            ).fetchall()]
            aggregate = ("succeeded" if "succeeded" in attempt_states else
                         "pending" if "pending" in attempt_states else "failed")
            self.db.execute(
                """UPDATE vpn_profiles SET delivery_state=?,delivery_updated_at=?,updated_at=?,
                     delivered_at=CASE WHEN ? THEN ? ELSE delivered_at END
                   WHERE id=?""",
                (aggregate, _iso(now), _iso(now), 1 if succeeded else 0, _iso(now), row[0]),
            )
            member = self.db.execute("SELECT member_id FROM vpn_profiles WHERE id=?", (row[0],)).fetchone()
            channel = ("ready", "delivery_success") if succeeded else (
                ("blocked", "delivery_failure") if safe_code == "TELEGRAM_BOT_START_REQUIRED" else None
            )
            if member and channel:
                self.db.execute(
                    """INSERT INTO member_channels(member_id,bot_state,source,checked_at,updated_at)
                       VALUES (?,?,?,?,?) ON CONFLICT(member_id) DO UPDATE SET
                         bot_state=excluded.bot_state,source=excluded.source,
                         checked_at=excluded.checked_at,updated_at=excluded.updated_at""",
                    (member[0], channel[0], channel[1], _iso(now), _iso(now)),
                )
        return True

    def profile_delivery_attempts(self, profile_id: str) -> list[dict]:
        return [
            {"id": row[0], "ordinal": row[1], "state": row[2], "safe_code": row[3],
             "telegram_message_id": row[4], "trace_id": row[5], "started_at": row[6],
             "finished_at": row[7]}
            for row in self.db.execute(
                """SELECT id,ordinal,state,safe_code,telegram_message_id,trace_id,started_at,finished_at
                   FROM profile_delivery_attempts WHERE profile_id=? ORDER BY ordinal DESC""", (profile_id,)
            ).fetchall()
        ]

    def confirm_profile_download(
        self, member_id: str, profile_id: str, *, now: datetime | None = None,
    ) -> bool:
        """Record the owner's explicit confirmation that the fallback file was saved.

        This stores only lifecycle metadata.  The rendered profile and its secret material remain
        exclusively in the browser, while orphan cleanup can distinguish a saved fallback from a
        genuinely lost one-time configuration.
        """
        now = now or self.now()
        with self.db:
            profile = self.db.execute(
                "SELECT state,delivery_state FROM vpn_profiles WHERE id=? AND member_id=?",
                (profile_id, member_id),
            ).fetchone()
            if not profile or profile[0] in {"revoked", "failed"}:
                return False
            if profile[1] == "succeeded":
                return True
            attempt_id, trace_id = str(uuid.uuid4()), secrets.token_hex(8)
            self.db.execute(
                """INSERT INTO profile_delivery_attempts(
                     id,profile_id,ordinal,state,safe_code,telegram_message_id,trace_id,started_at,finished_at
                   ) SELECT ?,?,COALESCE(MAX(ordinal),0)+1,'succeeded',NULL,NULL,?,?,?
                       FROM profile_delivery_attempts WHERE profile_id=?""",
                (attempt_id, profile_id, trace_id, _iso(now), _iso(now), profile_id),
            )
            self.db.execute(
                """UPDATE vpn_profiles SET delivery_state='succeeded',delivery_updated_at=?,
                     delivered_at=COALESCE(delivered_at,?),updated_at=? WHERE id=?""",
                (_iso(now), _iso(now), _iso(now), profile_id),
            )
        return True

    @staticmethod
    def _recovery_action(state: str, delivery_state: str, connection_state: str) -> str:
        if state in {"revoked", "failed"}:
            return "none"
        if connection_state == "confirmed":
            return "connected"
        if state == "needs_review":
            return "contact_owner"
        if state in {"reserved", "revoking"}:
            return "wait"
        if delivery_state == "succeeded":
            return "check_import"
        return "regenerate"

    def member_profiles(self, member_id: str) -> list[dict]:
        items = []
        for row in self.db.execute(
            """SELECT id,server_id,address,state,created_at,first_handshake_at,
                      delivery_state,delivery_updated_at,connection_state,profile_kind
               FROM vpn_profiles WHERE member_id=? ORDER BY created_at DESC""", (member_id,),
        ).fetchall():
            artifact = self.current_profile_artifact(row[0], member_id=member_id) if row[9] == "reality" else None
            items.append({"id": row[0], "server_id": row[1], "address": row[2], "state": row[3],
                          "created_at": row[4], "first_handshake_at": row[5], "delivery_state": row[6],
                          "delivery_updated_at": row[7], "connection_state": row[8],
                          "profile_kind": row[9], "artifact_state": "ready" if artifact else "none",
                          "artifact_version": artifact["version"] if artifact else None,
                          "artifact_updated_at": artifact["updated_at"] if artifact else None,
                          "recovery_action": ("none" if artifact else self._recovery_action(row[3], row[6], row[8]))})
        return items

    def managed_profiles(self, server_id: str) -> dict[str, dict]:
        return {
            row[1]: {"id": row[0], "created_at": row[2], "state": row[3]}
            for row in self.db.execute(
                """SELECT id,public_key_fingerprint,created_at,state FROM vpn_profiles
                   WHERE server_id=? AND profile_kind='awg' AND state NOT IN ('revoked','failed')""", (server_id,)
            ).fetchall()
        }

    def revoked_fingerprints(self, server_id: str) -> set[str]:
        """Peers the site took away. Found on the host again (a restore from an older copy), they are a leak."""
        return {row[0] for row in self.db.execute(
            "SELECT public_key_fingerprint FROM vpn_profiles WHERE server_id=? AND profile_kind='awg' AND state='revoked' "
            "AND public_key_fingerprint IS NOT NULL", (server_id,)).fetchall()}

    def device_xray_references(self, server_id: str) -> dict[str, str]:
        """The host's reference of each per-device Xray client (derived from its label) and the client's state."""
        return {hashlib.sha256(f"vpnpulse-{label}".encode()).hexdigest()[:12]: state
                for label, state in self.db.execute(
                    "SELECT label,state FROM device_xray WHERE server_id=?", (server_id,)).fetchall()}

    def managed_reality_profiles(self, server_id: str) -> dict[str, dict]:
        """Return one-way credential references only; raw VLESS UUIDs never enter SQLite."""
        return {
            row[1]: {"id": row[0], "created_at": row[2], "state": row[3]}
            for row in self.db.execute(
                """SELECT id,credential_ref,created_at,state FROM vpn_profiles
                   WHERE server_id=? AND profile_kind='reality'
                     AND state NOT IN ('revoked','failed') AND credential_ref IS NOT NULL""",
                (server_id,),
            ).fetchall()
        }

    def reality_profiles(self, server_id: str) -> list[dict]:
        rows = self.db.execute(
            """SELECT p.id,p.member_id,p.server_id,p.credential_ref,m.support_id
                 FROM vpn_profiles p JOIN members m ON m.id=p.member_id
                WHERE p.server_id=? AND p.profile_kind='reality'
                  AND p.state NOT IN ('revoked','failed') AND p.credential_ref IS NOT NULL
                ORDER BY p.id""",
            (server_id,),
        ).fetchall()
        return [{"id": row[0], "member_id": row[1], "server_id": row[2],
                 "credential_ref": row[3], "support_id": row[4]} for row in rows]

    def members_missing_profile(self, server_id: str, *, limit: int = 20,
                                now: datetime | None = None) -> list[str]:
        now = now or self.now()
        rows = self.db.execute(
            """SELECT m.id FROM members m
                 JOIN access_grants g ON g.member_id=m.id AND g.server_id=? AND g.state='active'
                    AND (g.valid_until IS NULL OR g.valid_until>?)
                 LEFT JOIN vpn_profiles p ON p.member_id=m.id AND p.server_id=?
                    AND p.state NOT IN ('revoked','failed')
                WHERE m.membership_state='active' AND p.id IS NULL
                ORDER BY m.id LIMIT ?""",
            (server_id, _iso(now), server_id, max(1, min(int(limit), 100))),
        ).fetchall()
        return [row[0] for row in rows]

    def managed_profile_fingerprints(self, server_id: str) -> dict[str, str]:
        return {fingerprint: profile["state"] for fingerprint, profile in self.managed_profiles(server_id).items()}

    def profile_invariant_violations(self) -> list[dict]:
        violations = []
        for row in self.db.execute(
            """SELECT p.id,p.server_id,p.address FROM vpn_profiles p
               LEFT JOIN address_leases l ON l.profile_id=p.id
               WHERE p.state NOT IN ('revoked','failed') AND p.profile_kind='awg' AND l.profile_id IS NULL"""
        ).fetchall():
            violations.append({"code": "LIVE_PROFILE_WITHOUT_LEASE", "profile_id": row[0],
                               "server_id": row[1], "address": row[2]})
        for row in self.db.execute(
            """SELECT l.profile_id,l.server_id,l.address FROM address_leases l
               LEFT JOIN vpn_profiles p ON p.id=l.profile_id
               WHERE l.state='leased' AND (p.id IS NULL OR p.state IN ('revoked','failed'))"""
        ).fetchall():
            violations.append({"code": "LEASE_WITHOUT_LIVE_PROFILE", "profile_id": row[0],
                               "server_id": row[1], "address": row[2]})
        return violations

    def orphan_profiles_due(self, *, now: datetime | None = None, older_than_minutes: int = 30,
                            limit: int = 20) -> list[dict]:
        """Return applied peers whose one-time config was never confirmed as delivered.

        The query is deliberately read-only. Cleanup still goes through the normal idempotent
        revoke workflow, so a crashed worker can safely select the same row again.
        """
        now = now or self.now()
        cutoff = now - timedelta(minutes=max(1, older_than_minutes))
        rows = self.db.execute(
            """SELECT p.id,p.member_id,p.server_id,p.delivery_state,p.delivery_updated_at,p.created_at
                 FROM vpn_profiles p
                WHERE p.state='applied' AND p.device_id IS NULL AND p.profile_kind='awg' AND p.connection_state='never'
                  AND (
                    p.delivery_state='none'
                    OR (
                      p.delivery_state='failed'
                      AND EXISTS (
                        SELECT 1 FROM profile_delivery_attempts a
                         WHERE a.profile_id=p.id AND a.state='failed'
                           AND a.safe_code='TELEGRAM_BOT_START_REQUIRED'
                      )
                      AND NOT EXISTS (
                        SELECT 1 FROM profile_delivery_attempts a
                         WHERE a.profile_id=p.id
                           AND (a.state<>'failed' OR a.safe_code IS NULL
                                OR a.safe_code<>'TELEGRAM_BOT_START_REQUIRED')
                      )
                    )
                  )
                  AND COALESCE(p.delivery_updated_at,p.created_at)<=?
                ORDER BY COALESCE(p.delivery_updated_at,p.created_at),p.id LIMIT ?""",
            (_iso(cutoff), limit),
        ).fetchall()
        return [{"id": row[0], "member_id": row[1], "server_id": row[2],
                 "delivery_state": row[3], "delivery_updated_at": row[4], "created_at": row[5]}
                for row in rows]

    LIFECYCLE_STALE_MINUTES = 10

    def due_lifecycle_jobs(self, *, now: datetime | None = None, limit: int = 20) -> list[dict]:
        """Claim due jobs. There is no attempt limit: revocation is retried until it is confirmed.

        A job still ``running`` after ``LIFECYCLE_STALE_MINUTES`` was interrupted (restart, killed
        worker) and is claimed again; a revoke replay is idempotent.
        """
        now = now or self.now()
        # A job whose member has another job running is skipped, so old duplicates cannot fill the page.
        due = """((state IN ('pending','failed') AND due_at<=?) OR (state='running' AND updated_at<=?))
                 AND NOT EXISTS (SELECT 1 FROM access_lifecycle_jobs r WHERE r.member_id=access_lifecycle_jobs.member_id
                                 AND r.kind=access_lifecycle_jobs.kind AND r.state='running' AND r.id<>access_lifecycle_jobs.id)"""
        args = (_iso(now), _iso(now - timedelta(minutes=self.LIFECYCLE_STALE_MINUTES)))
        rows = self.db.execute(
            f"SELECT id,member_id,kind,attempts,state,due_at FROM access_lifecycle_jobs WHERE {due} ORDER BY due_at LIMIT ?",
            (*args, limit),
        ).fetchall()
        jobs = []
        for row in rows:
            # One transaction per job: databases written by older releases may hold two open jobs
            # for one member, and the second claim then violates the one-running-job index. That
            # job simply waits for the next pass instead of rolling back every other claim.
            try:
                with self.db:
                    changed = self.db.execute(
                        f"UPDATE access_lifecycle_jobs SET state='running',attempts=attempts+1,updated_at=? WHERE id=? AND {due}",
                        (_iso(now), row[0], *args),
                    ).rowcount
            except sqlite3.IntegrityError as error:
                if not _unique_conflict(error, "access_lifecycle_jobs.member_id"):
                    raise
                if row[4] == "failed":
                    self._merge_duplicate_lifecycle_job(row[0], row[1], row[2], row[5], now)
                continue
            if changed:
                jobs.append({"id": row[0], "member_id": row[1], "kind": row[2], "attempt": row[3] + 1})
        return jobs

    def _merge_duplicate_lifecycle_job(self, job_id: str, member_id: str, kind: str, due_at: str,
                                       now: datetime) -> None:
        """A failed job shadowed by a pending one: keep the pending job with the earlier due time."""
        with self.db:
            pending = self.db.execute("SELECT id,due_at FROM access_lifecycle_jobs WHERE member_id=? AND kind=? "
                                      "AND state='pending'", (member_id, kind)).fetchone()
            if pending and _dt(due_at) < _dt(pending[1]):
                self.db.execute("UPDATE access_lifecycle_jobs SET due_at=?,updated_at=? WHERE id=?",
                                (due_at, _iso(now), pending[0]))
            self.db.execute("UPDATE access_lifecycle_jobs SET state='cancelled',last_error='DUPLICATE',updated_at=? "
                            "WHERE id=? AND state='failed'", (_iso(now), job_id))

    def revoke_in_grace(self, member_id: str, now: datetime | None = None) -> bool:
        """The member has an open revoke job that is not due yet: a new leave's grace is running."""
        now = now or self.now()
        # Only a pending job is a grace. A failed one waits for its retry, and that pause must not
        # read as "the member left again", or a ban would keep its peer until the retry.
        rows = self.db.execute("SELECT state,due_at FROM access_lifecycle_jobs WHERE member_id=? "
                               "AND state IN ('pending','running')", (member_id,)).fetchall()
        if not rows or any(state == "running" or _dt(due) <= now for state, due in rows):
            return False
        return True

    def revocation_due(self, member_id: str) -> bool:
        """A revoke job may act only while the member is still out of the group."""
        row = self.db.execute("SELECT membership_state FROM members WHERE id=?", (member_id,)).fetchone()
        return bool(row) and (row[0] in {"left", "banned"} or self.explicitly_removed(member_id))

    def lifecycle_job_running(self, job_id: str) -> bool:
        row = self.db.execute("SELECT state FROM access_lifecycle_jobs WHERE id=?", (job_id,)).fetchone()
        return bool(row) and row[0] == "running"

    def keep_profile_after_cancelled_revoke(self, operation_id: str, profile_id: str, *,
                                            now: datetime | None = None) -> None:
        """The member came back and the peer is still on the server: close the removal, keep the profile."""
        now = now or self.now()
        with self.db:
            self.db.execute("UPDATE profile_operations SET state='failed',error_code='MEMBER_RETURNED',updated_at=? "
                            "WHERE id=? AND operation='revoke' AND state IN ('reserved','applying','needs_review')",
                            (_iso(now), operation_id))
            self.db.execute("UPDATE vpn_profiles SET state='applied',updated_at=? WHERE id=? "
                            "AND state IN ('revoking','needs_review')", (_iso(now), profile_id))

    def cancel_lifecycle_job(self, job_id: str, *, now: datetime | None = None) -> None:
        now = now or self.now()
        with self.db:
            self.db.execute("UPDATE access_lifecycle_jobs SET state='cancelled',updated_at=? WHERE id=? AND state='running'",
                            (_iso(now), job_id))

    def requeue_running_lifecycle_jobs(self, *, now: datetime | None = None) -> int:
        """At worker start nothing can still be running: return interrupted jobs to the queue."""
        now = now or self.now()
        with self.db:
            return self.db.execute(
                "UPDATE access_lifecycle_jobs SET state='pending',due_at=?,updated_at=? WHERE state='running'",
                (_iso(now), _iso(now)),
            ).rowcount

    def live_awg_profile_count(self, member_id: str) -> int:
        return self.db.execute(
            "SELECT count(*) FROM vpn_profiles WHERE member_id=? AND profile_kind='awg' "
            "AND state NOT IN ('revoked','failed')", (member_id,),
        ).fetchone()[0]

    def finish_lifecycle_job(self, job_id: str, *, error: str | None = None, now: datetime | None = None) -> None:
        now = now or self.now()
        with self.db:
            if error:
                row = self.db.execute("SELECT attempts FROM access_lifecycle_jobs WHERE id=?", (job_id,)).fetchone()
                delay_minutes = min(60, 2 ** min(6, max(0, (row[0] if row else 1) - 1)))
                self.db.execute(
                    "UPDATE access_lifecycle_jobs SET state='failed',last_error=?,due_at=?,updated_at=? WHERE id=? AND state='running'",
                    (error[:120], _iso(now + timedelta(minutes=delay_minutes)), _iso(now), job_id),
                )
            else:
                # A return to the group may have cancelled the job meanwhile; keep that.
                self.db.execute("UPDATE access_lifecycle_jobs SET state='completed',last_error=NULL,updated_at=? WHERE id=? AND state='running'",
                                (_iso(now), job_id))

    def reserve_profile_revoke(self, member_id: str, profile_id: str, *, idempotency_key: str,
                               now: datetime | None = None) -> dict:
        now = now or self.now()
        existing = self.db.execute(
            "SELECT o.id,o.state,p.server_id,p.public_key,p.state,p.member_id,o.operation,p.profile_kind,p.id FROM profile_operations o JOIN vpn_profiles p ON p.id=o.profile_id WHERE o.idempotency_key=?",
            (idempotency_key,),
        ).fetchone()
        if existing:
            if existing[5] != member_id or existing[6] != "revoke" or existing[8] != profile_id:
                raise ValueError("idempotency key conflict")
            if existing[7] == "reality":
                raise ValueError("reality revoke disabled")
            return {"operation_id": existing[0], "operation_state": existing[1], "server_id": existing[2],
                    "public_key": existing[3], "profile_state": existing[4], "replayed": True}
        profile = self.db.execute(
            "SELECT server_id,public_key,state,profile_kind FROM vpn_profiles WHERE id=? AND member_id=?",
            (profile_id, member_id),
        ).fetchone()
        if not profile:
            raise ValueError("profile not found")
        if profile[3] == "reality":
            raise ValueError("reality revoke disabled")
        if profile[2] in {"revoked", "failed"}:
            return {"operation_id": None, "operation_state": "completed", "server_id": profile[0],
                    "public_key": profile[1], "profile_state": profile[2], "replayed": True}
        operation_id = str(uuid.uuid4())
        with self.db:
            self.db.execute("UPDATE vpn_profiles SET state='revoking',updated_at=? WHERE id=?", (_iso(now), profile_id))
            self.db.execute(
                "INSERT INTO profile_operations(id,idempotency_key,profile_id,operation,state,created_at,updated_at) VALUES (?, ?, ?, 'revoke', 'reserved', ?, ?)",
                (operation_id, idempotency_key, profile_id, _iso(now), _iso(now)),
            )
        return {"operation_id": operation_id, "operation_state": "reserved", "server_id": profile[0],
                "public_key": profile[1], "profile_state": "revoking", "replayed": False}

    # ---------- enrollment codes ----------
    def create_enrollment(self, kind: str, capabilities: list[str], created_by: str, now: datetime | None = None, via_server_id: str | None = None) -> tuple[str, datetime]:
        now = now or self.now()
        code = secrets.token_urlsafe(24)
        expires = now + self.enrollment_ttl
        with self.db:
            self.db.execute(
                "INSERT INTO probe_enrollments(code_hash, kind, capabilities_json, expires_at, used_at, created_by_hash, created_at, via_server_id) VALUES (?, ?, ?, ?, NULL, ?, ?, ?)",
                (_sha(code), kind, json.dumps(capabilities), _iso(expires), _sha(f"{self.pepper}:{created_by}"), _iso(now), via_server_id),
            )
        return code, expires

    def consume_enrollment(self, code: str, now: datetime | None = None) -> dict | None:
        now = now or self.now()
        row = self.db.execute("SELECT kind, capabilities_json, expires_at, used_at, via_server_id FROM probe_enrollments WHERE code_hash = ?", (_sha(code),)).fetchone()
        if row is None or row[3] is not None:
            return None
        expires = _dt(row[2])
        if expires is None or expires <= now:
            return None
        with self.db:
            self.db.execute("UPDATE probe_enrollments SET used_at = ? WHERE code_hash = ?", (_iso(now), _sha(code)))
        enrollment = {"kind": row[0], "capabilities": json.loads(row[1])}
        if row[4] is not None:
            enrollment["via_server_id"] = row[4]
        return enrollment

    # ---------- probes ----------
    def register_probe(self, kind: str, capabilities: list[str], agent_version: str, now: datetime | None = None, via_server_id: str | None = None) -> tuple[str, dict]:
        now = now or self.now()
        token = secrets.token_urlsafe(32)
        public_id = f"{kind}-{uuid.uuid4().hex[:12]}"
        with self.db:
            self.db.execute(
                "INSERT INTO probes(id, public_id, kind, status, capabilities_json, token_hash, token_prefix, schema_major, agent_version, enrolled_at, last_seen_at, revoked_at, via_server_id) VALUES (?, ?, ?, 'active', ?, ?, ?, 1, ?, ?, NULL, NULL, ?)",
                (public_id, public_id, kind, json.dumps(capabilities), _sha(token), token[:6], agent_version, _iso(now), via_server_id),
            )
        return token, self.probe_summary(public_id)

    def probe_by_token(self, token: str) -> dict | None:
        row = self.db.execute("SELECT public_id, kind, status FROM probes WHERE token_hash = ?", (_sha(token),)).fetchone()
        if row is None or row[2] == "revoked":
            return None
        return self.probe_summary(row[0])

    def probe_summary(self, public_id: str) -> dict | None:
        row = self.db.execute(
            "SELECT id, public_id, kind, status, capabilities_json, agent_version, last_seen_at, via_server_id FROM probes WHERE public_id = ?", (public_id,)
        ).fetchone()
        if row is None:
            return None
        report = self.db.execute(
            "SELECT route_verified, network_type FROM probe_reports WHERE probe_id = ? ORDER BY received_at DESC LIMIT 1", (row[0],)
        ).fetchone()
        return {
            "id": row[1], "kind": row[2], "status": row[3], "last_seen_at": _iso(_dt(row[6])),
            "capabilities": json.loads(row[4] or "[]"), "agent_version": row[5],
            "route_verified": bool(report[0]) if report else None, "queued_reports": None,
            "network_type": report[1] if report else None, "via_server_id": row[7], "_internal_id": row[0],
        }

    def list_probes(self) -> list[dict]:
        rows = self.db.execute("SELECT public_id FROM probes ORDER BY enrolled_at").fetchall()
        out = []
        for (public_id,) in rows:
            summary = self.probe_summary(public_id)
            summary.pop("_internal_id", None)
            out.append(summary)
        return out

    def revoke_probe(self, public_id: str, now: datetime | None = None) -> bool:
        with self.db:
            cursor = self.db.execute(
                "UPDATE probes SET status = 'revoked', revoked_at = ? WHERE public_id = ? AND status != 'revoked'", (_iso(now or self.now()), public_id)
            )
        return cursor.rowcount > 0

    def probe_config(self, kind: str, via_server_id: str | None = None) -> dict:
        monitoring = self.config.get("monitoring") or {}
        targets = [{"id": s["id"], "checks": PROBE_CHECKS.get(kind, [])} for s in self.config.get("servers", []) if s.get("enabled", True) and s["id"] != via_server_id]
        return {"schema_version": 1, "interval_seconds": int(monitoring.get("pc_target_interval_seconds", 60)), "targets": targets}

    # ---------- reports → observations ----------
    def accept_report(self, probe: dict, payload: dict, now: datetime | None = None) -> tuple[bool, int]:
        """Store one report idempotently. Returns (duplicate, observations written)."""
        now = now or self.now()
        network = payload["network"]
        results = payload["results"]
        summary = "success" if all(r["result"] == "success" for r in results) else "failure" if any(r["result"] == "failure" for r in results) else "not_run"
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        with self.db:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO probe_reports VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (payload["report_id"], probe["_internal_id"], payload["schema_version"], payload["agent_version"], _iso(_dt(payload["observed_at"])),
                 _iso(now), network["type"], network["ip_family"], 1 if network["route_verified"] else 0, hashlib.sha256(body).digest(), summary,
                 next((r.get("not_run_reason") for r in results if r.get("not_run_reason")), None)),
            )
            if cursor.rowcount == 0:
                existing = self.db.execute("SELECT payload_hash FROM probe_reports WHERE report_id = ?", (payload["report_id"],)).fetchone()
                if existing is not None and not hmac.compare_digest(existing[0], hashlib.sha256(body).digest()):
                    raise ValueError("report_id already exists with a different payload")
                return True, 0
            known = {row[0] for row in self.db.execute("SELECT id FROM servers").fetchall()}
            observed_at = _dt(payload["observed_at"]) or now
            written = 0
            by_target: dict[str, list[dict]] = {}
            for item in results:
                by_target.setdefault(item["target_id"], []).append(item)
            for target_id, items in by_target.items():
                if target_id not in known:
                    continue  # a target that is not one of our servers is ignored, never invented
                checks = {item["check"]: item["result"] for item in items}
                ran = [item for item in items if item["result"] != "not_run"]
                if not ran:
                    result = "not_run"
                elif any(item["result"] == "failure" for item in ran):
                    result = "failure"
                else:
                    result = "success"
                control = checks.get("control_internet")
                metrics = {
                    "checks": checks,
                    "full_vpn_test": FULL_TEST_CHECKS <= set(checks),
                    "control_internet_ok": None if control is None else control == "success",
                    "route_verified": bool(network["route_verified"]),
                    "network_type": network["type"],
                }
                if probe["kind"] == "abroad":
                    metrics["via_server_id"] = probe.get("via_server_id")
                error = next((item.get("error_code") or item.get("not_run_reason") for item in items if item["result"] != "success" and (item.get("error_code") or item.get("not_run_reason"))), None)
                self.db.execute(
                    "INSERT INTO observations VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                    (str(uuid.uuid5(uuid.NAMESPACE_URL, f"report:{payload['report_id']}:{target_id}")), target_id, SOURCE_OF_PROBE.get(probe["kind"], probe["kind"]),
                     SCOPE_OF_PROBE.get(probe["kind"], "country"), _iso(observed_at), _iso(now), result, _iso(observed_at + self.freshness),
                     "sufficient" if network["route_verified"] else "partial", json.dumps(metrics, separators=(",", ":")), error, payload["report_id"]),
                )
                written += 1
            self.db.execute("UPDATE probes SET last_seen_at = ? WHERE id = ?", (_iso(now), probe["_internal_id"]))
        return False, written

    # ---------- administrator note ----------
    def put_note(self, text: str, expires_at: datetime | None, server_id: str | None, created_by_role: str, now: datetime | None = None) -> dict:
        now = now or self.now()
        note_id = str(uuid.uuid4())
        with self.db:
            self.db.execute("UPDATE admin_notes SET status = 'replaced', updated_at = ? WHERE status = 'active'", (_iso(now),))
            self.db.execute(
                "INSERT INTO admin_notes VALUES (?, ?, ?, 'active', ?, ?, ?, ?, ?)",
                (note_id, server_id, text, _iso(now), _iso(expires_at), created_by_role, _iso(now), _iso(now)),
            )
        return {"id": note_id, "server_id": server_id, "text": text, "expires_at": _iso(expires_at), "created_at": _iso(now)}

    def delete_note(self, now: datetime | None = None) -> bool:
        with self.db:
            cursor = self.db.execute("UPDATE admin_notes SET status = 'deleted', updated_at = ? WHERE status = 'active'", (_iso(now or self.now()),))
        return cursor.rowcount > 0

    def note_state(self, now: datetime | None = None) -> tuple[str, dict | None]:
        """('none', None) when nobody ever wrote a note; otherwise ('active', note) or ('cleared', None)."""
        now = now or self.now()
        if self.db.execute("SELECT count(*) FROM admin_notes").fetchone()[0] == 0:
            return "none", None
        row = self.db.execute(
            "SELECT id, server_id, text, expires_at, created_at FROM admin_notes WHERE status = 'active' AND starts_at <= ? AND (expires_at IS NULL OR expires_at > ?) ORDER BY created_at DESC LIMIT 1",
            (_iso(now), _iso(now)),
        ).fetchone()
        if row is None:
            return "cleared", None
        return "active", {"id": row[0], "server_id": row[1], "text": row[2], "expires_at": _iso(_dt(row[3])), "created_at": _iso(_dt(row[4]))}

    # ---------- audit ----------
    def audit(self, *, actor: str, role: str, action: str, target_type: str, target_id: str, result: str = "ok", details: dict | None = None, trace_id: str | None = None, now: datetime | None = None) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO audit_entries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (str(uuid.uuid4()), _sha(f"{self.pepper}:{actor}"), role, action, target_type, target_id, result, _iso(now or self.now()), trace_id or uuid.uuid4().hex, json.dumps(details or {}, separators=(",", ":"))),
            )

    # ---------- retention ----------
    def sweep(self, now: datetime | None = None) -> dict[str, int]:
        now = now or self.now()
        counts: dict[str, int] = {}
        with self.db:
            counts["sessions"] = self.db.execute("DELETE FROM web_sessions WHERE expires_at <= ? OR revoked_at IS NOT NULL", (_iso(now),)).rowcount
            counts["enrollments"] = self.db.execute("DELETE FROM probe_enrollments WHERE expires_at <= ? OR used_at IS NOT NULL", (_iso(now),)).rowcount
            horizon = _iso(now - timedelta(days=self.retention["observations_days"]))
            counts["observations"] = self.db.execute("DELETE FROM observations WHERE observed_at < ?", (horizon,)).rowcount
            counts["reports"] = self.db.execute(
                "DELETE FROM probe_reports WHERE observed_at < ? AND report_id NOT IN (SELECT probe_report_id FROM observations WHERE probe_report_id IS NOT NULL)", (horizon,)
            ).rowcount
            counts["events"] = self.db.execute("DELETE FROM events WHERE occurred_at < ?", (_iso(now - timedelta(days=self.retention["events_days"])),)).rowcount
            counts["audit"] = self.db.execute("DELETE FROM audit_entries WHERE occurred_at < ?", (_iso(now - timedelta(days=self.retention["audit_days"])),)).rowcount
            # Raw peer counters are useful for diagnostics only; daily aggregates power the dashboard.
            counts["peer_usage_samples"] = self.db.execute(
                "DELETE FROM vpn_peer_usage_samples WHERE observed_at < ?", (_iso(now - timedelta(days=7)),)
            ).rowcount
            counts["peer_usage_daily"] = self.db.execute(
                "DELETE FROM vpn_peer_usage_daily WHERE day < ?",
                ((now.astimezone(UTC).date() - timedelta(days=90)).isoformat(),),
            ).rowcount
            # Members' connection checks feed alerts and the journal; a month is enough for both.
            counts["reachability_checks"] = self.db.execute(
                "DELETE FROM reachability_checks WHERE created_at < ?", (_iso(now - timedelta(days=30)),)
            ).rowcount
        counts["analytics"] = self.analytics.delete_expired(now)
        return counts
