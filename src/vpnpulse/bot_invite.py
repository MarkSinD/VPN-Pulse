"""Self-service account links through the bot.

A person writes /start to the bot in a private chat. The bot asks Telegram whether that person is in
the configured group or channel. A member gets a one-time link to the browser account in the same
private chat; anyone else, and everyone while Telegram cannot answer, gets a neutral text without the
account address. A person the registry does not know is stored only once Telegram confirms the
membership. The answer goes through the same membership rules as the site: it is dated when Telegram
was asked, a leave or a ban of a known member is recorded, and the bot never lifts a ban.
"""
from __future__ import annotations

from datetime import timedelta
from urllib.parse import urlsplit

from vpnpulse.auth import Identity
from vpnpulse.browser_access import BrowserAccess
from vpnpulse.storage.store import _iso, _sha

DAILY_LINKS = 5  # per member and 24 hours, links from the owner included
COOLDOWN_SECONDS = 30  # one Telegram question per person in this time; a burst of /start costs nothing


def account_origin(value) -> str | None:
    """The public HTTPS origin of the account, or None when it is not a bare https origin."""
    if not isinstance(value, str):
        return None
    parts = urlsplit(value)
    if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
            or parts.path not in ("", "/") or parts.query or parts.fragment):
        return None
    return f"https://{parts.netloc}"


class BotInvitations:
    def __init__(self, store, membership, server_id: str, origin: str) -> None:
        self.store, self.db, self.membership = store, store.db, membership
        self.access = BrowserAccess(store, server_id)
        self.origin = origin
        self._asked: dict[int, object] = {}
        self.cooldown = timedelta(seconds=COOLDOWN_SECONDS)

    def link_for(self, identity: Identity) -> str | None:
        """A one-time account link for a current member, or None (not a member, banned, Telegram down)."""
        user = identity.telegram_user_id
        now = self.store.now()
        last = self._asked.get(user)
        if last is not None and now - last < self.cooldown:
            return None
        self._asked[user] = now
        if len(self._asked) > 10000:
            self._asked = {k: v for k, v in self._asked.items() if now - v < self.cooldown}
        # Dated when asked and in whole seconds, like the Telegram dates of bot events: a leave that
        # happens while Telegram answers is newer than this observation and still applies.
        asked_at = now.replace(microsecond=0)
        fresh = self.membership.current_state(user)
        if fresh not in ("active", "left", "banned"):
            return None
        lookup = self.store._member_hash(user)
        row = self.db.execute("SELECT id,membership_state FROM members WHERE telegram_user_hash=?", (lookup,)).fetchone()
        if row and row[1] == "banned":
            return None  # only a bot membership event or the owner lifts a ban
        if fresh != "active":
            if row and row[1] == "active":  # a known member left or was banned: record it like the site does
                self.store.record_membership(identity, fresh, source="chat_member", expected_state="active",
                                             now=asked_at)
            return None  # a stranger who wrote to the bot is not stored
        if not row or row[1] != "active" or self.store.explicitly_removed(row[0]):
            member = self.store.record_membership(identity, "active", source="chat_member",
                                                  expected_state=row[1] if row else None, now=asked_at)
        else:
            member = row[0]
        self.store.grant_membership_access(member)
        if not self.access.eligible(member):
            return None
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            recent = self.db.execute("SELECT count(*) FROM invitations WHERE member_id=? AND source IS NULL "
                                     "AND created_at>?",
                                     (member, _iso(now - timedelta(hours=24)))).fetchone()[0]
            if recent >= DAILY_LINKS:
                return None
            self.db.execute("UPDATE invitations SET revoked_at=? WHERE member_id=? AND used_at IS NULL "
                            "AND revoked_at IS NULL AND source IS NULL", (_iso(now), member))
            _, token = self.access.invitation(member)
        return f"{self.origin}/account/#{token}"

    def undelivered(self, link: str) -> None:
        """Telegram did not take the message: the link never reached anyone, so it neither counts nor works."""
        token = link.rsplit("#", 1)[-1]
        with self.db:
            self.db.execute("DELETE FROM invitations WHERE token_hash=? AND used_at IS NULL", (_sha(token),))
