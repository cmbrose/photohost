ALTER TABLE duplicate_feedback ADD COLUMN label TEXT
  CHECK(label IN ('exact_duplicate','redundant_near_duplicate','keep_both'));

ALTER TABLE junk_decision_log ADD COLUMN duplicate_feedback_id INTEGER
  REFERENCES duplicate_feedback(id);
CREATE INDEX junk_decision_duplicate_feedback
  ON junk_decision_log(duplicate_feedback_id);
