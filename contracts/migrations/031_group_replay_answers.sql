-- Historical evidence of a validated replay answer, independent of the replaceable worker cache.
CREATE TABLE group_replay_answers (
  review_id INTEGER PRIMARY KEY REFERENCES face_suggestion_undo(id),
  face_id INTEGER NOT NULL,
  decision TEXT NOT NULL CHECK(decision IN ('yes','no')),
  version TEXT NOT NULL,
  score REAL NOT NULL,
  replay_token TEXT NOT NULL CHECK(length(replay_token)=64),
  reported_list TEXT CHECK(reported_list IN ('usual','additional')),
  preview_attested INTEGER NOT NULL CHECK(preview_attested IN (0,1)),
  reviewed_at TEXT NOT NULL,
  CHECK(decision <> 'yes' OR preview_attested=1)
) STRICT;

CREATE TRIGGER group_replay_answer_bound BEFORE INSERT ON group_replay_answers
WHEN NOT EXISTS (
  SELECT 1 FROM face_suggestion_undo u JOIN face_suggestion_reviews r
    ON r.cluster_id=u.cluster_id AND r.person_id=u.person_id
  JOIN group_replay_suggestions h ON h.cluster_id=u.cluster_id
    AND h.person_id=u.person_id AND h.owner_id=u.owner_id
  WHERE u.id=NEW.review_id AND u.undone=0 AND u.created_at=NEW.reviewed_at
    AND r.decision=NEW.decision AND h.face_id=NEW.face_id AND h.score=NEW.score AND h.version=NEW.version
)
BEGIN SELECT RAISE(ABORT,'replay answer must match the current replay and review'); END;
CREATE TRIGGER group_replay_answer_no_update BEFORE UPDATE ON group_replay_answers
BEGIN SELECT RAISE(ABORT,'replay answers are append-only'); END;
CREATE TRIGGER group_replay_answer_no_delete BEFORE DELETE ON group_replay_answers
BEGIN SELECT RAISE(ABORT,'replay answers are append-only'); END;
