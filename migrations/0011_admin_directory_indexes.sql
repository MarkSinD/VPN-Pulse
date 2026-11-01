-- Query support for the owner directories.  No VPN peer or assignment data is changed.
CREATE INDEX IF NOT EXISTS idx_members_membership_last_seen
  ON members(membership_state, last_seen_at, id);
CREATE INDEX IF NOT EXISTS idx_peer_inventory_state_handshake
  ON vpn_peer_inventory(state, latest_handshake_at, id);
CREATE INDEX IF NOT EXISTS idx_peer_inventory_source_state
  ON vpn_peer_inventory(source, state, server_id, id);
CREATE INDEX IF NOT EXISTS idx_peer_assignment_member_active
  ON vpn_peer_assignments(member_id, peer_record_id) WHERE unassigned_at IS NULL;
