-- Unnamed-face proposals are not automatic assignments or ordinary Face checks.
CREATE TABLE face_proposal_events (
  id INTEGER PRIMARY KEY,
  owner_id INTEGER NOT NULL REFERENCES users(id),
  face_id INTEGER NOT NULL REFERENCES faces(id),
  -- Keep the IDs as observed; merging people must not rewrite or block history.
  proposed_person_id INTEGER NOT NULL,
  proposal_key TEXT NOT NULL,
  model TEXT NOT NULL,
  event TEXT NOT NULL CHECK(event IN
    ('offered','exposed','yes','no_other','not_this_person','no_unknown','unsure','skipped')),
  chosen_person_id INTEGER,
  created_at TEXT NOT NULL,
  CHECK((event IN ('yes','no_other')) = (chosen_person_id IS NOT NULL)),
  CHECK(event <> 'yes' OR chosen_person_id = proposed_person_id),
  CHECK(event <> 'no_other' OR chosen_person_id <> proposed_person_id)
) STRICT;
CREATE UNIQUE INDEX face_proposal_step ON face_proposal_events(owner_id,face_id,proposal_key,event);
CREATE UNIQUE INDEX face_proposal_exit ON face_proposal_events(owner_id,face_id)
WHERE event NOT IN ('offered','exposed');
CREATE TRIGGER face_proposal_no_update BEFORE UPDATE ON face_proposal_events
BEGIN SELECT RAISE(ABORT,'face proposal events are append-only'); END;
CREATE TRIGGER face_proposal_no_delete BEFORE DELETE ON face_proposal_events
BEGIN SELECT RAISE(ABORT,'face proposal events are append-only'); END;
