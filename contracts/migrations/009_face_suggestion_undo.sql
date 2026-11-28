CREATE TABLE face_suggestion_undo (
  id INTEGER PRIMARY KEY,
  owner_id INTEGER NOT NULL REFERENCES users(id),
  person_id INTEGER NOT NULL REFERENCES people(id),
  cluster_id INTEGER NOT NULL REFERENCES face_clusters(id),
  before_state TEXT NOT NULL,
  after_state TEXT NOT NULL,
  undone INTEGER NOT NULL DEFAULT 0 CHECK (undone IN (0, 1))
) STRICT;

CREATE INDEX face_suggestion_undo_pair
  ON face_suggestion_undo(cluster_id,person_id,id);
