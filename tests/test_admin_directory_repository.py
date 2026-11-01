from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from test_api import ANALYTICS_SCHEMA, BOT_TOKEN
from vpnpulse.admin_directory import DirectoryCursorError
from vpnpulse.admin_directory_repository import AdminDirectoryRepository
from vpnpulse.auth import Identity
from vpnpulse.storage import SqliteStore, apply_migrations, connect


ROOT = Path(__file__).parents[1]
NOW = datetime(2026, 10, 30, 12, tzinfo=UTC)
KEY_A = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
KEY_B = "BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB="


def directory_store(tmp_path):
    db = connect(tmp_path / "directory.sqlite3")
    apply_migrations(db, ROOT / "migrations")
    db.execute("INSERT INTO servers VALUES ('s1','s1','awg-host',1,1,?,?)", (NOW.isoformat(), NOW.isoformat()))
    store = SqliteStore(db, analytics_schema=ANALYTICS_SCHEMA, pepper=BOT_TOKEN,
                        identity_key="test", now=lambda: NOW)
    directory = AdminDirectoryRepository(db, cursor_secret=BOT_TOKEN, now=lambda: NOW)
    return store, directory, db


def add_member(store, telegram_id, name):
    return store.record_membership(
        Identity(telegram_id, "member", username=name.casefold(), display_name=name),
        "active", source="session", now=NOW,
    )


def test_cursor_ignores_heartbeat_but_rejects_structural_change_and_tampering(tmp_path):
    store, directory, db = directory_store(tmp_path)
    add_member(store, 10, "Анна")
    add_member(store, 11, "Борис")
    add_member(store, 12, "Clara")

    first = directory.members(params={"sort": "name", "direction": "asc"}, limit=1, cursor=None)
    assert first["next_cursor"]
    first_id = first["items"][0]["id"]

    db.execute("UPDATE members SET last_seen_at=? WHERE id=?", ((NOW + timedelta(minutes=5)).isoformat(), first_id))
    second = directory.members(params={"sort": "name", "direction": "asc"}, limit=1,
                               cursor=first["next_cursor"])
    assert second["items"][0]["id"] != first_id
    assert second["as_of"] == first["as_of"]

    with pytest.raises(DirectoryCursorError, match="invalid"):
        directory.members(params={"sort": "name", "direction": "asc"}, limit=1,
                          cursor=first["next_cursor"][:-1] + "x")

    db.execute("UPDATE members SET display_name='Яна', name_sort_key='яна' WHERE id=?", (first_id,))
    with pytest.raises(DirectoryCursorError, match="stale"):
        directory.members(params={"sort": "name", "direction": "asc"}, limit=1,
                          cursor=first["next_cursor"])


def test_member_usage_reports_partial_coverage_across_present_keys(tmp_path):
    store, directory, _ = directory_store(tmp_path)
    member_id = add_member(store, 20, "Owner")
    persistent = [
        {"peer_id": KEY_A, "fingerprint": "a" * 12, "allowed_ips": ["fd00::2/128"], "client_label": "phone"},
        {"peer_id": KEY_B, "fingerprint": "b" * 12, "allowed_ips": ["fd00::3/128"], "client_label": "laptop"},
    ]
    live = [{**persistent[0], "latest_handshake": int(NOW.timestamp()), "rx_bytes": 100, "tx_bytes": 200}]
    store.sync_peer_inventory("s1", {"persistent_peers": persistent, "live_peers": live}, now=NOW)
    live[0] = {**live[0], "rx_bytes": 160, "tx_bytes": 260}
    store.sync_peer_inventory("s1", {"persistent_peers": persistent, "live_peers": live}, now=NOW + timedelta(minutes=5))
    peers = store.list_peer_inventory()["items"]
    for peer in peers:
        store.assign_peer(peer["id"], member_id, actor="owner")

    page = directory.members(params={"sort": "name", "direction": "asc"}, limit=25, cursor=None)
    owner = page["items"][0]
    assert owner["usage_present_peer_count"] == 2
    assert owner["usage_covered_peer_count"] == 1
    assert owner["usage_coverage_state"] == "partial"
    assert owner["traffic_bucket"] == "partial"
    usage = directory.member_usage(member_id, days=30)
    assert usage["coverage_state"] == "partial"
    assert (usage["covered_peer_count"], usage["present_peer_count"]) == (1, 2)


def test_owner_and_address_sort_have_business_null_and_numeric_order(tmp_path):
    store, directory, _ = directory_store(tmp_path)
    zoe = add_member(store, 31, "Zoe")
    anna = add_member(store, 32, "Anna")
    persistent = [
        {"peer_id": KEY_A, "fingerprint": "a" * 12, "allowed_ips": ["fd00::10/128"], "client_label": "z"},
        {"peer_id": KEY_B, "fingerprint": "b" * 12, "allowed_ips": ["fd00::2/128"], "client_label": "a"},
        {"peer_id": "CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC=", "fingerprint": "c" * 12,
         "allowed_ips": ["fd00::20/128"], "client_label": "orphan"},
    ]
    store.sync_peer_inventory("s1", {"persistent_peers": persistent, "live_peers": []}, now=NOW)
    peers = sorted(store.list_peer_inventory()["items"], key=lambda item: item["allowed_ips"][0])
    store.assign_peer(peers[0]["id"], anna, actor="owner")
    store.assign_peer(peers[1]["id"], zoe, actor="owner")

    numeric = directory.peers(params={"sort": "address", "direction": "asc"}, limit=25, cursor=None)
    assert [item["allowed_ips"][0] for item in numeric["items"]] == ["fd00::2/128", "fd00::10/128", "fd00::20/128"]
    owners = directory.peers(params={"sort": "owner", "direction": "asc"}, limit=25, cursor=None)
    assert [item["member_display_name"] for item in owners["items"]] == ["Anna", "Zoe", None]


def test_totals_and_facets_respect_advanced_filters_but_not_selected_preset(tmp_path):
    store, directory, _ = directory_store(tmp_path)
    active = add_member(store, 41, "Active")
    left = add_member(store, 42, "Left")
    store.record_membership(
        Identity(42, "member", username="left", display_name="Left"),
        "left", source="session", now=NOW,
    )
    members = directory.members(
        params={"sort": "name", "direction": "asc", "membership_state": "left", "preset": "all"},
        limit=25, cursor=None,
    )
    assert members["total"] == 1
    assert members["facets"] == {"all": 1, "attention": 0, "no_keys": 1, "inactive": 0, "left": 1}

    persistent = [
        {"peer_id": KEY_A, "fingerprint": "a" * 12, "allowed_ips": ["fd00::2/128"], "client_label": "a"},
        {"peer_id": KEY_B, "fingerprint": "b" * 12, "allowed_ips": ["fd00::3/128"], "client_label": "b"},
        {"peer_id": "CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC=", "fingerprint": "c" * 12,
         "allowed_ips": ["fd00::4/128"], "client_label": "c"},
    ]
    store.sync_peer_inventory("s1", {"persistent_peers": persistent, "live_peers": []}, now=NOW)
    peers = store.list_peer_inventory()["items"]
    store.assign_peer(peers[0]["id"], active, actor="owner")
    store.assign_peer(peers[1]["id"], left, actor="owner")

    linked = directory.peers(
        params={"sort": "address", "direction": "asc", "assignment": "linked", "preset": "all"},
        limit=25, cursor=None,
    )
    assert linked["total"] == 2
    assert linked["facets"]["all"] == 2
    assert linked["facets"]["unlinked"] == 0


def test_parallel_collector_heartbeat_and_directory_reads_are_consistent(tmp_path):
    store, directory, _ = directory_store(tmp_path)
    add_member(store, 51, "Concurrent")
    persistent = [
        {"peer_id": KEY_A, "fingerprint": "a" * 12, "allowed_ips": ["fd00::2/128"], "client_label": "phone"},
    ]

    def collect(index):
        live = [{**persistent[0], "latest_handshake": int(NOW.timestamp()),
                 "rx_bytes": 100 + index, "tx_bytes": 200 + index}]
        store.sync_peer_inventory("s1", {"persistent_peers": persistent, "live_peers": live},
                                  now=NOW + timedelta(seconds=index))

    def read(_):
        page = directory.members(params={"sort": "name", "direction": "asc"}, limit=25, cursor=None)
        return page["total"], [item["display_name"] for item in page["items"]]

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda item: collect(item) if item % 2 else read(item), range(20)))
    reads = [result for result in results if result is not None]
    assert reads and all(result == (1, ["Concurrent"]) for result in reads)


def test_assignment_change_between_peer_pages_requires_restart(tmp_path):
    store, directory, _ = directory_store(tmp_path)
    owner = add_member(store, 61, "Owner")
    persistent = [
        {"peer_id": KEY_A, "fingerprint": "a" * 12, "allowed_ips": ["fd00::2/128"], "client_label": "a"},
        {"peer_id": KEY_B, "fingerprint": "b" * 12, "allowed_ips": ["fd00::3/128"], "client_label": "b"},
    ]
    store.sync_peer_inventory("s1", {"persistent_peers": persistent, "live_peers": []}, now=NOW)
    first = directory.peers(params={"sort": "address", "direction": "asc"}, limit=1, cursor=None)
    assert first["next_cursor"]
    changed = next(peer for peer in store.list_peer_inventory()["items"] if peer["id"] != first["items"][0]["id"])
    store.assign_peer(changed["id"], owner, actor="owner")
    with pytest.raises(DirectoryCursorError, match="stale"):
        directory.peers(params={"sort": "address", "direction": "asc"}, limit=1,
                        cursor=first["next_cursor"])
