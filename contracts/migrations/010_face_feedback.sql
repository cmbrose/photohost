-- Prospective evidence only. Historical person/cluster IDs are snapshots:
-- a later merge may delete them and must not rewrite the recorded decision.
CREATE TABLE face_named_predictions (
  id INTEGER PRIMARY KEY,
  face_id INTEGER NOT NULL REFERENCES faces(id),
  cluster_id INTEGER NOT NULL,
  person_id INTEGER NOT NULL,
  face_model TEXT NOT NULL,
  matcher_version TEXT NOT NULL,
  cosine REAL NOT NULL,
  runner_up_cosine REAL,
  min_cosine REAL NOT NULL,
  min_margin REAL NOT NULL,
  predicted_at TEXT NOT NULL
) STRICT;
CREATE INDEX face_named_predictions_face ON face_named_predictions(face_id,id DESC);
CREATE TRIGGER face_named_predictions_no_update BEFORE UPDATE ON face_named_predictions
BEGIN SELECT RAISE(ABORT,'named predictions are append-only'); END;
CREATE TRIGGER face_named_predictions_no_delete BEFORE DELETE ON face_named_predictions
BEGIN SELECT RAISE(ABORT,'named predictions are append-only'); END;

CREATE TABLE face_correction_events (
  id INTEGER PRIMARY KEY,
  face_id INTEGER NOT NULL REFERENCES faces(id),
  source TEXT NOT NULL CHECK(source IN ('picker_v1','unspecified')),
  prior_person_id INTEGER,
  new_person_id INTEGER,
  prior_basis TEXT NOT NULL CHECK(prior_basis IN ('verified_label','override','cluster_mapping','unassigned')),
  prediction_id INTEGER REFERENCES face_named_predictions(id),
  reviewed_at TEXT NOT NULL
) STRICT;
CREATE INDEX face_correction_events_face ON face_correction_events(face_id,id DESC);
CREATE TRIGGER face_correction_events_no_update BEFORE UPDATE ON face_correction_events
BEGIN SELECT RAISE(ABORT,'face corrections are append-only'); END;
CREATE TRIGGER face_correction_events_no_delete BEFORE DELETE ON face_correction_events
BEGIN SELECT RAISE(ABORT,'face corrections are append-only'); END;
