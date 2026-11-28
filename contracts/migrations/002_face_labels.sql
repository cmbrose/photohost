-- Face-level labels. Migration 003 distinguishes verified from inferred labels.
CREATE TABLE face_labels (
  face_id INTEGER PRIMARY KEY REFERENCES faces(id),
  person_id INTEGER NOT NULL REFERENCES people(id),
  labeled_at TEXT NOT NULL
) STRICT;

CREATE INDEX face_labels_person ON face_labels(person_id);
