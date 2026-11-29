-- Browsing metadata, not review evidence. Do not date old edits at migration time.
ALTER TABLE photos ADD COLUMN library_updated_at TEXT;

UPDATE photos SET library_updated_at=history.latest FROM (
SELECT photo_id,max(strftime('%Y-%m-%dT%H:%M:%fZ',stamp)) AS latest FROM (
  SELECT id AS photo_id,ingested_at AS stamp FROM photos
  UNION ALL SELECT id,decided_at FROM photos WHERE decided_at IS NOT NULL
  UNION ALL SELECT id,junk_tiered_at FROM photos WHERE junk_tiered_at IS NOT NULL
  UNION ALL SELECT id,purged_at FROM photos WHERE purged_at IS NOT NULL
  UNION ALL SELECT photo_id,decided_at FROM junk_decision_log
  UNION ALL SELECT photo_id,reviewed_at FROM photo_label_reviews
  UNION ALL SELECT photo_id,added_at FROM photo_people
  UNION ALL SELECT f.photo_id,t.labeled_at FROM face_label_times t JOIN faces f ON f.id=t.face_id
) GROUP BY photo_id
) AS history WHERE history.photo_id=photos.id;

CREATE INDEX ix_photos_added ON photos(owner_id,visibility,ingested_at) WHERE thumbs_ready_at IS NOT NULL;
CREATE INDEX ix_photos_updated ON photos(owner_id,visibility,library_updated_at,sort_at) WHERE thumbs_ready_at IS NOT NULL;

CREATE TRIGGER guard_photo_insert_activity BEFORE INSERT ON photos
WHEN photohost_role()='sync' AND NEW.library_updated_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'sync insert contains foreign-owned columns'); END;

CREATE TRIGGER activity_ingest AFTER INSERT ON photos BEGIN
  UPDATE photos SET library_updated_at=strftime('%Y-%m-%dT%H:%M:%fZ',NEW.ingested_at) WHERE id=NEW.id;
END;

CREATE TRIGGER activity_photo AFTER UPDATE OF decision,junk_tier,junk_reason,original_state,
  taken_at_local,taken_at_utc,taken_at_source,city,region,country,width,height,orientation,camera_make,camera_model,lat,lon ON photos
WHEN (OLD.decision,OLD.junk_tier,OLD.junk_reason,OLD.original_state,OLD.taken_at_local,OLD.taken_at_utc,OLD.taken_at_source,OLD.city,
      OLD.region,OLD.country,OLD.width,OLD.height,OLD.orientation,OLD.camera_make,OLD.camera_model,OLD.lat,OLD.lon)
  IS NOT (NEW.decision,NEW.junk_tier,NEW.junk_reason,NEW.original_state,NEW.taken_at_local,NEW.taken_at_utc,NEW.taken_at_source,NEW.city,
      NEW.region,NEW.country,NEW.width,NEW.height,NEW.orientation,NEW.camera_make,NEW.camera_model,NEW.lat,NEW.lon)
BEGIN
  UPDATE photos SET library_updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=NEW.id;
END;

CREATE TRIGGER activity_decision AFTER INSERT ON junk_decision_log BEGIN
  UPDATE photos SET library_updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=NEW.photo_id;
END;
CREATE TRIGGER activity_category AFTER INSERT ON photo_label_reviews BEGIN
  UPDATE photos SET library_updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=NEW.photo_id;
END;
CREATE TRIGGER activity_face_insert AFTER INSERT ON face_label_times BEGIN
  UPDATE photos SET library_updated_at=NEW.labeled_at WHERE id=(SELECT photo_id FROM faces WHERE id=NEW.face_id);
END;
CREATE TRIGGER activity_face_update AFTER UPDATE ON face_label_times BEGIN
  UPDATE photos SET library_updated_at=NEW.labeled_at WHERE id=(SELECT photo_id FROM faces WHERE id=NEW.face_id);
END;
CREATE TRIGGER activity_tag_insert AFTER INSERT ON photo_people BEGIN
  UPDATE photos SET library_updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=NEW.photo_id;
END;
CREATE TRIGGER activity_tag_delete AFTER DELETE ON photo_people BEGIN
  UPDATE photos SET library_updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=OLD.photo_id;
END;
CREATE TRIGGER activity_album_insert AFTER INSERT ON album_photos BEGIN
  UPDATE photos SET library_updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=NEW.photo_id;
END;
CREATE TRIGGER activity_album_delete AFTER DELETE ON album_photos BEGIN
  UPDATE photos SET library_updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=OLD.photo_id;
END;
