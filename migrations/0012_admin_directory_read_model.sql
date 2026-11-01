-- Durable query support for Admin Directory v2.
-- Additive only: no VPN peer, assignment, grant or profile row is changed.

ALTER TABLE members ADD COLUMN search_text_norm TEXT NOT NULL DEFAULT '';
ALTER TABLE members ADD COLUMN name_sort_key TEXT NOT NULL DEFAULT '';
ALTER TABLE vpn_peer_inventory ADD COLUMN search_text_norm TEXT NOT NULL DEFAULT '';
ALTER TABLE vpn_peer_inventory ADD COLUMN address_sort_key TEXT NOT NULL DEFAULT '';

CREATE TABLE admin_directory_revision (
  scope TEXT PRIMARY KEY,
  revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
  updated_at TEXT NOT NULL
);
INSERT INTO admin_directory_revision(scope, revision, updated_at) VALUES
  ('structure', 1, strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  ('activity', 1, strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  ('usage', 1, strftime('%Y-%m-%dT%H:%M:%fZ','now'));

CREATE INDEX idx_members_directory_name
  ON members(name_sort_key, id);
CREATE INDEX idx_members_directory_state_name
  ON members(membership_state, name_sort_key, id);
CREATE INDEX idx_peer_directory_server
  ON vpn_peer_inventory(server_id, state, id);
CREATE INDEX idx_peer_directory_handshake
  ON vpn_peer_inventory(state, latest_handshake_at, id);
CREATE INDEX idx_peer_directory_address
  ON vpn_peer_inventory(address_sort_key, id);
CREATE INDEX idx_peer_usage_daily_peer_day
  ON vpn_peer_usage_daily(peer_record_id, day);

-- The epoch changes only for fields that can change directory membership, ordering,
-- facets or visible business state. Collector heartbeats that only touch last_seen_at
-- deliberately do not invalidate a cursor.
CREATE TRIGGER admin_directory_members_insert AFTER INSERT ON members BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;
CREATE TRIGGER admin_directory_members_delete AFTER DELETE ON members BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;
CREATE TRIGGER admin_directory_members_update
AFTER UPDATE OF display_name, username, membership_state, first_seen_at, support_id,
                search_text_norm, name_sort_key ON members
WHEN OLD.display_name IS NOT NEW.display_name
  OR OLD.username IS NOT NEW.username
  OR OLD.membership_state IS NOT NEW.membership_state
  OR OLD.first_seen_at IS NOT NEW.first_seen_at
  OR OLD.support_id IS NOT NEW.support_id
  OR OLD.search_text_norm IS NOT NEW.search_text_norm
  OR OLD.name_sort_key IS NOT NEW.name_sort_key
BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;

CREATE TRIGGER admin_directory_peers_insert AFTER INSERT ON vpn_peer_inventory BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;
CREATE TRIGGER admin_directory_peers_delete AFTER DELETE ON vpn_peer_inventory BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;
CREATE TRIGGER admin_directory_peers_update
AFTER UPDATE OF server_id, fingerprint, allowed_ips_json, client_label, source, state,
                profile_id, missing_since, search_text_norm,
                address_sort_key ON vpn_peer_inventory
WHEN OLD.server_id IS NOT NEW.server_id
  OR OLD.fingerprint IS NOT NEW.fingerprint
  OR OLD.allowed_ips_json IS NOT NEW.allowed_ips_json
  OR OLD.client_label IS NOT NEW.client_label
  OR OLD.source IS NOT NEW.source
  OR OLD.state IS NOT NEW.state
  OR OLD.profile_id IS NOT NEW.profile_id
  OR OLD.missing_since IS NOT NEW.missing_since
  OR OLD.search_text_norm IS NOT NEW.search_text_norm
  OR OLD.address_sort_key IS NOT NEW.address_sort_key
BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;

CREATE TRIGGER admin_directory_peers_activity
AFTER UPDATE OF latest_handshake_at ON vpn_peer_inventory
WHEN OLD.latest_handshake_at IS NOT NEW.latest_handshake_at
BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='activity';
END;

CREATE TRIGGER admin_directory_assignments_insert AFTER INSERT ON vpn_peer_assignments BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;
CREATE TRIGGER admin_directory_assignments_delete AFTER DELETE ON vpn_peer_assignments BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;
CREATE TRIGGER admin_directory_assignments_update
AFTER UPDATE OF member_id, role, method, unassigned_at ON vpn_peer_assignments
WHEN OLD.member_id IS NOT NEW.member_id OR OLD.role IS NOT NEW.role
  OR OLD.method IS NOT NEW.method OR OLD.unassigned_at IS NOT NEW.unassigned_at
BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;

CREATE TRIGGER admin_directory_usage_insert AFTER INSERT ON vpn_peer_usage_daily BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='usage';
END;
CREATE TRIGGER admin_directory_usage_delete AFTER DELETE ON vpn_peer_usage_daily BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='usage';
END;
CREATE TRIGGER admin_directory_usage_update
AFTER UPDATE OF rx_bytes, tx_bytes ON vpn_peer_usage_daily
WHEN OLD.rx_bytes IS NOT NEW.rx_bytes OR OLD.tx_bytes IS NOT NEW.tx_bytes
BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='usage';
END;

CREATE TRIGGER admin_directory_grants_insert AFTER INSERT ON access_grants BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;
CREATE TRIGGER admin_directory_grants_delete AFTER DELETE ON access_grants BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;
CREATE TRIGGER admin_directory_grants_update
AFTER UPDATE OF state, valid_until, reason, server_id ON access_grants
WHEN OLD.state IS NOT NEW.state OR OLD.valid_until IS NOT NEW.valid_until
  OR OLD.reason IS NOT NEW.reason OR OLD.server_id IS NOT NEW.server_id
BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;

CREATE TRIGGER admin_directory_profiles_insert AFTER INSERT ON vpn_profiles BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;
CREATE TRIGGER admin_directory_profiles_delete AFTER DELETE ON vpn_profiles BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;
CREATE TRIGGER admin_directory_profiles_update
AFTER UPDATE OF state, server_id, first_handshake_at, delivery_state,
                delivery_updated_at, connection_state ON vpn_profiles
WHEN OLD.state IS NOT NEW.state OR OLD.server_id IS NOT NEW.server_id
  OR OLD.first_handshake_at IS NOT NEW.first_handshake_at
  OR OLD.delivery_state IS NOT NEW.delivery_state
  OR OLD.delivery_updated_at IS NOT NEW.delivery_updated_at
  OR OLD.connection_state IS NOT NEW.connection_state
BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;

CREATE TRIGGER admin_directory_requests_insert AFTER INSERT ON access_requests BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;
CREATE TRIGGER admin_directory_requests_delete AFTER DELETE ON access_requests BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;
CREATE TRIGGER admin_directory_requests_update
AFTER UPDATE OF state, decided_at ON access_requests
WHEN OLD.state IS NOT NEW.state OR OLD.decided_at IS NOT NEW.decided_at
BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;

CREATE TRIGGER admin_directory_channels_insert AFTER INSERT ON member_channels BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;
CREATE TRIGGER admin_directory_channels_delete AFTER DELETE ON member_channels BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;
CREATE TRIGGER admin_directory_channels_update
AFTER UPDATE OF bot_state, source ON member_channels
WHEN OLD.bot_state IS NOT NEW.bot_state OR OLD.source IS NOT NEW.source
BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;

CREATE TRIGGER admin_directory_servers_update
AFTER UPDATE OF display_order, enabled ON servers
WHEN OLD.display_order IS NOT NEW.display_order OR OLD.enabled IS NOT NEW.enabled
BEGIN
  UPDATE admin_directory_revision SET revision=revision+1,
    updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE scope='structure';
END;
