CREATE TABLE photo_label_predictions (
  id INTEGER PRIMARY KEY,
  photo_id INTEGER NOT NULL REFERENCES photos(id),
  label_id INTEGER NOT NULL REFERENCES labels(id),
  score REAL NOT NULL CHECK (score >= 0 AND score <= 1),
  model_version TEXT NOT NULL,
  label_name TEXT NOT NULL,
  prompts TEXT NOT NULL,
  predicted_at TEXT NOT NULL
) STRICT;
CREATE INDEX label_predictions_latest ON photo_label_predictions(photo_id,label_id,id DESC);

CREATE TABLE photo_label_reviews (
  id INTEGER PRIMARY KEY,
  photo_id INTEGER NOT NULL REFERENCES photos(id),
  label_id INTEGER NOT NULL REFERENCES labels(id),
  owner_id INTEGER NOT NULL REFERENCES users(id),
  decision TEXT NOT NULL CHECK (decision IN ('added','removed')),
  reviewed_at TEXT NOT NULL,
  label_name TEXT NOT NULL,
  prompts TEXT NOT NULL,
  prediction_id INTEGER REFERENCES photo_label_predictions(id),
  observed_score REAL CHECK (observed_score >= 0 AND observed_score <= 1)
) STRICT;
CREATE INDEX label_reviews_latest ON photo_label_reviews(photo_id,label_id,id DESC);

CREATE TRIGGER category_review_owner BEFORE INSERT ON photo_label_reviews
WHEN NEW.owner_id <> (SELECT owner_id FROM photos WHERE id=NEW.photo_id)
BEGIN SELECT RAISE(ABORT, 'foreign photo owner'); END;
CREATE TRIGGER category_review_immutable_update BEFORE UPDATE ON photo_label_reviews
BEGIN SELECT RAISE(ABORT, 'category reviews are append-only'); END;
CREATE TRIGGER category_review_immutable_delete BEFORE DELETE ON photo_label_reviews
BEGIN SELECT RAISE(ABORT, 'category reviews are append-only'); END;
CREATE TRIGGER category_prediction_immutable_update BEFORE UPDATE ON photo_label_predictions
BEGIN SELECT RAISE(ABORT, 'category predictions are append-only'); END;
CREATE TRIGGER category_prediction_immutable_delete BEFORE DELETE ON photo_label_predictions
BEGIN SELECT RAISE(ABORT, 'category predictions are append-only'); END;

CREATE VIEW v_photo_labels AS
WITH latest_reviews AS (
  SELECT r.* FROM photo_label_reviews r
  WHERE r.id=(SELECT max(r2.id) FROM photo_label_reviews r2
              WHERE r2.photo_id=r.photo_id AND r2.label_id=r.label_id)
), pairs AS (
  SELECT photo_id,label_id FROM photo_labels
  UNION SELECT photo_id,label_id FROM latest_reviews
)
SELECT pairs.photo_id,pairs.label_id,pl.score,r.decision,r.reviewed_at,
       CASE WHEN r.decision='added' THEN 1
            WHEN r.decision='removed' THEN 0
            ELSE coalesce(pl.score>=0.2,0) END AS included
FROM pairs
LEFT JOIN photo_labels pl USING(photo_id,label_id)
LEFT JOIN latest_reviews r USING(photo_id,label_id);

CREATE VIEW v_category_training AS
SELECT r.id AS review_id,r.owner_id,r.photo_id,p.sha256,r.label_id,r.label_name,r.prompts,
       CASE r.decision WHEN 'added' THEN 1 ELSE 0 END AS target,
       r.reviewed_at,r.observed_score,r.prediction_id,
       pred.model_version,pred.predicted_at,pred.prompts AS prediction_prompts
FROM photo_label_reviews r
JOIN photos p ON p.id=r.photo_id AND p.owner_id=r.owner_id
LEFT JOIN photo_label_predictions pred ON pred.id=r.prediction_id
WHERE r.id=(SELECT max(r2.id) FROM photo_label_reviews r2
            WHERE r2.photo_id=r.photo_id AND r2.label_id=r.label_id);
