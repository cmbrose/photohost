-- NULL is a verified unknown face, not a shared identity for all unknown faces.
ALTER TABLE face_labels RENAME TO old_face_labels;
CREATE TABLE face_labels (
  face_id INTEGER PRIMARY KEY REFERENCES faces(id),
  person_id INTEGER REFERENCES people(id),
  labeled_at TEXT NOT NULL,
  verified INTEGER NOT NULL DEFAULT 0 CHECK (verified IN (0,1))
) STRICT;
INSERT INTO face_labels SELECT face_id,person_id,labeled_at,verified FROM old_face_labels;
DROP TABLE old_face_labels;
CREATE INDEX face_labels_person ON face_labels(person_id);

CREATE TABLE face_label_rejections (
  face_id INTEGER NOT NULL REFERENCES faces(id),
  person_id INTEGER NOT NULL REFERENCES people(id),
  rejected_at TEXT NOT NULL,
  PRIMARY KEY (face_id,person_id)
) STRICT;
