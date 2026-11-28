-- Historical writes, not independent reviews of every member. No legacy backfill.
CREATE TABLE face_batch_label_events (
  id INTEGER PRIMARY KEY,
  batch_key TEXT NOT NULL CHECK(length(batch_key)=32),
  action TEXT NOT NULL CHECK(action IN ('name_clusters','merge_clusters','confirm_suggestion','select_faces')),
  owner_id INTEGER NOT NULL,
  face_id INTEGER NOT NULL,
  cluster_id INTEGER,
  person_id INTEGER NOT NULL,
  labeled_at TEXT NOT NULL,
  suggestion_review_id INTEGER,
  CHECK((action='confirm_suggestion') = (suggestion_review_id IS NOT NULL)),
  UNIQUE(batch_key,face_id)
) STRICT;

CREATE TRIGGER face_batch_label_bound BEFORE INSERT ON face_batch_label_events
WHEN NOT EXISTS (
  SELECT 1 FROM face_labels l JOIN faces f ON f.id=l.face_id JOIN photos p ON p.id=f.photo_id
  JOIN people pe ON pe.id=l.person_id AND pe.owner_id=p.owner_id
  WHERE l.face_id=NEW.face_id AND p.owner_id=NEW.owner_id AND f.cluster_id IS NEW.cluster_id
    AND l.verified=1 AND l.person_id=NEW.person_id AND l.labeled_at=NEW.labeled_at
) OR (NEW.suggestion_review_id IS NOT NULL AND NOT EXISTS (
  SELECT 1 FROM face_suggestion_undo u JOIN face_suggestion_reviews r
    ON r.cluster_id=u.cluster_id AND r.person_id=u.person_id AND r.decision='yes'
  WHERE u.id=NEW.suggestion_review_id
    AND u.owner_id=NEW.owner_id AND u.person_id=NEW.person_id AND u.cluster_id=NEW.cluster_id AND u.undone=0
))
BEGIN SELECT RAISE(ABORT,'batch receipt must match its verified face label and review'); END;
CREATE TRIGGER face_batch_label_no_update BEFORE UPDATE ON face_batch_label_events
BEGIN SELECT RAISE(ABORT,'batch label receipts are append-only'); END;
CREATE TRIGGER face_batch_label_no_delete BEFORE DELETE ON face_batch_label_events
BEGIN SELECT RAISE(ABORT,'batch label receipts are append-only'); END;
