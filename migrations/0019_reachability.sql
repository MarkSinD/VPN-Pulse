-- Stage 6: members check the connection from their own network; the owner gets alerts.
-- A check stores no address: only whether it came through the VPN exit, whether the entry's two TLS
-- ports answered from the member's network, and the network kind the member chose.
CREATE TABLE reachability_checks (
  id TEXT PRIMARY KEY,
  member_id TEXT NOT NULL REFERENCES members(id),
  server_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  via_exit INTEGER NOT NULL CHECK (via_exit IN (0, 1)),
  main_ok INTEGER CHECK (main_ok IN (0, 1)),
  backup_ok INTEGER CHECK (backup_ok IN (0, 1)),
  network TEXT NOT NULL CHECK (network IN ('mobile', 'home', 'unknown'))
);
CREATE INDEX reachability_checks_time ON reachability_checks(server_id, created_at);
-- One row per alert kind: when it was last sent, so the same alert does not repeat every run.
CREATE TABLE ops_alerts (
  alert_key TEXT PRIMARY KEY,
  last_sent_at TEXT NOT NULL,
  last_text TEXT NOT NULL
);
