from pathlib import Path
from shutil import copyfile

from vpnpulse.storage import apply_migrations, connect

ROOT = Path(__file__).parents[1]


def test_upgrade_preserves_existing_profiles(tmp_path):
    old = tmp_path / "migrations"
    old.mkdir()
    for path in (ROOT / "migrations").glob("*.sql"):
        if int(path.name[:4]) <= 13:
            copyfile(path, old / path.name)
    db = connect(tmp_path / "old.db")
    apply_migrations(db, old)
    for i, kind in enumerate(("awg", "reality")):
        owner = str(i)
        db.execute("INSERT INTO members(id,telegram_id_ciphertext,telegram_user_hash,membership_state,"
                   "first_seen_at,last_seen_at,updated_at) VALUES (?,?,?,'active','t','t','t')",
                   (owner, b"x", owner.encode()))
        db.execute("INSERT INTO servers VALUES (?,?,'awg-host',1,1,'t','t')", (owner, owner))
        db.execute("INSERT INTO access_grants VALUES (?,?,?,'active','test',NULL,X'00','t','t',NULL)",
                   (owner, owner, owner))
        db.execute("INSERT INTO vpn_profiles(id,member_id,server_id,grant_id,public_key,"
                   "public_key_fingerprint,address,state,created_at,updated_at,profile_kind)"
                   " VALUES (?,?,?,?,?,?,?,'applied','t','t',?)", (*([owner] * 7), kind))
    db.commit()
    apply_migrations(db, ROOT / "migrations")
    assert db.execute("SELECT id,profile_kind,device_id FROM vpn_profiles ORDER BY id").fetchall() == [
        ("0", "awg", None), ("1", "reality", None)]
    assert not db.execute("PRAGMA foreign_key_check").fetchall()
