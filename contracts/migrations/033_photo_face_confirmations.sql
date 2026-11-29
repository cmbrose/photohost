-- One edit in the photo viewer, not a separate picker answer for every other face.
-- Person and cluster IDs are historical: a later merge must not rewrite them.
CREATE TABLE photo_face_confirmations (
  id INTEGER PRIMARY KEY,
  edit_key TEXT NOT NULL CHECK(length(edit_key)=32),
  edited_face_id INTEGER NOT NULL REFERENCES faces(id),
  face_id INTEGER NOT NULL REFERENCES faces(id) CHECK(face_id<>edited_face_id),
  person_id INTEGER,
  cluster_id INTEGER,
  confirmed_at TEXT NOT NULL,
  superseded_at TEXT
) STRICT;
CREATE UNIQUE INDEX photo_face_current ON photo_face_confirmations(face_id) WHERE superseded_at IS NULL;

CREATE TRIGGER photo_face_bound BEFORE INSERT ON photo_face_confirmations
WHEN NOT EXISTS (
  SELECT 1 FROM faces f JOIN faces edited ON edited.photo_id=f.photo_id
  JOIN face_labels l ON l.face_id=f.id JOIN face_overrides o ON o.face_id=f.id
  WHERE f.id=NEW.face_id AND edited.id=NEW.edited_face_id AND f.cluster_id IS NEW.cluster_id
    AND o.person_id IS NEW.person_id AND l.person_id IS NEW.person_id
    AND l.verified=1 AND l.labeled_at=NEW.confirmed_at
)
BEGIN SELECT RAISE(ABORT,'photo confirmation must match a label on the edited photo'); END;

-- A second explicit save, even to the same person in the same second, wins.
CREATE TRIGGER photo_face_label_updated AFTER UPDATE ON face_labels BEGIN
  UPDATE photo_face_confirmations SET superseded_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
    WHERE face_id=OLD.face_id AND superseded_at IS NULL;
END;
CREATE TRIGGER photo_face_label_removed AFTER DELETE ON face_labels BEGIN
  UPDATE photo_face_confirmations SET superseded_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
    WHERE face_id=OLD.face_id AND superseded_at IS NULL;
END;
