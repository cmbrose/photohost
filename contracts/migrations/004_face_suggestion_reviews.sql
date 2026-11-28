CREATE TABLE face_suggestion_reviews (
  cluster_id INTEGER NOT NULL REFERENCES face_clusters(id),
  person_id INTEGER NOT NULL REFERENCES people(id),
  decision TEXT NOT NULL CHECK (decision IN ('yes', 'no')),
  reviewed_at TEXT NOT NULL,
  PRIMARY KEY (cluster_id, person_id)
) STRICT;

CREATE INDEX face_suggestion_reviews_person ON face_suggestion_reviews(person_id, decision);
