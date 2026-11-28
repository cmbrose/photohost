-- Photos stay out of every browse view until their thumbnails exist. The worker
-- sets thumbs_ready_at the first time the thumbs stage succeeds and never clears
-- it, so a later thumbnail version bump does not hide photos while they rerun.
ALTER TABLE photos ADD COLUMN thumbs_ready_at TEXT;
UPDATE photos SET thumbs_ready_at=(
  SELECT s.updated_at FROM stage_runs s
  WHERE s.photo_id=photos.id AND s.stage='thumbs' AND s.status='done')
WHERE thumbs_ready_at IS NULL;
CREATE TRIGGER guard_photo_insert_ready BEFORE INSERT ON photos
WHEN photohost_role() = 'sync' AND NEW.thumbs_ready_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'sync insert contains foreign-owned columns'); END;
