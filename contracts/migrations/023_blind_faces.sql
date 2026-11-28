-- Evaluation-only truth; no decision here assigns a library name.
CREATE TABLE face_blind_events (
  id INTEGER PRIMARY KEY,
  owner_id INTEGER NOT NULL REFERENCES users(id),
  face_id INTEGER NOT NULL REFERENCES faces(id),
  study TEXT NOT NULL,
  item_key TEXT NOT NULL,
  binding TEXT NOT NULL,
  event TEXT NOT NULL CHECK(event IN ('offered','exposed','named','none','not_face','unsure','skipped')),
  chosen_person_id INTEGER,
  created_at TEXT NOT NULL,
  CHECK((event='named') = (chosen_person_id IS NOT NULL))
) STRICT;
CREATE UNIQUE INDEX face_blind_step ON face_blind_events(owner_id,face_id,study,item_key,event);
CREATE UNIQUE INDEX face_blind_exit ON face_blind_events(owner_id,face_id) WHERE event NOT IN ('offered','exposed');
CREATE TRIGGER face_blind_no_update BEFORE UPDATE ON face_blind_events
BEGIN SELECT RAISE(ABORT,'blind face events are append-only'); END;
CREATE TRIGGER face_blind_no_delete BEFORE DELETE ON face_blind_events
BEGIN SELECT RAISE(ABORT,'blind face events are append-only'); END;
