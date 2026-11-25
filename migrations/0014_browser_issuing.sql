BEGIN IMMEDIATE;
CREATE TABLE devices (
  id TEXT PRIMARY KEY, member_id TEXT NOT NULL REFERENCES members(id),
  name TEXT NOT NULL CHECK(length(trim(name)) BETWEEN 1 AND 64),
  created_at TEXT NOT NULL, revoked_at TEXT, UNIQUE(id, member_id)
);
CREATE INDEX idx_devices_owner ON devices(member_id, revoked_at);
CREATE TABLE browser_requests (
  request_key TEXT PRIMARY KEY, member_id TEXT NOT NULL REFERENCES members(id),
  device_id TEXT NOT NULL REFERENCES devices(id), server_id TEXT NOT NULL REFERENCES servers(id),
  action TEXT NOT NULL CHECK(action IN ('issue','revoke'))
);
CREATE TABLE invitations (
  id TEXT PRIMARY KEY, member_id TEXT NOT NULL REFERENCES members(id),
  token_hash BLOB UNIQUE NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
  used_at TEXT, revoked_at TEXT
);
ALTER TABLE web_sessions ADD COLUMN auth_method TEXT NOT NULL DEFAULT 'telegram'
  CHECK(auth_method IN ('telegram','invitation'));
ALTER TABLE vpn_profiles ADD COLUMN device_id TEXT REFERENCES devices(id);
DROP INDEX idx_one_live_profile;
CREATE UNIQUE INDEX idx_one_live_reality ON vpn_profiles(member_id,server_id)
  WHERE profile_kind='reality' AND state NOT IN ('failed','revoked');
CREATE UNIQUE INDEX idx_one_legacy_awg ON vpn_profiles(member_id,server_id)
  WHERE profile_kind='awg' AND device_id IS NULL AND state NOT IN ('failed','revoked');
CREATE UNIQUE INDEX idx_one_device_awg ON vpn_profiles(device_id,server_id)
  WHERE profile_kind='awg' AND device_id IS NOT NULL AND state NOT IN ('failed','revoked');
CREATE TRIGGER validate_profile_device BEFORE INSERT ON vpn_profiles WHEN NEW.device_id IS NOT NULL
BEGIN
  SELECT CASE WHEN NEW.profile_kind<>'awg' OR NOT EXISTS(
    SELECT 1 FROM devices WHERE id=NEW.device_id AND member_id=NEW.member_id AND revoked_at IS NULL
  ) THEN RAISE(ABORT,'invalid profile device') END;
END;
