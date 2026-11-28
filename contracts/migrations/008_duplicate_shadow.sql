CREATE TABLE duplicate_evaluations (
  id INTEGER PRIMARY KEY,
  photo_id INTEGER NOT NULL REFERENCES photos(id),
  keeper_id INTEGER NOT NULL REFERENCES photos(id),
  version TEXT NOT NULL,
  inputs TEXT NOT NULL,
  outcome TEXT NOT NULL CHECK(outcome IN ('propose','abstain','error')),
  evidence TEXT NOT NULL,
  evaluated_at TEXT NOT NULL,
  UNIQUE(photo_id,keeper_id,version,inputs)
) STRICT;
CREATE TABLE duplicate_feedback (
  id INTEGER PRIMARY KEY,
  evaluation_id INTEGER NOT NULL REFERENCES duplicate_evaluations(id),
  owner_id INTEGER NOT NULL REFERENCES users(id),
  decision TEXT NOT NULL CHECK(decision IN ('false_positive','correct')),
  reviewed_at TEXT NOT NULL
) STRICT;
CREATE INDEX duplicate_feedback_latest ON duplicate_feedback(evaluation_id,id DESC);
CREATE TRIGGER duplicate_feedback_owner BEFORE INSERT ON duplicate_feedback
WHEN NEW.owner_id <> coalesce((SELECT p.owner_id FROM duplicate_evaluations e
  JOIN photos p ON p.id=e.photo_id JOIN photos k ON k.id=e.keeper_id
  WHERE e.id=NEW.evaluation_id AND p.owner_id=k.owner_id),-1)
BEGIN SELECT RAISE(ABORT, 'foreign photo owner'); END;
CREATE TRIGGER duplicate_feedback_no_update BEFORE UPDATE ON duplicate_feedback
BEGIN SELECT RAISE(ABORT, 'duplicate feedback is append-only'); END;
CREATE TRIGGER duplicate_feedback_no_delete BEFORE DELETE ON duplicate_feedback
BEGIN SELECT RAISE(ABORT, 'duplicate feedback is append-only'); END;
CREATE TRIGGER duplicate_evaluations_no_update BEFORE UPDATE ON duplicate_evaluations
BEGIN SELECT RAISE(ABORT, 'duplicate evaluations are append-only'); END;
CREATE TRIGGER duplicate_evaluations_no_delete BEFORE DELETE ON duplicate_evaluations
BEGIN SELECT RAISE(ABORT, 'duplicate evaluations are append-only'); END;

CREATE TABLE duplicate_retries (
  id INTEGER PRIMARY KEY,
  photo_id INTEGER NOT NULL REFERENCES photos(id),
  keeper_id INTEGER NOT NULL REFERENCES photos(id),
  requested_at TEXT NOT NULL
) STRICT;
CREATE INDEX duplicate_retries_pair ON duplicate_retries(photo_id,keeper_id,id DESC);
CREATE VIEW v_duplicate_pairs AS
SELECT p.id AS photo_id,k.id AS keeper_id,p.owner_id,
  coalesce(pf.version||':'||pf.status||':'||pf.updated_at,'pending') || '/' ||
  coalesce(kf.version||':'||kf.status||':'||kf.updated_at,'pending') || '/' ||
  coalesce((SELECT max(r.id) FROM duplicate_retries r WHERE r.photo_id=p.id AND r.keeper_id=k.id),0) AS inputs
FROM dup_group_members d
JOIN photos p ON p.id=d.photo_id
JOIN dup_group_members kd ON kd.group_id=d.group_id AND kd.suggested_keeper=1
JOIN photos k ON k.id=kd.photo_id AND k.owner_id=p.owner_id
LEFT JOIN stage_runs pf ON pf.photo_id=p.id AND pf.stage='faces'
LEFT JOIN stage_runs kf ON kf.photo_id=k.id AND kf.stage='faces'
WHERE d.suggested_keeper=0 AND p.original_state='present' AND k.original_state='present'
AND NOT EXISTS (SELECT 1 FROM dup_group_members other JOIN photos op ON op.id=other.photo_id
  WHERE other.group_id=d.group_id AND other.suggested_keeper=1
  AND op.owner_id=p.owner_id AND other.photo_id<>k.id);
