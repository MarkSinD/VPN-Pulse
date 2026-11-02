-- Durable, server-owned Reality profile artifacts.
-- Secret profile content and UUIDs are deliberately stored outside SQLite as AEAD ciphertext.

ALTER TABLE vpn_profiles ADD COLUMN profile_kind TEXT NOT NULL DEFAULT 'awg'
  CHECK (profile_kind IN ('awg', 'reality'));
ALTER TABLE vpn_profiles ADD COLUMN credential_ref TEXT;

CREATE TABLE profile_artifacts (
  id TEXT PRIMARY KEY,
  profile_id TEXT NOT NULL REFERENCES vpn_profiles(id),
  version INTEGER NOT NULL CHECK (version > 0),
  endpoint_revision TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('writing', 'ready', 'corrupt', 'superseded', 'deleted')),
  storage_key TEXT NOT NULL UNIQUE,
  sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
  size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
  filename TEXT NOT NULL,
  media_type TEXT NOT NULL,
  telegram_file_id TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(profile_id, version)
);
CREATE UNIQUE INDEX idx_profile_artifact_current
  ON profile_artifacts(profile_id) WHERE state = 'ready';

CREATE TABLE roster_snapshots (
  id TEXT PRIMARY KEY,
  state TEXT NOT NULL CHECK (state IN ('preview', 'confirmed', 'superseded')),
  known_active INTEGER NOT NULL CHECK (known_active >= 0),
  unknown_count INTEGER NOT NULL CHECK (unknown_count >= 0),
  left_count INTEGER NOT NULL CHECK (left_count >= 0),
  banned_count INTEGER NOT NULL CHECK (banned_count >= 0),
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  confirmed_at TEXT
);

CREATE TABLE roster_snapshot_members (
  snapshot_id TEXT NOT NULL REFERENCES roster_snapshots(id),
  member_id TEXT NOT NULL REFERENCES members(id),
  membership_state TEXT NOT NULL CHECK (membership_state IN ('active', 'left', 'banned', 'unknown')),
  included INTEGER NOT NULL CHECK (included IN (0, 1)),
  PRIMARY KEY (snapshot_id, member_id)
);

CREATE TABLE profile_batches (
  id TEXT PRIMARY KEY,
  server_id TEXT NOT NULL REFERENCES servers(id),
  roster_snapshot_id TEXT NOT NULL REFERENCES roster_snapshots(id),
  endpoint_revision TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'paused', 'completed', 'failed')),
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE profile_batch_items (
  batch_id TEXT NOT NULL REFERENCES profile_batches(id),
  member_id TEXT NOT NULL REFERENCES members(id),
  profile_id TEXT REFERENCES vpn_profiles(id),
  state TEXT NOT NULL CHECK (state IN ('pending', 'provisioning', 'ready', 'needs_review', 'failed', 'skipped')),
  attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  safe_error_code TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (batch_id, member_id)
);
CREATE INDEX idx_profile_batch_items_state ON profile_batch_items(batch_id, state);

CREATE TABLE owner_bundles (
  id TEXT PRIMARY KEY,
  batch_id TEXT NOT NULL REFERENCES profile_batches(id),
  state TEXT NOT NULL CHECK (state IN ('writing', 'ready', 'expired', 'deleted', 'failed')),
  storage_key TEXT,
  sha256 TEXT,
  size_bytes INTEGER,
  expires_at TEXT NOT NULL,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
