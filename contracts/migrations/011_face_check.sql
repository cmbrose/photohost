-- A sampled check of automatic, cluster-inherited named faces. Every step is a
-- separate append-only event so assignment is never mistaken for exposure, and
-- a skip, dismissal or unanswered item is never mistaken for a human decision.
CREATE TABLE face_check_events (
  id INTEGER PRIMARY KEY,
  study TEXT NOT NULL CHECK(study='face_check_v1'),
  owner_id INTEGER NOT NULL REFERENCES users(id),
  event TEXT NOT NULL CHECK(event IN ('assigned','exposed','response','skipped','started','dismissed','completed')),
  surface TEXT NOT NULL CHECK(surface IN ('banner','page')),
  face_id INTEGER REFERENCES faces(id),
  -- Stable SHA-256 rank of the face within the study; a uniform random order.
  sample_rank TEXT,
  prior_person_id INTEGER,
  response TEXT CHECK(response IN ('yes','no_other','no_unknown','unsure')),
  new_person_id INTEGER,
  created_at TEXT NOT NULL,
  CHECK((surface='banner' AND event IN ('exposed','started','dismissed') AND face_id IS NULL)
     OR (surface='page' AND event IN ('assigned','exposed','response','skipped')
         AND face_id IS NOT NULL AND sample_rank IS NOT NULL)
     OR (surface='page' AND event='completed' AND face_id IS NULL)),
  CHECK((event='response') = (response IS NOT NULL)),
  CHECK(response='no_other' OR new_person_id IS NULL)
) STRICT;
CREATE INDEX face_check_events_face ON face_check_events(owner_id,face_id,event);
CREATE INDEX face_check_events_time ON face_check_events(owner_id,event,created_at);
CREATE TRIGGER face_check_events_no_update BEFORE UPDATE ON face_check_events
BEGIN SELECT RAISE(ABORT,'face check events are append-only'); END;
CREATE TRIGGER face_check_events_no_delete BEFORE DELETE ON face_check_events
BEGIN SELECT RAISE(ABORT,'face check events are append-only'); END;

-- Add an honest correction source for face check answers. Rebuilding drops the
-- old triggers first, so the copy and drop cannot fire append-only guards.
CREATE TABLE face_correction_events_v11 (
  id INTEGER PRIMARY KEY,
  face_id INTEGER NOT NULL REFERENCES faces(id),
  source TEXT NOT NULL CHECK(source IN ('picker_v1','unspecified','face_check_v1')),
  prior_person_id INTEGER,
  new_person_id INTEGER,
  prior_basis TEXT NOT NULL CHECK(prior_basis IN ('verified_label','override','cluster_mapping','unassigned')),
  prediction_id INTEGER REFERENCES face_named_predictions(id),
  reviewed_at TEXT NOT NULL
) STRICT;
DROP TRIGGER face_correction_events_no_update;
DROP TRIGGER face_correction_events_no_delete;
INSERT INTO face_correction_events_v11 SELECT id,face_id,source,prior_person_id,new_person_id,
  prior_basis,prediction_id,reviewed_at FROM face_correction_events;
DROP TABLE face_correction_events;
ALTER TABLE face_correction_events_v11 RENAME TO face_correction_events;
CREATE INDEX face_correction_events_face ON face_correction_events(face_id,id DESC);
CREATE TRIGGER face_correction_events_no_update BEFORE UPDATE ON face_correction_events
BEGIN SELECT RAISE(ABORT,'face corrections are append-only'); END;
CREATE TRIGGER face_correction_events_no_delete BEFORE DELETE ON face_correction_events
BEGIN SELECT RAISE(ABORT,'face corrections are append-only'); END;
