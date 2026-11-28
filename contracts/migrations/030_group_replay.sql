-- Disposable worker rankings, not labels, assignments, feedback, or a study.
CREATE TABLE group_replay_suggestions (
  cluster_id INTEGER PRIMARY KEY REFERENCES face_clusters(id) ON DELETE CASCADE,
  owner_id INTEGER NOT NULL,
  person_id INTEGER NOT NULL,
  face_id INTEGER NOT NULL,
  version TEXT NOT NULL,
  gallery_digest TEXT NOT NULL,
  members_digest TEXT NOT NULL,
  score REAL NOT NULL
) STRICT;
CREATE INDEX group_replay_rank ON group_replay_suggestions(owner_id, person_id, version, score DESC, cluster_id);

CREATE TABLE group_replay_cursor (
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  after_cluster INTEGER NOT NULL,
  through_cluster INTEGER NOT NULL,
  due_at TEXT NOT NULL
) STRICT;
