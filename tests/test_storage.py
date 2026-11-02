from pathlib import Path
import shutil

import pytest

from vpnpulse.storage import apply_migrations, connect


MIGRATIONS = Path(__file__).parents[1] / "migrations"


def test_clean_migration_and_idempotent_reapply(tmp_path):
    connection = connect(tmp_path / "test.sqlite3")
    apply_migrations(connection, MIGRATIONS)
    apply_migrations(connection, MIGRATIONS)
    tables = {
        row[0]
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"observations", "state_snapshots", "notification_queue", "product_events"} <= tables
    assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_changed_applied_migration_is_rejected(tmp_path):
    connection = connect(tmp_path / "test.sqlite3")
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    migration = migrations / "0001_test.sql"
    migration.write_text("CREATE TABLE sample(id TEXT PRIMARY KEY);", encoding="utf-8")
    apply_migrations(connection, migrations)
    migration.write_text("CREATE TABLE changed(id TEXT PRIMARY KEY);", encoding="utf-8")
    with pytest.raises(RuntimeError, match="checksum changed"):
        apply_migrations(connection, migrations)


def test_reality_migration_upgrades_release_a_and_keeps_old_profile_writes_compatible(tmp_path):
    before = tmp_path / "before"
    before.mkdir()
    for migration in MIGRATIONS.glob("[0-9][0-9][0-9][0-9]_*.sql"):
        if int(migration.name.split("_", 1)[0]) < 13:
            shutil.copy2(migration, before / migration.name)
    connection = connect(tmp_path / "upgrade.sqlite3")
    apply_migrations(connection, before)
    now = "2026-11-02T00:00:00+00:00"
    connection.execute(
        "INSERT INTO servers VALUES (?,?,?,?,?,?,?)",
        ("door", "door", "hiddify", 1, 1, now, now),
    )
    connection.execute(
        """INSERT INTO members(
             id,telegram_id_ciphertext,telegram_user_hash,display_name,username,
             membership_state,first_seen_at,last_seen_at,updated_at
           ) VALUES (?,?,?,?,?,?,?,?,?)""",
        ("member", b"ciphertext", b"hash", "Member", None, "active", now, now, now),
    )
    connection.execute(
        """INSERT INTO access_grants(
             id,member_id,server_id,state,reason,valid_until,granted_by_hash,
             created_at,updated_at,revoked_at
           ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
        ("grant", "member", "door", "active", "test", None, b"actor", now, now, None),
    )
    old_insert = """INSERT INTO vpn_profiles(
      id,member_id,server_id,grant_id,public_key,public_key_fingerprint,address,state,
      created_at,updated_at,delivered_at,first_handshake_at,revoked_at
    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"""
    connection.execute(old_insert, (
        "old-profile", "member", "door", "grant", "public-a", "fingerprint-a",
        "192.0.2.2/32", "revoked", now, now, None, None, now,
    ))
    connection.commit()

    apply_migrations(connection, MIGRATIONS)
    assert connection.execute(
        "SELECT profile_kind,credential_ref FROM vpn_profiles WHERE id='old-profile'"
    ).fetchone() == ("awg", None)
    # A Release-A rollback still writes the pre-0013 column list.  New columns
    # are additive and their defaults keep that old write path valid.
    connection.execute(old_insert, (
        "rollback-profile", "member", "door", "grant", "public-b", "fingerprint-b",
        "192.0.2.3/32", "revoked", now, now, None, None, now,
    ))
    assert connection.execute(
        "SELECT profile_kind FROM vpn_profiles WHERE id='rollback-profile'"
    ).fetchone()[0] == "awg"
    assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
