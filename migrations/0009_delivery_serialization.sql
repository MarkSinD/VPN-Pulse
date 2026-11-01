-- At most one Telegram document send may be in flight for a profile.
-- Keep the newest legacy pending attempt if an older build ever created duplicates.
UPDATE profile_delivery_attempts AS older
SET state = 'unknown',
    safe_code = COALESCE(safe_code, 'DELIVERY_RESULT_UNKNOWN'),
    finished_at = COALESCE(finished_at, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
WHERE older.state = 'pending'
  AND EXISTS (
    SELECT 1
    FROM profile_delivery_attempts AS newer
    WHERE newer.profile_id = older.profile_id
      AND newer.state = 'pending'
      AND newer.ordinal > older.ordinal
  );

CREATE UNIQUE INDEX idx_profile_delivery_attempts_one_pending
  ON profile_delivery_attempts(profile_id)
  WHERE state = 'pending';
