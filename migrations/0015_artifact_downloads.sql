-- The account asks to download again when the current file version has not been downloaded yet
-- (after new server parameters produced a new version with the same keys and address).
ALTER TABLE profile_artifacts ADD COLUMN downloaded_at TEXT;
