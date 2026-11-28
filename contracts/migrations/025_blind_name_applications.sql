-- No backfill: older named answers were submitted as comparison-only.
CREATE TABLE face_blind_name_applications (
  answer_id INTEGER PRIMARY KEY REFERENCES face_blind_events(id),
  source TEXT NOT NULL CHECK(source IN ('answer','earlier_names')),
  prior_person_id INTEGER,
  applied_at TEXT NOT NULL
) STRICT;
CREATE INDEX face_blind_named_answers ON face_blind_events(owner_id,id) WHERE event='named';
CREATE TRIGGER face_blind_name_requires_answer BEFORE INSERT ON face_blind_name_applications
WHEN NOT EXISTS (SELECT 1 FROM face_blind_events WHERE id=NEW.answer_id AND event='named')
BEGIN SELECT RAISE(ABORT,'blind name application requires a named answer'); END;
CREATE TRIGGER face_blind_name_no_update BEFORE UPDATE ON face_blind_name_applications
BEGIN SELECT RAISE(ABORT,'blind name applications are append-only'); END;
CREATE TRIGGER face_blind_name_no_delete BEFORE DELETE ON face_blind_name_applications
BEGIN SELECT RAISE(ABORT,'blind name applications are append-only'); END;
