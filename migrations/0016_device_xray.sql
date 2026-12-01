-- Per-device VLESS clients for the XHTTP and Reality inbounds of an AWG host.
-- The client UUID is a credential: it lives only in the encrypted artifact store; the database keeps
-- a one-way reference (first 12 hex of sha256) and the neutral label used as the Xray "email".
CREATE TABLE device_xray (
  id TEXT PRIMARY KEY,
  device_id TEXT NOT NULL REFERENCES devices(id),
  member_id TEXT NOT NULL REFERENCES members(id),
  server_id TEXT NOT NULL,
  label TEXT NOT NULL UNIQUE,
  credential_ref TEXT NOT NULL UNIQUE,
  storage_key TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  size_bytes INTEGER NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('applying', 'active', 'removing', 'removed')),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
-- At most one live client per device and server; a removed one keeps its row for the audit trail.
CREATE UNIQUE INDEX device_xray_one_live ON device_xray(device_id, server_id) WHERE state <> 'removed';
CREATE INDEX device_xray_member_state ON device_xray(member_id, state);
