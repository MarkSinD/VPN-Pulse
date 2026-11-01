"""SQL read model for the owner directory.

The repository owns filtering, sorting, facets and keyset pagination.  It never writes VPN
business data.  Cursors are HMAC-authenticated and carry only normalized sort values, an as-of
timestamp and the domain revisions needed by the active query.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sqlite3
import unicodedata
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from vpnpulse.admin_directory import ATTENTION_WEIGHT, DirectoryCursorError


MEMBER_ATTENTION = tuple(ATTENTION_WEIGHT)
PEER_ATTENTION = ("peer_missing", "conflict", "active_unlinked")


@dataclass(frozen=True)
class MemberDirectoryQuery:
    q: str | None = None
    preset: str = "all"
    membership_state: str | None = None
    attention: str | None = None
    key_count: str | None = None
    server_id: str | None = None
    bot_state: str | None = None
    activity: str | None = None
    source: str | None = None
    traffic: str | None = None
    grant_state: str | None = None
    sort: str = "attention"
    direction: str | None = None

    def params(self) -> dict[str, str]:
        return {key: value for key, value in asdict(self).items() if value is not None}


@dataclass(frozen=True)
class PeerDirectoryQuery:
    q: str | None = None
    preset: str = "all"
    state: str | None = None
    server_id: str | None = None
    assignment: str | None = None
    owner_id: str | None = None
    activity: str | None = None
    source: str | None = None
    role: str | None = None
    method: str | None = None
    traffic: str | None = None
    conflict: str | None = None
    sort: str = "attention"
    direction: str | None = None

    def params(self) -> dict[str, str]:
        return {key: value for key, value in asdict(self).items() if value is not None}


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _normalize(*values: object) -> str:
    parts: list[str] = []
    for value in values:
        if value is None:
            continue
        text = unicodedata.normalize("NFKC", str(value)).casefold().replace("@", " ")
        parts.extend(text.split())
    return " ".join(parts)


def _like(value: str) -> str:
    return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _csv(value: str | None) -> list[str]:
    return sorted({part for part in (value or "").split(",") if part})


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


MEMBER_COLUMNS = [
    "id", "support_id", "display_name", "username", "membership_state", "first_seen_at", "last_seen_at",
    "bot_state", "bot_source", "bot_checked_at", "present_key_count", "managed_key_count", "legacy_key_count",
    "server_ids_csv", "last_vpn_activity_at", "oldest_key_at", "usage_30d_bytes", "usage_observed_days",
    "usage_complete_days", "usage_covered_peer_count", "usage_period_start", "usage_period_end",
    "usage_coverage_state", "activity_bucket", "traffic_bucket",
    *[f"attention_{reason}" for reason in MEMBER_ATTENTION],
    "attention_score", "name_sort_key", "search_haystack",
]


PEER_COLUMNS = [
    "id", "server_id", "fingerprint", "allowed_ips_json", "client_label", "source", "state", "profile_id",
    "first_seen_at", "last_seen_at", "missing_since", "latest_handshake_at", "member_id", "assignment_role",
    "assignment_method", "member_display_name", "member_username", "member_support_id", "usage_30d_bytes",
    "usage_observed_days", "usage_period_start", "usage_period_end", "usage_coverage_state", "activity_bucket",
    "traffic_bucket", "attention_peer_missing", "attention_conflict", "attention_active_unlinked",
    "conflict_same_server", "conflict_duplicate_address", "attention_score", "server_order", "owner_sort_key",
    "label_sort_key", "address_sort_key", "search_haystack",
]


MEMBER_CTE = """
WITH
peer_usage AS (
  SELECT peer_record_id, SUM(rx_bytes + tx_bytes) AS bytes, COUNT(DISTINCT day) AS observed_days,
         MIN(day) AS period_start, MAX(day) AS period_end
  FROM vpn_peer_usage_daily WHERE day >= :since GROUP BY peer_record_id
),
active_assignment AS (
  SELECT peer_record_id, member_id, role, method FROM vpn_peer_assignments WHERE unassigned_at IS NULL
),
present_peer AS (
  SELECT a.member_id, p.id AS peer_id, p.server_id, p.source, p.first_seen_at,
         p.latest_handshake_at, p.search_text_norm, COALESCE(u.bytes, 0) AS usage_bytes,
         COALESCE(u.observed_days, 0) AS observed_days
  FROM active_assignment a JOIN vpn_peer_inventory p ON p.id=a.peer_record_id
  LEFT JOIN peer_usage u ON u.peer_record_id=p.id
  WHERE p.state='present'
),
peer_stats AS (
  SELECT member_id, COUNT(*) AS present_key_count,
         SUM(CASE WHEN source='managed' THEN 1 ELSE 0 END) AS managed_key_count,
         SUM(CASE WHEN source='legacy' THEN 1 ELSE 0 END) AS legacy_key_count,
         GROUP_CONCAT(DISTINCT server_id) AS server_ids_csv,
         MAX(latest_handshake_at) AS last_vpn_activity_at,
         MIN(first_seen_at) AS oldest_key_at,
         SUM(CASE WHEN observed_days > 0 THEN 1 ELSE 0 END) AS covered_peer_count,
         GROUP_CONCAT(search_text_norm, ' ') AS peer_search_text
  FROM present_peer GROUP BY member_id
),
member_day AS (
  SELECT pp.member_id, u.day, SUM(u.rx_bytes + u.tx_bytes) AS bytes,
         COUNT(DISTINCT pp.peer_id) AS covered_peers
  FROM present_peer pp JOIN vpn_peer_usage_daily u ON u.peer_record_id=pp.peer_id AND u.day>=:since
  GROUP BY pp.member_id, u.day
),
usage_stats AS (
  SELECT md.member_id, SUM(md.bytes) AS usage_30d_bytes, COUNT(*) AS usage_observed_days,
         SUM(CASE WHEN md.covered_peers=ps.present_key_count THEN 1 ELSE 0 END) AS usage_complete_days,
         MIN(md.day) AS usage_period_start, MAX(md.day) AS usage_period_end
  FROM member_day md JOIN peer_stats ps ON ps.member_id=md.member_id GROUP BY md.member_id
),
member_base0 AS (
  SELECT m.id, m.support_id, m.display_name, m.username, m.membership_state,
         m.first_seen_at, m.last_seen_at,
         COALESCE(ch.bot_state,'unknown') AS bot_state,
         COALESCE(ch.source,'unknown') AS bot_source, ch.checked_at AS bot_checked_at,
         COALESCE(ps.present_key_count,0) AS present_key_count,
         COALESCE(ps.managed_key_count,0) AS managed_key_count,
         COALESCE(ps.legacy_key_count,0) AS legacy_key_count,
         ps.server_ids_csv, ps.last_vpn_activity_at, ps.oldest_key_at,
         us.usage_30d_bytes, COALESCE(us.usage_observed_days,0) AS usage_observed_days,
         COALESCE(us.usage_complete_days,0) AS usage_complete_days,
         COALESCE(ps.covered_peer_count,0) AS usage_covered_peer_count,
         us.usage_period_start, us.usage_period_end,
         m.name_sort_key,
         TRIM(m.search_text_norm || ' ' || COALESCE(ps.peer_search_text,'')) AS search_haystack,
         EXISTS(SELECT 1 FROM active_assignment aa JOIN vpn_peer_inventory pi ON pi.id=aa.peer_record_id
                WHERE aa.member_id=m.id AND pi.source='managed' AND pi.state='missing') AS f_managed_missing,
         EXISTS(SELECT 1 FROM vpn_profiles vp WHERE vp.member_id=m.id AND vp.state='needs_review') AS f_needs_review,
         EXISTS(SELECT 1 FROM vpn_profiles vp WHERE vp.member_id=m.id AND vp.state NOT IN ('revoked','failed')
                  AND vp.delivery_state='failed') AS f_delivery_failed,
         EXISTS(SELECT 1 FROM access_requests ar WHERE ar.member_id=m.id AND ar.state='pending') AS f_pending_request,
         EXISTS(SELECT 1 FROM vpn_profiles vp WHERE vp.member_id=m.id AND vp.state NOT IN ('revoked','failed')
                  AND vp.delivery_state IN ('pending','failed')) AS f_pending_delivery
  FROM members m
  LEFT JOIN peer_stats ps ON ps.member_id=m.id
  LEFT JOIN usage_stats us ON us.member_id=m.id
  LEFT JOIN member_channels ch ON ch.member_id=m.id
),
member_base1 AS (
  SELECT b.*,
    CASE WHEN b.last_vpn_activity_at IS NULL THEN 'never'
         WHEN b.last_vpn_activity_at>=:cut24 THEN '24h'
         WHEN b.last_vpn_activity_at>=:cut7 THEN '7d'
         WHEN b.last_vpn_activity_at>=:cut30 THEN '30d' ELSE 'inactive' END AS activity_bucket,
    CASE WHEN b.present_key_count=0 OR b.usage_covered_peer_count=0 THEN 'collecting'
         WHEN b.usage_covered_peer_count=b.present_key_count AND b.usage_complete_days>=:window_days THEN 'complete'
         ELSE 'partial' END AS usage_coverage_state
  FROM member_base0 b
),
member_base2 AS (
  SELECT b.*,
    b.f_managed_missing AS attention_managed_peer_missing,
    b.f_needs_review AS attention_revocation_needs_review,
    b.f_delivery_failed AS attention_delivery_failed,
    b.f_pending_request AS attention_pending_access_request,
    (b.membership_state='active' AND b.present_key_count=0) AS attention_active_member_without_key,
    (b.membership_state IN ('left','banned') AND b.present_key_count>0) AS attention_left_member_with_present_key,
    (b.bot_state<>'ready' AND b.f_pending_delivery) AS attention_bot_not_ready_for_pending_delivery,
    (b.present_key_count>0 AND (b.activity_bucket='inactive' OR
      (b.activity_bucket='never' AND b.oldest_key_at IS NOT NULL AND b.oldest_key_at<:cut7))) AS attention_inactive_review,
    CASE WHEN b.usage_coverage_state='collecting' THEN 'collecting'
         WHEN b.usage_coverage_state='partial' THEN 'partial'
         WHEN COALESCE(b.usage_30d_bytes,0)=0 THEN 'zero'
         WHEN b.usage_30d_bytes<1073741824 THEN 'lt_1gb'
         WHEN b.usage_30d_bytes<10737418240 THEN '1_10gb' ELSE 'gt_10gb' END AS traffic_bucket
  FROM member_base1 b
),
member_base AS (
  SELECT b.*,
    max(CASE WHEN attention_managed_peer_missing THEN 100 ELSE 0 END,
        CASE WHEN attention_revocation_needs_review THEN 95 ELSE 0 END,
        CASE WHEN attention_delivery_failed THEN 85 ELSE 0 END,
        CASE WHEN attention_pending_access_request THEN 75 ELSE 0 END,
        CASE WHEN attention_active_member_without_key THEN 70 ELSE 0 END,
        CASE WHEN attention_left_member_with_present_key THEN 65 ELSE 0 END,
        CASE WHEN attention_bot_not_ready_for_pending_delivery THEN 55 ELSE 0 END,
        CASE WHEN attention_inactive_review THEN 10 ELSE 0 END) AS attention_score
  FROM member_base2 b
)
"""


PEER_CTE = """
WITH
peer_usage AS (
  SELECT peer_record_id, SUM(rx_bytes + tx_bytes) AS usage_30d_bytes,
         COUNT(DISTINCT day) AS usage_observed_days, MIN(day) AS usage_period_start,
         MAX(day) AS usage_period_end
  FROM vpn_peer_usage_daily WHERE day>=:since GROUP BY peer_record_id
),
active_assignment AS (
  SELECT peer_record_id, member_id, role, method FROM vpn_peer_assignments WHERE unassigned_at IS NULL
),
same_server_assignment AS (
  SELECT a.member_id,p.server_id
  FROM active_assignment a
  JOIN vpn_peer_inventory p ON p.id=a.peer_record_id
  WHERE p.state='present'
  GROUP BY a.member_id,p.server_id
  HAVING COUNT(*)>1
),
duplicate_address AS (
  SELECT j.value AS address
  FROM vpn_peer_inventory p, json_each(p.allowed_ips_json) j
  WHERE p.state='present' GROUP BY j.value HAVING COUNT(*)>1
),
peer_base0 AS (
  SELECT p.id,p.server_id,p.fingerprint,p.allowed_ips_json,p.client_label,p.source,p.state,p.profile_id,
         p.first_seen_at,p.last_seen_at,p.missing_since,p.latest_handshake_at,
         a.member_id,a.role AS assignment_role,a.method AS assignment_method,
         m.display_name AS member_display_name,m.username AS member_username,m.support_id AS member_support_id,
         u.usage_30d_bytes,COALESCE(u.usage_observed_days,0) AS usage_observed_days,
         u.usage_period_start,u.usage_period_end,
         COALESCE(s.display_order,2147483647) AS server_order,
         COALESCE(m.name_sort_key,'') AS owner_sort_key,
         COALESCE(NULLIF(TRIM(p.client_label),''),p.fingerprint) AS label_sort_key,
         p.address_sort_key,
         TRIM(p.search_text_norm || ' ' || COALESCE(m.search_text_norm,'')) AS search_haystack,
         (ssa.member_id IS NOT NULL) AS f_same_server,
         EXISTS(SELECT 1 FROM json_each(p.allowed_ips_json) own
                JOIN duplicate_address dup ON dup.address=own.value) AS f_duplicate_address
  FROM vpn_peer_inventory p
  LEFT JOIN active_assignment a ON a.peer_record_id=p.id
  LEFT JOIN same_server_assignment ssa ON ssa.member_id=a.member_id AND ssa.server_id=p.server_id
  LEFT JOIN members m ON m.id=a.member_id
  LEFT JOIN peer_usage u ON u.peer_record_id=p.id
  LEFT JOIN servers s ON s.id=p.server_id
),
peer_base1 AS (
  SELECT b.*,
    CASE WHEN b.latest_handshake_at IS NULL THEN 'never'
         WHEN b.latest_handshake_at>=:cut24 THEN '24h'
         WHEN b.latest_handshake_at>=:cut7 THEN '7d'
         WHEN b.latest_handshake_at>=:cut30 THEN '30d' ELSE 'inactive' END AS activity_bucket,
    CASE WHEN b.usage_observed_days=0 THEN 'collecting'
         WHEN b.usage_observed_days>=:window_days THEN 'complete' ELSE 'partial' END AS usage_coverage_state
  FROM peer_base0 b
),
peer_base2 AS (
  SELECT b.*,
    (b.state='missing') AS attention_peer_missing,
    (b.f_same_server OR b.f_duplicate_address) AS attention_conflict,
    (b.member_id IS NULL AND b.activity_bucket IN ('24h','7d')) AS attention_active_unlinked,
    b.f_same_server AS conflict_same_server,
    b.f_duplicate_address AS conflict_duplicate_address,
    CASE WHEN b.usage_coverage_state='collecting' THEN 'collecting'
         WHEN b.usage_coverage_state='partial' THEN 'partial'
         WHEN COALESCE(b.usage_30d_bytes,0)=0 THEN 'zero'
         WHEN b.usage_30d_bytes<1073741824 THEN 'lt_1gb'
         WHEN b.usage_30d_bytes<10737418240 THEN '1_10gb' ELSE 'gt_10gb' END AS traffic_bucket
  FROM peer_base1 b
),
peer_base AS (
  SELECT b.*,
    max(CASE WHEN attention_peer_missing THEN 100 ELSE 0 END,
        CASE WHEN attention_conflict THEN 90 ELSE 0 END,
        CASE WHEN attention_active_unlinked THEN 60 ELSE 0 END,
        CASE WHEN activity_bucket IN ('inactive','never') THEN 10 ELSE 0 END) AS attention_score
  FROM peer_base2 b
)
"""


class AdminDirectoryRepository:
    def __init__(self, connection: sqlite3.Connection, *, cursor_secret: str,
                 cursor_key_id: str = "k1", now=None) -> None:
        self.db = connection
        self.secret = hashlib.sha256(("vpn-pulse-directory:" + cursor_secret).encode()).digest()
        self.cursor_key_id = cursor_key_id
        self.now = now or (lambda: datetime.now(UTC))

    def _snapshot(self):
        method = getattr(self.db, "read_snapshot", None)
        return method() if method else nullcontext(self.db)

    @staticmethod
    def _base_params(as_of: datetime, days: int = 30) -> dict[str, Any]:
        day = as_of.astimezone(UTC).date()
        return {
            "since": (day - timedelta(days=days - 1)).isoformat(),
            "cut24": _iso(as_of - timedelta(hours=24)),
            "cut7": _iso(as_of - timedelta(days=7)),
            "cut30": _iso(as_of - timedelta(days=30)),
            "window_days": days,
        }

    @staticmethod
    def _canonical(params: dict) -> dict:
        result = {}
        for key, value in sorted(params.items()):
            if value is None or value == "":
                continue
            result[key] = ",".join(_csv(value)) if isinstance(value, str) and "," in value else value
        return result

    def _query_hash(self, entity: str, params: dict) -> str:
        raw = json.dumps({"entity": entity, "params": self._canonical(params)}, sort_keys=True,
                         separators=(",", ":")).encode()
        return hashlib.sha256(raw).hexdigest()[:20]

    def _encode(self, payload: dict) -> str:
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        body = base64.urlsafe_b64encode(raw).decode().rstrip("=")
        signature = base64.urlsafe_b64encode(hmac.new(self.secret, body.encode(), hashlib.sha256).digest()[:18]).decode().rstrip("=")
        return body + "." + signature

    def _decode(self, token: str, *, entity: str, query_hash: str) -> dict:
        if len(token) > 2048 or "." not in token:
            raise DirectoryCursorError("invalid")
        body, signature = token.rsplit(".", 1)
        expected = base64.urlsafe_b64encode(hmac.new(self.secret, body.encode(), hashlib.sha256).digest()[:18]).decode().rstrip("=")
        if not hmac.compare_digest(signature, expected):
            raise DirectoryCursorError("invalid")
        try:
            payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        except Exception as error:
            raise DirectoryCursorError("invalid") from error
        if (payload.get("v") != 2 or payload.get("kid") != self.cursor_key_id
                or payload.get("entity") != entity or not isinstance(payload.get("last"), list)):
            raise DirectoryCursorError("invalid")
        if payload.get("query_hash") != query_hash:
            raise DirectoryCursorError("query_mismatch")
        try:
            datetime.fromisoformat(str(payload["as_of"]).replace("Z", "+00:00"))
        except (KeyError, ValueError, TypeError) as error:
            raise DirectoryCursorError("invalid") from error
        return payload

    def _revision(self, scopes: set[str]) -> str:
        values = dict(self.db.execute(
            "SELECT scope,revision FROM admin_directory_revision WHERE scope IN ('structure','activity','usage')"
        ).fetchall())
        return ":".join(f"{scope[0]}{values.get(scope, 0)}" for scope in ("structure", "activity", "usage") if scope in scopes)

    @staticmethod
    def _member_scopes(params: dict) -> set[str]:
        scopes = {"structure"}
        if (params.get("sort", "attention") in {"attention", "last_activity"} or params.get("activity")
                or params.get("preset") in {"attention", "inactive"} or params.get("attention")):
            scopes.add("activity")
        if params.get("sort") == "traffic" or params.get("traffic"):
            scopes.add("usage")
        return scopes

    @staticmethod
    def _peer_scopes(params: dict) -> set[str]:
        scopes = {"structure"}
        if (params.get("sort", "attention") in {"attention", "last_handshake"} or params.get("activity")
                or params.get("preset") in {"active_unlinked", "never", "problems"}):
            scopes.add("activity")
        if params.get("sort") == "traffic" or params.get("traffic"):
            scopes.add("usage")
        return scopes

    @staticmethod
    def _add_in(conditions: list[str], values: dict[str, Any], expression: str,
                selected: list[str], prefix: str) -> None:
        if not selected:
            return
        names = []
        for index, value in enumerate(selected):
            name = f"{prefix}_{index}"
            values[name] = value
            names.append(":" + name)
        conditions.append(f"{expression} IN ({','.join(names)})")

    @staticmethod
    def _keyset(spec: list[tuple[str, str]], last: list[Any], values: dict[str, Any]) -> str:
        if len(last) != len(spec):
            raise DirectoryCursorError("invalid")
        alternatives = []
        for index, (_, direction) in enumerate(spec):
            equal = []
            for previous in range(index):
                name = f"cursor_{previous}"
                values[name] = last[previous]
                equal.append(f"_s{previous}=:{name}")
            name = f"cursor_{index}"
            values[name] = last[index]
            operator = ">" if direction == "asc" else "<"
            alternatives.append("(" + " AND ".join([*equal, f"_s{index}{operator}:{name}"]) + ")")
        return "(" + " OR ".join(alternatives) + ")"

    @staticmethod
    def _order(spec: list[tuple[str, str]]) -> str:
        return ",".join(f"_s{index} {direction.upper()}" for index, (_, direction) in enumerate(spec))

    @staticmethod
    def _select_with_sort(table: str, columns: list[str], spec: list[tuple[str, str]], where: str) -> str:
        sort_columns = ",".join(f"{expression} AS _s{index}" for index, (expression, _) in enumerate(spec))
        return f"SELECT {','.join(columns)},{sort_columns} FROM {table} WHERE {where}"

    def _member_conditions(self, params: dict, values: dict[str, Any], *, include_preset: bool = True) -> list[str]:
        conditions = ["1=1"]
        query = _normalize(params.get("q") or "")
        if query:
            values["q"] = _like(query)
            conditions.append("search_haystack LIKE :q ESCAPE '\\'")
        if include_preset:
            preset = params.get("preset") or "all"
            if preset == "attention": conditions.append("attention_score>0")
            elif preset == "no_keys": conditions.append("present_key_count=0")
            elif preset == "inactive": conditions.append("present_key_count>0 AND activity_bucket IN ('inactive','never')")
            elif preset == "left": conditions.append("membership_state IN ('left','banned')")
        self._add_in(conditions, values, "membership_state", _csv(params.get("membership_state")), "membership")
        selected_attention = _csv(params.get("attention"))
        if selected_attention:
            conditions.append("(" + " OR ".join(f"attention_{reason}=1" for reason in selected_attention) + ")")
        buckets = _csv(params.get("key_count"))
        key_parts = []
        if "none" in buckets: key_parts.append("present_key_count=0")
        if "1" in buckets: key_parts.append("present_key_count=1")
        if "2_3" in buckets: key_parts.append("present_key_count BETWEEN 2 AND 3")
        if "4_plus" in buckets: key_parts.append("present_key_count>=4")
        if key_parts: conditions.append("(" + " OR ".join(key_parts) + ")")
        servers = _csv(params.get("server_id"))
        if servers:
            names = []
            for index, value in enumerate(servers):
                name = f"member_server_{index}"; values[name] = value; names.append(":" + name)
            conditions.append("EXISTS(SELECT 1 FROM present_peer ppx WHERE ppx.member_id=member_base.id "
                              f"AND ppx.server_id IN ({','.join(names)}))")
        self._add_in(conditions, values, "bot_state", _csv(params.get("bot_state")), "bot")
        self._add_in(conditions, values, "activity_bucket", _csv(params.get("activity")), "activity")
        sources = _csv(params.get("source"))
        source_parts = []
        if "managed" in sources: source_parts.append("managed_key_count>0")
        if "legacy" in sources: source_parts.append("legacy_key_count>0")
        if source_parts: conditions.append("(" + " OR ".join(source_parts) + ")")
        self._add_in(conditions, values, "traffic_bucket", _csv(params.get("traffic")), "traffic")
        grants = _csv(params.get("grant_state"))
        grant_parts = []
        real = [state for state in grants if state != "none"]
        if real:
            names = []
            for index, state in enumerate(real):
                name = f"grant_{index}"; values[name] = state; names.append(":" + name)
            grant_parts.append("EXISTS(SELECT 1 FROM access_grants ag WHERE ag.member_id=member_base.id "
                               f"AND ag.state IN ({','.join(names)}))")
        if "none" in grants:
            grant_parts.append("NOT EXISTS(SELECT 1 FROM access_grants ag WHERE ag.member_id=member_base.id)")
        if grant_parts: conditions.append("(" + " OR ".join(grant_parts) + ")")
        return conditions

    @staticmethod
    def _member_preset_condition(params: dict) -> str:
        preset = params.get("preset") or "all"
        return {
            "attention": "attention_score>0",
            "no_keys": "present_key_count=0",
            "inactive": "present_key_count>0 AND activity_bucket IN ('inactive','never')",
            "left": "membership_state IN ('left','banned')",
        }.get(preset, "1=1")

    @staticmethod
    def _member_sort(params: dict) -> tuple[str, str, list[tuple[str, str]]]:
        sort = params.get("sort") or "attention"
        direction = params.get("direction") or ("asc" if sort == "name" else "desc")
        specs = {
            "attention": [("attention_score", direction), ("name_sort_key", "asc"), ("id", "asc")],
            "last_activity": [("CASE WHEN last_vpn_activity_at IS NULL THEN 1 ELSE 0 END", "asc"),
                              ("COALESCE(last_vpn_activity_at,'')", direction), ("name_sort_key", "asc"), ("id", "asc")],
            "traffic": [("CASE WHEN usage_30d_bytes IS NULL THEN 1 ELSE 0 END", "asc"),
                        ("COALESCE(usage_30d_bytes,0)", direction), ("name_sort_key", "asc"), ("id", "asc")],
            "key_count": [("present_key_count", direction), ("name_sort_key", "asc"), ("id", "asc")],
            "name": [("name_sort_key", direction), ("id", "asc")],
            "first_seen": [("first_seen_at", direction), ("id", "asc")],
        }
        return sort, direction, specs[sort]

    def members(self, *, params: dict | MemberDirectoryQuery, limit: int, cursor: str | None) -> dict:
        if isinstance(params, MemberDirectoryQuery):
            params = params.params()
        query_hash = self._query_hash("member", params)
        token = self._decode(cursor, entity="member", query_hash=query_hash) if cursor else None
        as_of = (datetime.fromisoformat(token["as_of"].replace("Z", "+00:00")) if token else self.now()).astimezone(UTC)
        _, _, spec = self._member_sort(params)
        scopes = self._member_scopes(params)
        with self._snapshot():
            revision = self._revision(scopes)
            if token and token.get("revision") != revision:
                raise DirectoryCursorError("stale")
            values = self._base_params(as_of)
            facet_where = " AND ".join(self._member_conditions(params, values, include_preset=False))
            preset_condition = self._member_preset_condition(params)
            select = self._select_with_sort("filtered", MEMBER_COLUMNS, spec, preset_condition)
            cursor_where = "1=1"
            if token:
                cursor_where = self._keyset(spec, token["last"], values)
            sql = MEMBER_CTE + f""",
              filtered AS MATERIALIZED (SELECT * FROM member_base WHERE {facet_where}),
              facets AS (
                SELECT SUM(CASE WHEN {preset_condition} THEN 1 ELSE 0 END) AS _total,
                  SUM(CASE WHEN attention_score>0 THEN 1 ELSE 0 END) AS _attention,
                  SUM(CASE WHEN present_key_count=0 THEN 1 ELSE 0 END) AS _no_keys,
                  SUM(CASE WHEN present_key_count>0 AND activity_bucket IN ('inactive','never') THEN 1 ELSE 0 END) AS _inactive,
                  SUM(CASE WHEN membership_state IN ('left','banned') THEN 1 ELSE 0 END) AS _left
                FROM filtered
              ),
              ordered AS ({select})
              SELECT ordered.*,facets.* FROM ordered CROSS JOIN facets
              WHERE {cursor_where} ORDER BY {self._order(spec)} LIMIT :page_limit"""
            values["page_limit"] = limit + 1
            rows = self.db.execute(sql, values).fetchall()
            facet_offset = len(MEMBER_COLUMNS) + len(spec)
            if rows:
                facets_row = rows[0][facet_offset:facet_offset + 5]
            else:
                facets_row = self.db.execute(MEMBER_CTE + f""",
                  filtered AS MATERIALIZED (SELECT * FROM member_base WHERE {facet_where})
                  SELECT SUM(CASE WHEN {preset_condition} THEN 1 ELSE 0 END),
                    SUM(CASE WHEN attention_score>0 THEN 1 ELSE 0 END),
                    SUM(CASE WHEN present_key_count=0 THEN 1 ELSE 0 END),
                    SUM(CASE WHEN present_key_count>0 AND activity_bucket IN ('inactive','never') THEN 1 ELSE 0 END),
                    SUM(CASE WHEN membership_state IN ('left','banned') THEN 1 ELSE 0 END)
                  FROM filtered""", values).fetchone()
            total = facets_row[0] or 0
            items = [self._member_item(dict(zip(MEMBER_COLUMNS, row[:len(MEMBER_COLUMNS)]))) for row in rows[:limit]]
            self._hydrate_members(items)
            next_cursor = None
            if len(rows) > limit and items:
                last_row = rows[limit - 1]
                last_values = list(last_row[len(MEMBER_COLUMNS):len(MEMBER_COLUMNS) + len(spec)])
                next_cursor = self._encode({"v": 2, "kid": self.cursor_key_id, "entity": "member", "query_hash": query_hash,
                                            "as_of": _iso(as_of), "revision": revision, "last": last_values})
        facets = {"all": facets_row[0] or 0, "attention": facets_row[1] or 0,
                  "no_keys": facets_row[2] or 0, "inactive": facets_row[3] or 0,
                  "left": facets_row[4] or 0}
        return {"items": items, "total": total, "next_cursor": next_cursor, "facets": facets,
                "query_revision": revision, "as_of": _iso(as_of)}

    @staticmethod
    def _member_item(row: dict) -> dict:
        reasons = [reason for reason in MEMBER_ATTENTION if row.pop(f"attention_{reason}")]
        item = {
            "id": row["id"], "support_id": row["support_id"], "display_name": row["display_name"],
            "username": row["username"], "membership_state": row["membership_state"],
            "first_seen_at": row["first_seen_at"], "last_seen_at": row["last_seen_at"],
            "bot_contact": {"state": row["bot_state"], "source": row["bot_source"],
                            "checked_at": row["bot_checked_at"]},
            "grants": [], "profiles": [], "access_request": None,
            "present_key_count": row["present_key_count"], "managed_key_count": row["managed_key_count"],
            "legacy_key_count": row["legacy_key_count"],
            "server_ids": sorted(filter(None, (row["server_ids_csv"] or "").split(","))),
            "last_vpn_activity_at": row["last_vpn_activity_at"], "activity_bucket": row["activity_bucket"],
            "usage_30d_bytes": row["usage_30d_bytes"], "usage_observed_days": row["usage_observed_days"],
            "usage_complete_days": row["usage_complete_days"],
            "usage_covered_peer_count": row["usage_covered_peer_count"],
            "usage_present_peer_count": row["present_key_count"],
            "usage_period_start": row["usage_period_start"], "usage_period_end": row["usage_period_end"],
            "usage_coverage_state": row["usage_coverage_state"], "traffic_bucket": row["traffic_bucket"],
            "attention_score": row["attention_score"], "attention_reasons": reasons,
        }
        return item

    def _hydrate_members(self, items: list[dict]) -> None:
        if not items:
            return
        ids = [item["id"] for item in items]
        by_id = {item["id"]: item for item in items}
        placeholders = ",".join("?" for _ in ids)
        for row in self.db.execute(
            f"SELECT member_id,bot_state,source,checked_at FROM member_channels WHERE member_id IN ({placeholders})", ids
        ).fetchall():
            by_id[row[0]]["bot_contact"] = {"state": row[1], "source": row[2], "checked_at": row[3]}
        for row in self.db.execute(
            f"SELECT id,member_id,server_id,state,valid_until,reason FROM access_grants "
            f"WHERE member_id IN ({placeholders}) ORDER BY server_id", ids
        ).fetchall():
            by_id[row[1]]["grants"].append({"id": row[0], "server_id": row[2], "state": row[3],
                                             "valid_until": row[4], "reason": row[5]})
        for row in self.db.execute(
            f"SELECT id,member_id,server_id,address,state,created_at,first_handshake_at,delivery_state,"
            f"connection_state,delivery_updated_at FROM vpn_profiles WHERE member_id IN ({placeholders}) "
            "AND state NOT IN ('revoked','failed') ORDER BY created_at DESC", ids
        ).fetchall():
            by_id[row[1]]["profiles"].append({
                "id": row[0], "server_id": row[2], "address": row[3], "state": row[4], "created_at": row[5],
                "first_handshake_at": row[6], "delivery_state": row[7], "connection_state": row[8],
                "delivery_updated_at": row[9], "recovery_action": _recovery_action(row[4], row[7], row[8]),
            })
        for row in self.db.execute(
            f"SELECT member_id,id,state,created_at FROM access_requests WHERE member_id IN ({placeholders}) "
            "AND state='pending' ORDER BY created_at", ids
        ).fetchall():
            by_id[row[0]]["access_request"] = {"id": row[1], "state": row[2], "created_at": row[3]}

    def member(self, member_id: str) -> dict | None:
        return self._member_by_id(member_id)

    def _member_by_id(self, member_id: str) -> dict | None:
        as_of = self.now().astimezone(UTC)
        values = self._base_params(as_of); values["member_id"] = member_id
        row = self.db.execute(
            MEMBER_CTE + f"SELECT {','.join(MEMBER_COLUMNS)} FROM member_base WHERE id=:member_id", values
        ).fetchone()
        if not row:
            return None
        item = self._member_item(dict(zip(MEMBER_COLUMNS, row)))
        self._hydrate_members([item])
        return item

    def member_usage(self, member_id: str, *, days: int) -> dict:
        as_of = self.now().astimezone(UTC)
        since = (as_of.date() - timedelta(days=max(0, days - 1))).isoformat()
        peers = self.db.execute(
            """SELECT p.id FROM vpn_peer_assignments a JOIN vpn_peer_inventory p ON p.id=a.peer_record_id
               WHERE a.member_id=? AND a.unassigned_at IS NULL AND p.state='present'""", (member_id,)
        ).fetchall()
        peer_count = len(peers)
        rows = self.db.execute(
            """SELECT u.day,SUM(u.rx_bytes),SUM(u.tx_bytes),COUNT(DISTINCT p.id)
               FROM vpn_peer_assignments a JOIN vpn_peer_inventory p ON p.id=a.peer_record_id
               JOIN vpn_peer_usage_daily u ON u.peer_record_id=p.id
               WHERE a.member_id=? AND a.unassigned_at IS NULL AND p.state='present' AND u.day>=?
               GROUP BY u.day ORDER BY u.day""", (member_id, since)
        ).fetchall()
        covered = self.db.execute(
            """SELECT COUNT(DISTINCT p.id) FROM vpn_peer_assignments a
               JOIN vpn_peer_inventory p ON p.id=a.peer_record_id
               JOIN vpn_peer_usage_daily u ON u.peer_record_id=p.id AND u.day>=?
               WHERE a.member_id=? AND a.unassigned_at IS NULL AND p.state='present'""", (since, member_id)
        ).fetchone()[0]
        complete_days = sum(1 for row in rows if row[3] == peer_count and peer_count > 0)
        coverage = ("collecting" if not rows or not covered else
                    "complete" if covered == peer_count and complete_days >= days else "partial")
        items = [{"day": row[0], "rx_bytes": row[1], "tx_bytes": row[2]} for row in rows]
        return {"range_days": days, "state": "ready" if rows else "collecting", "coverage_state": coverage,
                "observed_days": len(rows), "complete_days": complete_days,
                "covered_peer_count": covered, "present_peer_count": peer_count,
                "period_start": rows[0][0] if rows else None, "period_end": rows[-1][0] if rows else None,
                "items": items, "rx_bytes": sum(row[1] for row in rows) if rows else None,
                "tx_bytes": sum(row[2] for row in rows) if rows else None,
                "total_bytes": sum(row[1] + row[2] for row in rows) if rows else None}

    def _peer_conditions(self, params: dict, values: dict[str, Any], *, include_preset: bool = True) -> list[str]:
        conditions = ["1=1"]
        query = _normalize(params.get("q") or "")
        if query:
            values["q"] = _like(query); conditions.append("search_haystack LIKE :q ESCAPE '\\'")
        if include_preset:
            preset = params.get("preset") or "all"
            if preset == "active_unlinked": conditions.append("attention_active_unlinked=1")
            elif preset == "unlinked": conditions.append("member_id IS NULL AND state='present'")
            elif preset == "never": conditions.append("activity_bucket='never'")
            elif preset == "problems": conditions.append("attention_peer_missing=1 OR attention_conflict=1")
        assignment = _csv(params.get("assignment"))
        parts = []
        if "linked" in assignment: parts.append("member_id IS NOT NULL")
        if "unlinked" in assignment: parts.append("member_id IS NULL")
        if parts: conditions.append("(" + " OR ".join(parts) + ")")
        if params.get("owner_id"):
            values["owner_id"] = params["owner_id"]; conditions.append("member_id=:owner_id")
        for param, field in (("server_id", "server_id"), ("state", "state"), ("source", "source"),
                             ("role", "assignment_role"), ("method", "assignment_method"),
                             ("activity", "activity_bucket"), ("traffic", "traffic_bucket")):
            self._add_in(conditions, values, field, _csv(params.get(param)), "peer_" + param)
        conflicts = _csv(params.get("conflict"))
        conflict_parts = []
        if "same_server" in conflicts: conflict_parts.append("conflict_same_server=1")
        if "duplicate_address" in conflicts: conflict_parts.append("conflict_duplicate_address=1")
        if conflict_parts: conditions.append("(" + " OR ".join(conflict_parts) + ")")
        return conditions

    @staticmethod
    def _peer_preset_condition(params: dict) -> str:
        preset = params.get("preset") or "all"
        return {
            "active_unlinked": "attention_active_unlinked=1",
            "unlinked": "member_id IS NULL AND state='present'",
            "never": "activity_bucket='never'",
            "problems": "attention_peer_missing=1 OR attention_conflict=1",
        }.get(preset, "1=1")

    @staticmethod
    def _peer_sort(params: dict) -> tuple[str, str, list[tuple[str, str]]]:
        sort = params.get("sort") or "attention"
        direction = params.get("direction") or ("asc" if sort in {"owner", "server", "label", "address"} else "desc")
        specs = {
            "attention": [("attention_score", direction),
                          ("CASE WHEN latest_handshake_at IS NULL THEN 1 ELSE 0 END", "asc"),
                          ("COALESCE(latest_handshake_at,'')", "desc"), ("id", "asc")],
            "last_handshake": [("CASE WHEN latest_handshake_at IS NULL THEN 1 ELSE 0 END", "asc"),
                               ("COALESCE(latest_handshake_at,'')", direction), ("id", "asc")],
            "traffic": [("CASE WHEN usage_30d_bytes IS NULL THEN 1 ELSE 0 END", "asc"),
                        ("COALESCE(usage_30d_bytes,0)", direction), ("id", "asc")],
            "owner": [("CASE WHEN member_id IS NULL THEN 1 ELSE 0 END", "asc"),
                      ("owner_sort_key", direction), ("id", "asc")],
            "server": [("server_order", direction), ("label_sort_key", "asc"), ("id", "asc")],
            "label": [("CASE WHEN client_label IS NULL OR TRIM(client_label)='' THEN 1 ELSE 0 END", "asc"),
                      ("label_sort_key", direction), ("id", "asc")],
            "first_seen": [("first_seen_at", direction), ("id", "asc")],
            "address": [("CASE WHEN address_sort_key='9:' THEN 1 ELSE 0 END", "asc"),
                        ("address_sort_key", direction), ("id", "asc")],
        }
        return sort, direction, specs[sort]

    def peers(self, *, params: dict | PeerDirectoryQuery, limit: int, cursor: str | None) -> dict:
        if isinstance(params, PeerDirectoryQuery):
            params = params.params()
        query_hash = self._query_hash("peer", params)
        token = self._decode(cursor, entity="peer", query_hash=query_hash) if cursor else None
        as_of = (datetime.fromisoformat(token["as_of"].replace("Z", "+00:00")) if token else self.now()).astimezone(UTC)
        _, _, spec = self._peer_sort(params)
        scopes = self._peer_scopes(params)
        with self._snapshot():
            revision = self._revision(scopes)
            if token and token.get("revision") != revision:
                raise DirectoryCursorError("stale")
            values = self._base_params(as_of)
            facet_where = " AND ".join(self._peer_conditions(params, values, include_preset=False))
            preset_condition = self._peer_preset_condition(params)
            select = self._select_with_sort("filtered", PEER_COLUMNS, spec, preset_condition)
            cursor_where = "1=1"
            if token:
                cursor_where = self._keyset(spec, token["last"], values)
            sql = PEER_CTE + f""",
              filtered AS MATERIALIZED (SELECT * FROM peer_base WHERE {facet_where}),
              facets AS (
                SELECT SUM(CASE WHEN {preset_condition} THEN 1 ELSE 0 END) AS _total,
                  SUM(CASE WHEN attention_active_unlinked THEN 1 ELSE 0 END) AS _active_unlinked,
                  SUM(CASE WHEN member_id IS NULL AND state='present' THEN 1 ELSE 0 END) AS _unlinked,
                  SUM(CASE WHEN activity_bucket='never' THEN 1 ELSE 0 END) AS _never,
                  SUM(CASE WHEN attention_peer_missing OR attention_conflict THEN 1 ELSE 0 END) AS _problems
                FROM filtered
              ),
              ordered AS ({select})
              SELECT ordered.*,facets.* FROM ordered CROSS JOIN facets
              WHERE {cursor_where} ORDER BY {self._order(spec)} LIMIT :page_limit"""
            values["page_limit"] = limit + 1
            rows = self.db.execute(sql, values).fetchall()
            facet_offset = len(PEER_COLUMNS) + len(spec)
            if rows:
                facets_row = rows[0][facet_offset:facet_offset + 5]
            else:
                facets_row = self.db.execute(PEER_CTE + f""",
                  filtered AS MATERIALIZED (SELECT * FROM peer_base WHERE {facet_where})
                  SELECT SUM(CASE WHEN {preset_condition} THEN 1 ELSE 0 END),
                    SUM(CASE WHEN attention_active_unlinked THEN 1 ELSE 0 END),
                    SUM(CASE WHEN member_id IS NULL AND state='present' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN activity_bucket='never' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN attention_peer_missing OR attention_conflict THEN 1 ELSE 0 END)
                  FROM filtered""", values).fetchone()
            total = facets_row[0] or 0
            items = [self._peer_item(dict(zip(PEER_COLUMNS, row[:len(PEER_COLUMNS)]))) for row in rows[:limit]]
            next_cursor = None
            if len(rows) > limit and items:
                last_row = rows[limit - 1]
                last_values = list(last_row[len(PEER_COLUMNS):len(PEER_COLUMNS) + len(spec)])
                next_cursor = self._encode({"v": 2, "kid": self.cursor_key_id, "entity": "peer", "query_hash": query_hash,
                                            "as_of": _iso(as_of), "revision": revision, "last": last_values})
        facets = {"all": facets_row[0] or 0, "active_unlinked": facets_row[1] or 0,
                  "unlinked": facets_row[2] or 0, "never": facets_row[3] or 0,
                  "problems": facets_row[4] or 0}
        return {"items": items, "total": total, "next_cursor": next_cursor, "facets": facets,
                "query_revision": revision, "as_of": _iso(as_of)}

    @staticmethod
    def _peer_item(row: dict) -> dict:
        reasons = []
        if row["attention_peer_missing"]: reasons.append("peer_missing")
        if row["attention_conflict"]: reasons.append("conflict")
        if row["attention_active_unlinked"]: reasons.append("active_unlinked")
        conflicts = []
        if row["conflict_same_server"]: conflicts.append("same_server")
        if row["conflict_duplicate_address"]: conflicts.append("duplicate_address")
        return {
            "id": row["id"], "server_id": row["server_id"], "fingerprint": row["fingerprint"],
            "allowed_ips": json.loads(row["allowed_ips_json"] or "[]"), "client_label": row["client_label"],
            "source": row["source"], "state": row["state"], "profile_id": row["profile_id"],
            "first_seen_at": row["first_seen_at"], "last_seen_at": row["last_seen_at"],
            "missing_since": row["missing_since"], "latest_handshake_at": row["latest_handshake_at"],
            "member_id": row["member_id"], "assignment_role": row["assignment_role"],
            "assignment_method": row["assignment_method"], "member_display_name": row["member_display_name"],
            "member_username": row["member_username"], "member_support_id": row["member_support_id"],
            "usage_30d_bytes": row["usage_30d_bytes"], "usage_observed_days": row["usage_observed_days"],
            "usage_period_start": row["usage_period_start"], "usage_period_end": row["usage_period_end"],
            "usage_coverage_state": row["usage_coverage_state"], "usage_state": (
                "collecting" if row["usage_coverage_state"] == "collecting" else "ready"),
            "activity_bucket": row["activity_bucket"], "traffic_bucket": row["traffic_bucket"],
            "attention_score": row["attention_score"], "attention_reasons": reasons,
            "conflict_flags": conflicts,
        }

    def peer(self, peer_id: str) -> dict | None:
        as_of = self.now().astimezone(UTC)
        values = self._base_params(as_of); values["peer_id"] = peer_id
        row = self.db.execute(
            PEER_CTE + f"SELECT {','.join(PEER_COLUMNS)} FROM peer_base WHERE id=:peer_id", values
        ).fetchone()
        if not row:
            return None
        item = self._peer_item(dict(zip(PEER_COLUMNS, row)))
        usage = self.db.execute(
            "SELECT day,rx_bytes,tx_bytes,samples,reset_count FROM vpn_peer_usage_daily "
            "WHERE peer_record_id=? ORDER BY day DESC LIMIT 90", (peer_id,)
        ).fetchall()
        return {**item, "usage": [{"day": row[0], "rx_bytes": row[1], "tx_bytes": row[2],
                                    "samples": row[3], "reset_count": row[4]} for row in usage]}
