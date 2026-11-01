-- Independent state dimensions for the self-service profile journey.
-- Secret material (private keys, PSKs and rendered configs) must never be stored here.

ALTER TABLE members ADD COLUMN support_id TEXT;
CREATE UNIQUE INDEX idx_members_support_id ON members(support_id) WHERE support_id IS NOT NULL;

CREATE TABLE member_channels (
  member_id TEXT PRIMARY KEY REFERENCES members(id),
  bot_state TEXT NOT NULL CHECK (bot_state IN ('unknown', 'ready', 'blocked')),
  source TEXT NOT NULL CHECK (source IN ('unknown', 'bot_start', 'write_access', 'delivery_success', 'delivery_failure', 'admin_import')),
  checked_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

ALTER TABLE vpn_profiles ADD COLUMN delivery_state TEXT NOT NULL DEFAULT 'none'
  CHECK (delivery_state IN ('none', 'pending', 'succeeded', 'failed', 'unknown_legacy'));
ALTER TABLE vpn_profiles ADD COLUMN delivery_updated_at TEXT;
ALTER TABLE vpn_profiles ADD COLUMN connection_state TEXT NOT NULL DEFAULT 'never'
  CHECK (connection_state IN ('never', 'confirmed'));

CREATE TABLE profile_delivery_attempts (
  id TEXT PRIMARY KEY,
  profile_id TEXT NOT NULL REFERENCES vpn_profiles(id),
  ordinal INTEGER NOT NULL CHECK (ordinal > 0),
  state TEXT NOT NULL CHECK (state IN ('pending', 'succeeded', 'failed', 'unknown')),
  safe_code TEXT,
  telegram_message_id INTEGER,
  trace_id TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  UNIQUE(profile_id, ordinal)
);
CREATE INDEX idx_profile_delivery_attempts_profile
  ON profile_delivery_attempts(profile_id, ordinal DESC);
CREATE INDEX idx_profile_delivery_attempts_pending
  ON profile_delivery_attempts(state, started_at) WHERE state = 'pending';

CREATE TABLE registry_coverage_snapshots (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  group_member_count INTEGER NOT NULL CHECK (group_member_count >= 0),
  checked_at TEXT NOT NULL
);

-- Existing "delivered" values were written before Telegram was called, so they are not evidence.
UPDATE vpn_profiles
SET delivery_state = CASE WHEN delivered_at IS NULL THEN 'none' ELSE 'unknown_legacy' END,
    delivery_updated_at = COALESCE(delivered_at, updated_at),
    connection_state = CASE WHEN first_handshake_at IS NULL THEN 'never' ELSE 'confirmed' END,
    state = CASE WHEN state = 'delivered' THEN 'applied' ELSE state END;
