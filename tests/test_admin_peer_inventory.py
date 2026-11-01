from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from test_api import ANALYTICS_SCHEMA, BOT_TOKEN
from vpnpulse.auth import Identity
from vpnpulse.storage import SqliteStore, apply_migrations, connect


ROOT = Path(__file__).parents[1]
NOW = datetime(2026, 10, 29, 12, tzinfo=UTC)
KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
PEER_ID = "51643eac9777b63a7b268174d1fd4276daedec9bc9ea0bc6e5abf69047bc54f6"


def store(tmp_path):
    db = connect(tmp_path / "inventory.sqlite3")
    apply_migrations(db, ROOT / "migrations")
    db.execute("INSERT INTO servers VALUES ('s1','s1','awg-host',1,1,?,?)", (NOW.isoformat(), NOW.isoformat()))
    return SqliteStore(db, analytics_schema=ANALYTICS_SCHEMA, pepper=BOT_TOKEN,
                       identity_key="test", now=lambda: NOW), db


def observed(rx=100, tx=200, handshake=0):
    base = {"peer_id": PEER_ID, "fingerprint": PEER_ID[:12], "allowed_ips": ["fd00::1/128"]}
    return {"persistent_peers": [{**base, "client_label": "old-phone"}],
            "live_peers": [{**base, "latest_handshake": handshake, "rx_bytes": rx, "tx_bytes": tx}]}


def test_inventory_tracks_reset_safe_deltas_and_missing_peers(tmp_path):
    repo, db = store(tmp_path)
    first = repo.sync_peer_inventory("s1", observed(), now=NOW)
    assert first == {"seen": 1, "inserted": 1, "updated": 0, "samples": 1, "counter_resets": 0}
    repo.sync_peer_inventory("s1", observed(160, 260), now=NOW + timedelta(minutes=5))
    usage = repo.list_peer_inventory(now=NOW + timedelta(minutes=5))["items"][0]
    assert usage["usage_30d_bytes"] == 120
    repo.sync_peer_inventory("s1", observed(10, 20), now=NOW + timedelta(minutes=10))
    detail = repo.peer_detail(usage["id"], now=NOW + timedelta(minutes=10))
    assert detail["usage"][0]["rx_bytes"] == 70
    assert detail["usage"][0]["tx_bytes"] == 80
    assert detail["usage"][0]["reset_count"] == 1
    repo.sync_peer_inventory("s1", {"persistent_peers": [], "live_peers": []}, now=NOW + timedelta(minutes=15))
    assert repo.list_peer_inventory()["items"][0]["state"] == "missing"
    assert db.execute("SELECT count(*) FROM vpn_peer_inventory").fetchone()[0] == 1


def test_manual_assignment_search_and_unlink_do_not_revoke_peer(tmp_path):
    repo, db = store(tmp_path)
    member = repo.record_membership(Identity(77, "member", username="legacy_owner", display_name="Legacy Owner"),
                                    "active", source="session", now=NOW)
    other = repo.record_membership(Identity(78, "member", display_name="Other"),
                                   "active", source="session", now=NOW)
    repo.sync_peer_inventory("s1", observed(), now=NOW)
    peer = repo.list_peer_inventory()["items"][0]
    linked = repo.assign_peer(peer["id"], member, actor="owner")
    assert linked["method"] == "manual"
    assert repo.list_peer_inventory(query="legacy_owner")["total"] == 1
    with pytest.raises(ValueError, match="already assigned"):
        repo.assign_peer(peer["id"], other, actor="owner")
    assert repo.unassign_peer(peer["id"])
    assert repo.list_peer_inventory(assignment="unlinked")["total"] == 1
    assert db.execute("SELECT state FROM vpn_peer_inventory").fetchone()[0] == "present"


def test_managed_peer_is_linked_automatically_and_cannot_be_unlinked(tmp_path):
    repo, db = store(tmp_path)
    member = repo.record_membership(Identity(88, "member"), "active", source="session", now=NOW)
    repo.grant_access(member, "s1", actor="owner", reason="test", now=NOW)
    repo.reserve_profile(member, "s1", KEY, ["fd00::1/128"], idempotency_key="managed", now=NOW)
    repo.sync_peer_inventory("s1", observed(), now=NOW)
    peer = repo.list_peer_inventory()["items"][0]
    assert peer["source"] == "managed" and peer["member_id"] == member
    with pytest.raises(ValueError, match="managed"):
        repo.unassign_peer(peer["id"])
