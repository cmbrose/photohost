-- An owner can request one correction of a prior none/unsure answer. The original is immutable.
CREATE TABLE face_blind_redo_events (
  id INTEGER PRIMARY KEY,
  answer_id INTEGER NOT NULL REFERENCES face_blind_events(id),
  event TEXT NOT NULL CHECK(event IN ('reopened','offered','exposed','named','none','not_face','unsure','skipped','invalidated')),
  chosen_person_id INTEGER,
  created_at TEXT NOT NULL,
  CHECK((event='named') = (chosen_person_id IS NOT NULL)),
  UNIQUE(answer_id,event)
) STRICT;
CREATE UNIQUE INDEX face_blind_redo_exit ON face_blind_redo_events(answer_id)
WHERE event NOT IN ('reopened','offered','exposed');
CREATE INDEX face_blind_redo_history ON face_blind_redo_events(answer_id,id DESC);
CREATE INDEX face_blind_recent_exit ON face_blind_events(owner_id,id DESC) WHERE event NOT IN ('offered','exposed');
CREATE TRIGGER face_blind_redo_sequence BEFORE INSERT ON face_blind_redo_events
WHEN NOT EXISTS (SELECT 1 FROM face_blind_events WHERE id=NEW.answer_id AND event IN ('none','unsure'))
 OR (NEW.event <> 'reopened' AND NOT EXISTS (
    SELECT 1 FROM face_blind_redo_events WHERE answer_id=NEW.answer_id AND event='reopened'))
 OR (NEW.event NOT IN ('reopened','offered','invalidated') AND NOT EXISTS (
    SELECT 1 FROM face_blind_redo_events WHERE answer_id=NEW.answer_id AND event='offered'))
 OR EXISTS (SELECT 1 FROM face_blind_redo_events WHERE answer_id=NEW.answer_id AND event NOT IN ('reopened','offered','exposed'))
BEGIN SELECT RAISE(ABORT,'invalid blind redo transition'); END;
CREATE TRIGGER face_blind_redo_no_update BEFORE UPDATE ON face_blind_redo_events
BEGIN SELECT RAISE(ABORT,'blind redo events are append-only'); END;
CREATE TRIGGER face_blind_redo_no_delete BEFORE DELETE ON face_blind_redo_events
BEGIN SELECT RAISE(ABORT,'blind redo events are append-only'); END;
