-- Browsing metadata, not human verification or training evidence.
CREATE TABLE face_label_times (
  face_id INTEGER PRIMARY KEY REFERENCES faces(id),
  labeled_at TEXT NOT NULL
) STRICT;

-- Retain known history without making old, undated assignments look new.
INSERT INTO face_label_times
SELECT face_id,max(labeled_at) FROM (
  SELECT l.face_id,strftime('%Y-%m-%dT%H:%M:%fZ',l.labeled_at) AS labeled_at
  FROM face_labels l JOIN v_face_person fp ON fp.face_id=l.face_id
  WHERE fp.person_id IS l.person_id
  UNION ALL
  SELECT n.face_id,strftime('%Y-%m-%dT%H:%M:%fZ',n.predicted_at)
  FROM face_named_predictions n JOIN v_face_person fp ON fp.face_id=n.face_id
  WHERE fp.person_id=n.person_id AND fp.cluster_id=n.cluster_id
    AND NOT EXISTS (SELECT 1 FROM face_overrides o WHERE o.face_id=n.face_id)
) WHERE labeled_at IS NOT NULL GROUP BY face_id;

CREATE TRIGGER label_time_face_insert AFTER INSERT ON faces
BEGIN
  INSERT INTO face_label_times VALUES (NEW.id,strftime('%Y-%m-%dT%H:%M:%fZ','now'));
END;

CREATE TRIGGER label_time_face_move AFTER UPDATE OF cluster_id ON faces
WHEN OLD.cluster_id IS NOT NEW.cluster_id
  AND NOT EXISTS (SELECT 1 FROM face_overrides WHERE face_id=NEW.id)
  AND (SELECT person_id FROM cluster_person WHERE cluster_id=OLD.cluster_id)
      IS NOT (SELECT person_id FROM cluster_person WHERE cluster_id=NEW.cluster_id)
BEGIN
  INSERT INTO face_label_times VALUES (NEW.id,strftime('%Y-%m-%dT%H:%M:%fZ','now'))
  ON CONFLICT(face_id) DO UPDATE SET labeled_at=excluded.labeled_at;
END;

CREATE TRIGGER label_time_cluster_insert AFTER INSERT ON cluster_person
BEGIN
  INSERT INTO face_label_times
  SELECT id,strftime('%Y-%m-%dT%H:%M:%fZ','now') FROM faces
  WHERE cluster_id=NEW.cluster_id
    AND NOT EXISTS (SELECT 1 FROM face_overrides WHERE face_id=faces.id)
  ON CONFLICT(face_id) DO UPDATE SET labeled_at=excluded.labeled_at;
END;

CREATE TRIGGER label_time_cluster_update AFTER UPDATE OF person_id ON cluster_person
WHEN OLD.person_id IS NOT NEW.person_id
BEGIN
  INSERT INTO face_label_times
  SELECT id,strftime('%Y-%m-%dT%H:%M:%fZ','now') FROM faces
  WHERE cluster_id=NEW.cluster_id
    AND NOT EXISTS (SELECT 1 FROM face_overrides WHERE face_id=faces.id)
  ON CONFLICT(face_id) DO UPDATE SET labeled_at=excluded.labeled_at;
END;

CREATE TRIGGER label_time_cluster_delete AFTER DELETE ON cluster_person
BEGIN
  INSERT INTO face_label_times
  SELECT id,strftime('%Y-%m-%dT%H:%M:%fZ','now') FROM faces
  WHERE cluster_id=OLD.cluster_id
    AND NOT EXISTS (SELECT 1 FROM face_overrides WHERE face_id=faces.id)
  ON CONFLICT(face_id) DO UPDATE SET labeled_at=excluded.labeled_at;
END;

CREATE TRIGGER label_time_override_insert AFTER INSERT ON face_overrides
BEGIN
  INSERT INTO face_label_times VALUES (NEW.face_id,strftime('%Y-%m-%dT%H:%M:%fZ','now'))
  ON CONFLICT(face_id) DO UPDATE SET labeled_at=excluded.labeled_at;
END;

CREATE TRIGGER label_time_override_update AFTER UPDATE OF person_id ON face_overrides
BEGIN
  INSERT INTO face_label_times VALUES (NEW.face_id,strftime('%Y-%m-%dT%H:%M:%fZ','now'))
  ON CONFLICT(face_id) DO UPDATE SET labeled_at=excluded.labeled_at;
END;

CREATE TRIGGER label_time_override_delete AFTER DELETE ON face_overrides
BEGIN
  INSERT INTO face_label_times VALUES (OLD.face_id,strftime('%Y-%m-%dT%H:%M:%fZ','now'))
  ON CONFLICT(face_id) DO UPDATE SET labeled_at=excluded.labeled_at;
END;

CREATE TRIGGER label_time_confirmation_insert AFTER INSERT ON face_labels
WHEN EXISTS (SELECT 1 FROM v_face_person WHERE face_id=NEW.face_id AND person_id IS NEW.person_id)
BEGIN
  INSERT INTO face_label_times VALUES (NEW.face_id,strftime('%Y-%m-%dT%H:%M:%fZ','now'))
  ON CONFLICT(face_id) DO UPDATE SET labeled_at=excluded.labeled_at;
END;

CREATE TRIGGER label_time_confirmation_update AFTER UPDATE ON face_labels
WHEN EXISTS (SELECT 1 FROM v_face_person WHERE face_id=NEW.face_id AND person_id IS NEW.person_id)
BEGIN
  INSERT INTO face_label_times VALUES (NEW.face_id,strftime('%Y-%m-%dT%H:%M:%fZ','now'))
  ON CONFLICT(face_id) DO UPDATE SET labeled_at=excluded.labeled_at;
END;

CREATE TRIGGER label_time_person_named AFTER UPDATE OF name,hidden ON people
WHEN NEW.name IS NOT NULL AND NEW.hidden=0 AND (OLD.name IS NULL OR OLD.hidden=1)
BEGIN
  INSERT INTO face_label_times
  SELECT face_id,strftime('%Y-%m-%dT%H:%M:%fZ','now') FROM v_face_person
  WHERE person_id=NEW.id
  ON CONFLICT(face_id) DO UPDATE SET labeled_at=excluded.labeled_at;
END;
