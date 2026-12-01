"""Database-backed browser credentials and device directory."""
from datetime import timedelta
import secrets
from uuid import uuid4

from vpnpulse.storage.store import _iso, _sha


class BrowserAccess:
    def __init__(self, store, server):
        self.store, self.db, self.server = store, store.db, server

    def invitation(self, member):
        token, invitation = secrets.token_urlsafe(32), str(uuid4())
        now = self.store.now()
        with self.db:
            self.db.execute("INSERT INTO invitations(id,member_id,token_hash,created_at,expires_at) "
                            "VALUES (?,?,?,?,?)", (invitation, member, _sha(token), _iso(now),
                                                   _iso(now + timedelta(hours=24))))
        return invitation, token

    def handoff(self, member, limit=5):
        """A one-time link for the phone's browser, counted apart from the bot's links; None over the limit."""
        token, invitation = secrets.token_urlsafe(32), str(uuid4())
        now = self.store.now()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            recent = self.db.execute("SELECT count(*) FROM invitations WHERE member_id=? AND source='handoff' "
                                     "AND created_at>?", (member, _iso(now - timedelta(hours=24)))).fetchone()[0]
            if recent >= limit:
                return None
            # Only the newest handoff link works; the bot's link is left alone.
            self.db.execute("UPDATE invitations SET revoked_at=? WHERE member_id=? AND source='handoff' "
                            "AND used_at IS NULL AND revoked_at IS NULL", (_iso(now), member))
            self.db.execute("INSERT INTO invitations(id,member_id,token_hash,created_at,expires_at,source) "
                            "VALUES (?,?,?,?,?,'handoff')", (invitation, member, _sha(token), _iso(now),
                                                             _iso(now + timedelta(hours=24))))
        return token

    def invited(self, token):
        row = self.db.execute("SELECT member_id FROM invitations WHERE token_hash=? AND used_at IS NULL "
                              "AND revoked_at IS NULL AND expires_at>?", (_sha(token), _iso(self.store.now()))).fetchone()
        return row[0] if row else None

    def explicitly_removed(self, member):
        return self.store.explicitly_removed(member)

    def eligible(self, member):
        row = self.db.execute("SELECT membership_state FROM members WHERE id=?", (member,)).fetchone()
        if not self.server or not row or row[0] != "active" or self.explicitly_removed(member):
            return False
        grant = self.db.execute("SELECT state,valid_until FROM access_grants WHERE member_id=? AND server_id=? "
                                "ORDER BY created_at DESC,rowid DESC LIMIT 1", (member, self.server)).fetchone()
        if grant:
            return grant[0] == "active" and (grant[1] is None or grant[1] > _iso(self.store.now()))
        denied = self.db.execute("SELECT state FROM access_requests WHERE member_id=? ORDER BY created_at DESC,"
                                 "rowid DESC LIMIT 1", (member,)).fetchone()
        return (self.store.config.get("access", {}).get("auto_grant_members") is True
                and (not denied or denied[0] != "denied"))

    def redeem(self, member, token):
        session = secrets.token_urlsafe(32)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            now = self.store.now()
            if not self.eligible(member):
                return None
            changed = self.db.execute("UPDATE invitations SET used_at=? WHERE token_hash=? AND member_id=? "
                "AND expires_at>? AND used_at IS NULL AND revoked_at IS NULL",
                (_iso(now), _sha(token), member, _iso(now))).rowcount
            if not changed:
                return None
            self.db.execute("""INSERT INTO web_sessions(id_hash,role,telegram_user_hash,created_at,expires_at,
                last_membership_check_at,member_id,auth_method) SELECT ?,'member',telegram_user_hash,?,?,?,id,
                'invitation' FROM members WHERE id=?""",
                (_sha(session), _iso(now), _iso(now + timedelta(days=30)), _iso(now), member))
        return session

    def telegram_session(self, member):
        """A session for a member who opened the account as a Telegram Mini App (signed launch data).

        Stored as an account session (auth_method 'invitation'): 'telegram' belongs to the main app's
        sessions, and the two channels must never accept each other's cookies."""
        session = secrets.token_urlsafe(32)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.eligible(member):
                return None
            now = self.store.now()
            self.db.execute("""INSERT INTO web_sessions(id_hash,role,telegram_user_hash,created_at,expires_at,
                last_membership_check_at,member_id,auth_method) SELECT ?,'member',telegram_user_hash,?,?,?,id,
                'invitation' FROM members WHERE id=?""",
                (_sha(session), _iso(now), _iso(now + timedelta(days=30)), _iso(now), member))
        return session

    def session_member(self, token):
        row = self.db.execute("SELECT member_id FROM web_sessions WHERE id_hash=? AND auth_method='invitation' "
                              "AND revoked_at IS NULL AND expires_at>?", (_sha(token), _iso(self.store.now()))).fetchone()
        return row[0] if row else None

    def ensure_grant(self, member):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.eligible(member):
                return False
            now = _iso(self.store.now())
            self.db.execute("""INSERT INTO access_grants(id,member_id,server_id,state,reason,granted_by_hash,
                created_at,updated_at) SELECT ?,?,?,'active','telegram_group_membership',?,?,?
                WHERE NOT EXISTS(SELECT 1 FROM access_grants WHERE member_id=? AND server_id=?)""",
                (str(uuid4()), member, self.server, _sha("browser-membership"), now, now, member, self.server))
        return True

    def bind_request(self, member, device, key, action):
        with self.db:
            self.db.execute("""INSERT INTO browser_requests(request_key,member_id,device_id,server_id,action)
                SELECT ?,member_id,id,?,? FROM devices WHERE id=? AND member_id=?
                ON CONFLICT(request_key) DO NOTHING""", (key, self.server, action, device, member))
            row = self.db.execute("SELECT member_id,device_id,server_id,action FROM browser_requests WHERE request_key=?",
                                  (key,)).fetchone()
        return row == (member, device, self.server, action)

    def devices(self, member):
        # `update`: a rebuilt version for new server parameters exists and was not downloaded yet.
        rows = self.db.execute("""SELECT d.id,d.name,d.revoked_at,p.id,p.state,o.id,o.state,a.id,
            p.delivered_at IS NOT NULL,
            COALESCE(a.version>1 AND a.downloaded_at IS NULL AND p.delivered_at IS NOT NULL,0)
            FROM devices d LEFT JOIN vpn_profiles p ON p.device_id=d.id AND p.server_id=?
            AND p.rowid=(SELECT MAX(q.rowid) FROM vpn_profiles q WHERE q.device_id=d.id AND q.server_id=p.server_id)
            LEFT JOIN profile_operations o ON o.profile_id=p.id AND o.operation='issue'
            LEFT JOIN profile_artifacts a ON a.profile_id=p.id AND a.state='ready'
            WHERE d.member_id=? ORDER BY d.created_at,d.id""", (self.server, member)).fetchall()
        items = [dict(zip(("id","name","revoked_at","profile_id","profile_state","operation_id",
                           "operation_state","artifact_id","downloaded","update"), row)) for row in rows]
        for item in items:
            item["downloaded"], item["update"] = bool(item["downloaded"]), bool(item["update"])
        return items

    def add_device(self, member, name):
        name = name.strip()
        if not name or len(name) > 64 or not name.isprintable():
            raise ValueError("invalid_name")
        device = str(uuid4())
        access = self.store.config.get("access", {})
        limit = access.get("browser_device_limit", 3)
        # Removed devices count here too: each removal keeps its address in quarantine, so a member
        # who adds and removes devices in a loop would otherwise empty the pool for everyone.
        daily = access.get("browser_device_daily_limit", 2 * limit)
        now = self.store.now()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            active, recent = self.db.execute(
                "SELECT COALESCE(SUM(revoked_at IS NULL),0),COALESCE(SUM(created_at>?),0) FROM devices WHERE member_id=?",
                (_iso(now - timedelta(days=1)), member)).fetchone()
            if active >= limit:
                raise ValueError("device_limit")
            if recent >= daily:
                raise ValueError("device_daily_limit")
            self.db.execute("INSERT INTO devices(id,member_id,name,created_at) VALUES (?,?,?,?)",
                            (device, member, name, _iso(now)))
        return device

    def mark_revoked(self, member, device):
        with self.db:
            return self.db.execute("UPDATE devices SET revoked_at=COALESCE(revoked_at,?) WHERE id=? AND member_id=?",
                                   (_iso(self.store.now()), device, member)).rowcount == 1
