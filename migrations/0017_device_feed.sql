-- A subscription address per device for Xray clients (Happ and the like). The token in the address is
-- a bearer secret: the database keeps only its sha256 for the lookup; the token itself is kept encrypted
-- in the artifact store so the account can show the address and its QR code again.
ALTER TABLE device_xray ADD COLUMN feed_hash TEXT;
ALTER TABLE device_xray ADD COLUMN feed_storage_key TEXT;
ALTER TABLE device_xray ADD COLUMN feed_sha256 TEXT;
ALTER TABLE device_xray ADD COLUMN feed_size_bytes INTEGER;
CREATE UNIQUE INDEX device_xray_feed ON device_xray(feed_hash) WHERE feed_hash IS NOT NULL;
