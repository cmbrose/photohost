-- NULL marks legacy rows whose context was not recorded.
ALTER TABLE junk_decision_log ADD COLUMN prior_decision TEXT
  CHECK (prior_decision IN ('keep','junk','undecided'));
ALTER TABLE junk_decision_log ADD COLUMN score_model_version TEXT;

ALTER TABLE face_suggestion_undo ADD COLUMN created_at TEXT;
ALTER TABLE face_suggestion_undo ADD COLUMN undone_at TEXT;
