"""Filtering, sorting and stable pagination for the owner directories.

The HTTP layer validates enum values.  This module stays pure so the same rules can be exercised
without a running API and the UI never has to reconstruct member summaries from the full peer list.
"""
from __future__ import annotations

import base64
import hashlib
import json
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any, Callable


class DirectoryCursorError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


ATTENTION_WEIGHT = {
    "managed_peer_missing": 100,
    "revocation_needs_review": 95,
    "delivery_failed": 85,
    "pending_access_request": 75,
    "active_member_without_key": 70,
    "left_member_with_present_key": 65,
    "bot_not_ready_for_pending_delivery": 55,
    "inactive_review": 10,
}


def _dt(value: str | datetime | None) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def activity_bucket(value: str | datetime | None, now: datetime) -> str:
    observed = _dt(value)
    if observed is None:
        return "never"
    age = now.astimezone(UTC) - observed
    if age <= timedelta(hours=24):
        return "24h"
    if age <= timedelta(days=7):
        return "7d"
    if age <= timedelta(days=30):
        return "30d"
    return "inactive"


def traffic_bucket(value: int | None, observed_days: int) -> str:
    if not observed_days or value is None:
        return "collecting"
    if value == 0:
        return "zero"
    if value < 1024**3:
        return "lt_1gb"
    if value < 10 * 1024**3:
        return "1_10gb"
    return "gt_10gb"


def _name(item: dict) -> str:
    return str(item.get("display_name") or item.get("username") or item.get("support_id") or item.get("id") or "")


def prepare_peers(peers: list[dict], now: datetime) -> list[dict]:
    by_member_server = Counter(
        (peer.get("member_id"), peer.get("server_id"))
        for peer in peers if peer.get("member_id") and peer.get("state") == "present"
    )
    by_address = Counter(
        address for peer in peers if peer.get("state") == "present" for address in peer.get("allowed_ips", [])
    )
    result = []
    for source in peers:
        peer = dict(source)
        flags = []
        if peer.get("member_id") and by_member_server[(peer["member_id"], peer.get("server_id"))] > 1:
            flags.append("same_server")
        if any(by_address[address] > 1 for address in peer.get("allowed_ips", [])):
            flags.append("duplicate_address")
        reasons = []
        bucket = activity_bucket(peer.get("latest_handshake_at"), now)
        if peer.get("state") == "missing":
            reasons.append("peer_missing")
        if not peer.get("member_id") and bucket in {"24h", "7d"}:
            reasons.append("active_unlinked")
        if flags:
            reasons.append("conflict")
        peer["activity_bucket"] = bucket
        peer["traffic_bucket"] = traffic_bucket(peer.get("usage_30d_bytes"), int(peer.get("usage_observed_days") or 0))
        peer["conflict_flags"] = flags
        peer["attention_reasons"] = reasons
        peer["attention_score"] = (
            100 if "peer_missing" in reasons else 90 if "conflict" in reasons else
            60 if "active_unlinked" in reasons else 10 if bucket in {"inactive", "never"} else 0
        )
        result.append(peer)
    return result


def summarize_members(members: list[dict], peers: list[dict], now: datetime) -> list[dict]:
    by_member: dict[str, list[dict]] = defaultdict(list)
    for peer in peers:
        if peer.get("member_id"):
            by_member[peer["member_id"]].append(peer)
    result = []
    for source in members:
        item = dict(source)
        mine = by_member.get(item["id"], [])
        present = [peer for peer in mine if peer.get("state") == "present"]
        ready_usage = [peer for peer in present if peer.get("usage_observed_days")]
        handshakes = [_dt(peer.get("latest_handshake_at")) for peer in present]
        handshakes = [value for value in handshakes if value]
        last_activity = max(handshakes).isoformat().replace("+00:00", "Z") if handshakes else None
        reasons = []
        profiles = item.get("profiles") or []
        bot_state = (item.get("bot_contact") or {}).get("state", "unknown")
        if any(peer.get("source") == "managed" and peer.get("state") == "missing" for peer in mine):
            reasons.append("managed_peer_missing")
        if any(profile.get("state") == "needs_review" for profile in profiles):
            reasons.append("revocation_needs_review")
        if any(profile.get("delivery_state") == "failed" for profile in profiles):
            reasons.append("delivery_failed")
        if item.get("access_request"):
            reasons.append("pending_access_request")
        if item.get("membership_state") == "active" and not present:
            reasons.append("active_member_without_key")
        if item.get("membership_state") in {"left", "banned"} and present:
            reasons.append("left_member_with_present_key")
        if bot_state != "ready" and any(profile.get("delivery_state") in {"pending", "failed"} for profile in profiles):
            reasons.append("bot_not_ready_for_pending_delivery")
        bucket = activity_bucket(last_activity, now)
        first_seen_values = [_dt(peer.get("first_seen_at")) for peer in present]
        oldest_key = min((value for value in first_seen_values if value), default=None)
        if present and (bucket == "inactive" or (bucket == "never" and oldest_key and now - oldest_key > timedelta(days=7))):
            reasons.append("inactive_review")
        item.update({
            "present_key_count": len(present),
            "managed_key_count": sum(peer.get("source") == "managed" for peer in present),
            "legacy_key_count": sum(peer.get("source") == "legacy" for peer in present),
            "server_ids": sorted({peer.get("server_id") for peer in present if peer.get("server_id")}),
            "last_vpn_activity_at": last_activity,
            "activity_bucket": bucket,
            "usage_30d_bytes": sum(int(peer.get("usage_30d_bytes") or 0) for peer in ready_usage) if ready_usage else None,
            "usage_observed_days": max((int(peer.get("usage_observed_days") or 0) for peer in ready_usage), default=0),
            "attention_reasons": reasons,
            "attention_score": max((ATTENTION_WEIGHT[reason] for reason in reasons), default=0),
            "peer_search_terms": [
                value for peer in mine for value in (
                    peer.get("fingerprint"), peer.get("client_label"), *(peer.get("allowed_ips") or [])
                ) if value
            ],
        })
        result.append(item)
    return result


def _matches_query(item: dict, query: str, fields: list[str]) -> bool:
    if not query:
        return True
    needle = " ".join(query.casefold().strip().lstrip("@").split())
    values: list[str] = []
    for field in fields:
        value = item.get(field)
        if isinstance(value, list):
            values.extend(str(part or "") for part in value)
        else:
            values.append(str(value or ""))
    haystack = " ".join(values).casefold().replace("@", "")
    return needle in " ".join(haystack.split())


def _selected(value: str | None) -> set[str]:
    return {part for part in (value or "").split(",") if part}


def _sort(items: list[dict], sort: str, direction: str, keys: dict[str, Callable[[dict], Any]]) -> list[dict]:
    key = keys[sort]
    # id is a deterministic tie breaker in every ordering.  Two stable passes preserve it even for desc.
    ordered = sorted(items, key=lambda item: str(item.get("id") or ""))
    return sorted(ordered, key=key, reverse=direction == "desc")


def _encode_cursor(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> dict:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        value = json.loads(raw)
    except Exception as error:
        raise DirectoryCursorError("invalid") from error
    if not isinstance(value, dict) or not all(key in value for key in ("q", "r", "id")):
        raise DirectoryCursorError("invalid")
    return value


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()[:16]


def paginate(items: list[dict], *, limit: int, cursor: str | None, query_state: dict) -> dict:
    query_hash = _hash(query_state)
    revision = _hash(items)
    start = 0
    if cursor:
        token = _decode_cursor(cursor)
        if token["q"] != query_hash:
            raise DirectoryCursorError("query_mismatch")
        if token["r"] != revision:
            raise DirectoryCursorError("stale")
        positions = [index for index, item in enumerate(items) if item.get("id") == token["id"]]
        if not positions:
            raise DirectoryCursorError("stale")
        start = positions[0] + 1
    page = items[start:start + limit]
    next_cursor = None
    if start + limit < len(items) and page:
        next_cursor = _encode_cursor({"q": query_hash, "r": revision, "id": page[-1]["id"]})
    return {"items": page, "total": len(items), "next_cursor": next_cursor, "query_revision": revision}


def member_directory(members: list[dict], peers: list[dict], *, now: datetime, params: dict, limit: int,
                     cursor: str | None) -> dict:
    items = summarize_members(members, peers, now)
    query = params.get("q") or ""
    items = [item for item in items if _matches_query(item, query, [
        "display_name", "username", "support_id", "id", "peer_search_terms"
    ])]
    for item in items:
        item.pop("peer_search_terms", None)
    facets = {
        "all": len(items),
        "attention": sum(bool(item["attention_score"]) for item in items),
        "no_keys": sum(item["present_key_count"] == 0 for item in items),
        "inactive": sum(item["activity_bucket"] in {"inactive", "never"} and item["present_key_count"] > 0 for item in items),
        "left": sum(item.get("membership_state") in {"left", "banned"} for item in items),
    }
    preset = params.get("preset") or "all"
    if preset == "attention": items = [item for item in items if item["attention_score"]]
    elif preset == "no_keys": items = [item for item in items if item["present_key_count"] == 0]
    elif preset == "inactive": items = [item for item in items if item["activity_bucket"] in {"inactive", "never"} and item["present_key_count"] > 0]
    elif preset == "left": items = [item for item in items if item.get("membership_state") in {"left", "banned"}]
    selected = _selected(params.get("membership_state"))
    if selected: items = [item for item in items if item.get("membership_state") in selected]
    selected = _selected(params.get("attention"))
    if selected: items = [item for item in items if selected.intersection(item["attention_reasons"])]
    selected = _selected(params.get("key_count"))
    if selected:
        def key_bucket(item):
            n = item["present_key_count"]
            return "none" if n == 0 else "1" if n == 1 else "2_3" if n <= 3 else "4_plus"
        items = [item for item in items if key_bucket(item) in selected]
    selected = _selected(params.get("server_id"))
    if selected: items = [item for item in items if selected.intersection(item["server_ids"])]
    selected = _selected(params.get("bot_state"))
    if selected: items = [item for item in items if (item.get("bot_contact") or {}).get("state", "unknown") in selected]
    selected = _selected(params.get("activity"))
    if selected: items = [item for item in items if item["activity_bucket"] in selected]
    selected = _selected(params.get("source"))
    if selected:
        items = [item for item in items if ({"managed"} if item["managed_key_count"] else set()).union(
            {"legacy"} if item["legacy_key_count"] else set()).intersection(selected)]
    selected = _selected(params.get("traffic"))
    if selected:
        items = [item for item in items if traffic_bucket(item["usage_30d_bytes"], item["usage_observed_days"]) in selected]
    selected = _selected(params.get("grant_state"))
    if selected:
        def grant_states(item):
            states = {grant.get("state") for grant in item.get("grants") or []}
            return states or {"none"}
        items = [item for item in items if grant_states(item).intersection(selected)]
    sort = params.get("sort") or "attention"
    direction = params.get("direction") or ("asc" if sort == "name" else "desc")
    sort_keys = {
        "attention": lambda item: item["attention_score"],
        "last_activity": lambda item: item.get("last_vpn_activity_at") or "",
        "traffic": lambda item: item.get("usage_30d_bytes") if item.get("usage_30d_bytes") is not None else -1,
        "key_count": lambda item: item["present_key_count"],
        "name": lambda item: _name(item).casefold(),
        "first_seen": lambda item: item.get("first_seen_at") or "",
    }
    if sort == "attention":
        # Attention is descending, while equal-priority people remain alphabetical.
        items = sorted(items, key=lambda item: (_name(item).casefold(), str(item.get("id") or "")))
        items = sorted(items, key=sort_keys[sort], reverse=direction == "desc")
    else:
        items = _sort(items, sort, direction, sort_keys)
    page = paginate(items, limit=limit, cursor=cursor, query_state=params)
    page["facets"] = facets
    return page


def peer_directory(peers: list[dict], *, now: datetime, params: dict, limit: int, cursor: str | None) -> dict:
    items = prepare_peers(peers, now)
    query = params.get("q") or ""
    items = [item for item in items if _matches_query(item, query, [
        "server_id", "fingerprint", "client_label", "allowed_ips", "member_display_name",
        "member_username", "member_support_id"
    ])]
    facets = {
        "all": len(items),
        "active_unlinked": sum(not item.get("member_id") and item["activity_bucket"] in {"24h", "7d"} for item in items),
        "unlinked": sum(not item.get("member_id") and item.get("state") == "present" for item in items),
        "never": sum(item["activity_bucket"] == "never" for item in items),
        "problems": sum(bool({"peer_missing", "conflict"}.intersection(item["attention_reasons"])) for item in items),
    }
    preset = params.get("preset") or "all"
    if preset == "active_unlinked": items = [item for item in items if not item.get("member_id") and item["activity_bucket"] in {"24h", "7d"}]
    elif preset == "unlinked": items = [item for item in items if not item.get("member_id") and item.get("state") == "present"]
    elif preset == "never": items = [item for item in items if item["activity_bucket"] == "never"]
    elif preset == "problems": items = [item for item in items if {"peer_missing", "conflict"}.intersection(item["attention_reasons"])]
    selected = _selected(params.get("assignment"))
    if selected: items = [item for item in items if ("linked" if item.get("member_id") else "unlinked") in selected]
    owner = params.get("owner_id")
    if owner: items = [item for item in items if item.get("member_id") == owner]
    for param, field in (("server_id", "server_id"), ("state", "state"), ("source", "source"),
                         ("role", "assignment_role"), ("method", "assignment_method")):
        selected = _selected(params.get(param))
        if selected: items = [item for item in items if item.get(field) in selected]
    selected = _selected(params.get("activity"))
    if selected: items = [item for item in items if item["activity_bucket"] in selected]
    selected = _selected(params.get("traffic"))
    if selected: items = [item for item in items if item["traffic_bucket"] in selected]
    selected = _selected(params.get("conflict"))
    if selected: items = [item for item in items if selected.intersection(item["conflict_flags"])]
    sort = params.get("sort") or "attention"
    direction = params.get("direction") or ("asc" if sort in {"owner", "server", "label", "address"} else "desc")
    sort_keys = {
        "attention": lambda item: item["attention_score"],
        "last_handshake": lambda item: item.get("latest_handshake_at") or "",
        "traffic": lambda item: item.get("usage_30d_bytes") if item.get("usage_30d_bytes") is not None else -1,
        "owner": lambda item: str(item.get("member_display_name") or item.get("member_username") or "").casefold(),
        "server": lambda item: (str(item.get("server_id") or ""), str(item.get("client_label") or "").casefold()),
        "label": lambda item: str(item.get("client_label") or "").casefold(),
        "first_seen": lambda item: item.get("first_seen_at") or "",
        "address": lambda item: _address_key((item.get("allowed_ips") or [""])[0]),
    }
    if sort == "attention":
        # Keep the most recently active key first inside the same attention class.
        items = sorted(items, key=lambda item: (item.get("latest_handshake_at") or "", str(item.get("id") or "")), reverse=True)
        items = sorted(items, key=sort_keys[sort], reverse=direction == "desc")
    else:
        items = _sort(items, sort, direction, sort_keys)
    page = paginate(items, limit=limit, cursor=cursor, query_state=params)
    page["facets"] = facets
    return page


def _address_key(value: str) -> tuple:
    address = value.split("/", 1)[0]
    try:
        import ipaddress
        parsed = ipaddress.ip_address(address)
        return parsed.version, int(parsed)
    except ValueError:
        return 9, address
