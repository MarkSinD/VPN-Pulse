-- Complete, non-secret inventory of VPN peers for the owner dashboard.
-- Public keys are represented only by a SHA-256 identifier and a short fingerprint.

CREATE TABLE vpn_peer_inventory (
  id TEXT PRIMARY KEY,
  server_id TEXT NOT NULL REFERENCES servers(id),
  peer_id TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  allowed_ips_json TEXT NOT NULL DEFAULT '[]',
  client_label TEXT,
  source TEXT NOT NULL CHECK (source IN ('managed','legacy')),
  state TEXT NOT NULL CHECK (state IN ('present','missing','revoked')),
  profile_id TEXT REFERENCES vpn_profiles(id),
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  missing_since TEXT,
  latest_handshake_at TEXT,
  rx_bytes INTEGER,
  tx_bytes INTEGER,
  counter_epoch INTEGER NOT NULL DEFAULT 0,
  UNIQUE(server_id, peer_id)
);
CREATE INDEX idx_peer_inventory_server_state ON vpn_peer_inventory(server_id, state);
CREATE INDEX idx_peer_inventory_fingerprint ON vpn_peer_inventory(fingerprint);

CREATE TABLE vpn_peer_assignments (
  id TEXT PRIMARY KEY,
  peer_record_id TEXT NOT NULL REFERENCES vpn_peer_inventory(id),
  member_id TEXT NOT NULL REFERENCES members(id),
  role TEXT NOT NULL CHECK (role IN ('primary','reserve','legacy')),
  method TEXT NOT NULL CHECK (method IN ('managed','manual','imported')),
  assigned_by_hash BLOB,
  assigned_at TEXT NOT NULL,
  unassigned_at TEXT
);
CREATE UNIQUE INDEX idx_peer_assignment_active
  ON vpn_peer_assignments(peer_record_id) WHERE unassigned_at IS NULL;
CREATE INDEX idx_peer_assignment_member
  ON vpn_peer_assignments(member_id, unassigned_at);

CREATE TABLE vpn_peer_usage_samples (
  peer_record_id TEXT NOT NULL REFERENCES vpn_peer_inventory(id),
  observed_at TEXT NOT NULL,
  rx_bytes INTEGER NOT NULL CHECK (rx_bytes >= 0),
  tx_bytes INTEGER NOT NULL CHECK (tx_bytes >= 0),
  rx_delta INTEGER NOT NULL CHECK (rx_delta >= 0),
  tx_delta INTEGER NOT NULL CHECK (tx_delta >= 0),
  counter_epoch INTEGER NOT NULL CHECK (counter_epoch >= 0),
  PRIMARY KEY(peer_record_id, observed_at)
);
CREATE INDEX idx_peer_usage_samples_observed ON vpn_peer_usage_samples(observed_at);

CREATE TABLE vpn_peer_usage_daily (
  peer_record_id TEXT NOT NULL REFERENCES vpn_peer_inventory(id),
  day TEXT NOT NULL,
  rx_bytes INTEGER NOT NULL DEFAULT 0 CHECK (rx_bytes >= 0),
  tx_bytes INTEGER NOT NULL DEFAULT 0 CHECK (tx_bytes >= 0),
  samples INTEGER NOT NULL DEFAULT 0 CHECK (samples >= 0),
  reset_count INTEGER NOT NULL DEFAULT 0 CHECK (reset_count >= 0),
  PRIMARY KEY(peer_record_id, day)
);
CREATE INDEX idx_peer_usage_daily_day ON vpn_peer_usage_daily(day);
