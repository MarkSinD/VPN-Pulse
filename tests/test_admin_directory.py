from datetime import UTC, datetime, timedelta

import pytest

from vpnpulse.admin_directory import (
    DirectoryCursorError,
    activity_bucket,
    member_directory,
    peer_directory,
    traffic_bucket,
)


NOW = datetime(2026, 10, 30, 12, tzinfo=UTC)


def _member(member_id: str, name: str, state: str = "active") -> dict:
    return {
        "id": member_id,
        "display_name": name,
        "support_id": member_id.upper(),
        "membership_state": state,
        "first_seen_at": "2026-01-01T00:00:00Z",
        "profiles": [],
        "grants": [],
        "bot_contact": {"state": "ready"},
    }


def _peer(peer_id: str, *, member_id: str | None = None, server: str = "s1",
          handshake: datetime | None = None, usage: int | None = None,
          observed_days: int = 0, state: str = "present", address: str = "10.8.1.2/32") -> dict:
    return {
        "id": peer_id,
        "member_id": member_id,
        "member_display_name": member_id,
        "server_id": server,
        "fingerprint": f"fp-{peer_id}",
        "client_label": f"Key {peer_id}",
        "allowed_ips": [address],
        "source": "legacy",
        "state": state,
        "assignment_role": "legacy",
        "assignment_method": "manual" if member_id else None,
        "first_seen_at": "2026-01-01T00:00:00Z",
        "latest_handshake_at": handshake.isoformat().replace("+00:00", "Z") if handshake else None,
        "usage_30d_bytes": usage,
        "usage_observed_days": observed_days,
    }


def test_activity_and_traffic_buckets_keep_partial_coverage_explicit():
    assert activity_bucket(None, NOW) == "never"
    assert activity_bucket(NOW - timedelta(hours=2), NOW) == "24h"
    assert activity_bucket(NOW - timedelta(days=4), NOW) == "7d"
    assert activity_bucket(NOW - timedelta(days=20), NOW) == "30d"
    assert activity_bucket(NOW - timedelta(days=31), NOW) == "inactive"
    assert traffic_bucket(0, 0) == "collecting"
    assert traffic_bucket(0, 2) == "zero"
    assert traffic_bucket(1024**3 - 1, 2) == "lt_1gb"
    assert traffic_bucket(1024**3, 2) == "1_10gb"
    assert traffic_bucket(10 * 1024**3, 2) == "gt_10gb"


def test_people_presets_filters_search_and_attention_order():
    members = [_member("a", "Anna"), _member("b", "Boris"), _member("c", "Clara", "left")]
    members[1]["access_request"] = {"id": "request"}
    peers = [
        _peer("p1", member_id="a", handshake=NOW - timedelta(hours=1), usage=200, observed_days=4),
        _peer("p2", member_id="c", handshake=NOW - timedelta(days=40), usage=0, observed_days=4),
    ]
    page = member_directory(members, peers, now=NOW, params={"preset": "attention", "sort": "attention", "direction": "desc"}, limit=25, cursor=None)
    assert page["facets"] == {"all": 3, "attention": 2, "no_keys": 1, "inactive": 1, "left": 1}
    assert [item["id"] for item in page["items"]] == ["b", "c"]
    assert page["items"][0]["attention_reasons"] == ["pending_access_request", "active_member_without_key"]

    filtered = member_directory(members, peers, now=NOW, params={"q": "fp-p1", "server_id": "s1", "sort": "name", "direction": "asc"}, limit=25, cursor=None)
    assert [item["id"] for item in filtered["items"]] == ["a"]
    assert filtered["items"][0]["usage_observed_days"] == 4


def test_key_presets_conflicts_numeric_address_sort_and_cursor_guards():
    peers = [
        _peer("p10", member_id="m", handshake=NOW - timedelta(days=2), address="10.8.1.10/32"),
        _peer("p2", member_id="m", handshake=NOW - timedelta(hours=2), address="10.8.1.2/32"),
        _peer("orphan", handshake=NOW - timedelta(hours=3), address="10.8.1.50/32"),
        _peer("missing", state="missing", address="10.8.1.90/32"),
    ]
    numeric = peer_directory(peers, now=NOW, params={"sort": "address", "direction": "asc"}, limit=25, cursor=None)
    assert [item["id"] for item in numeric["items"][:2]] == ["p2", "p10"]
    assert set(numeric["items"][0]["conflict_flags"]) == {"same_server"}
    assert numeric["facets"]["active_unlinked"] == 1
    assert numeric["facets"]["problems"] == 3

    first = peer_directory(peers, now=NOW, params={"sort": "address", "direction": "asc"}, limit=2, cursor=None)
    second = peer_directory(peers, now=NOW, params={"sort": "address", "direction": "asc"}, limit=2, cursor=first["next_cursor"])
    assert {item["id"] for item in first["items"]}.isdisjoint(item["id"] for item in second["items"])

    with pytest.raises(DirectoryCursorError, match="query_mismatch"):
        peer_directory(peers, now=NOW, params={"sort": "label", "direction": "asc"}, limit=2, cursor=first["next_cursor"])

    changed = peers + [_peer("new", address="10.8.1.99/32")]
    with pytest.raises(DirectoryCursorError, match="stale"):
        peer_directory(changed, now=NOW, params={"sort": "address", "direction": "asc"}, limit=2, cursor=first["next_cursor"])

