-- Where a one-time account link came from: NULL for the bot and the owner, 'handoff' for the link the
-- account opened inside Telegram gives to the phone's browser. Each kind has its own daily limit, and
-- a new link from the bot does not revoke a handoff link (and the other way round).
ALTER TABLE invitations ADD COLUMN source TEXT;
