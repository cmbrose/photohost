-- The candidate is junk_decision_log.photo_id. Never infer a historical keeper from today's group.
ALTER TABLE junk_decision_log ADD COLUMN duplicate_keeper_id INTEGER;
ALTER TABLE junk_decision_log ADD COLUMN duplicate_inputs_sha256 TEXT;
ALTER TABLE junk_decision_log ADD COLUMN duplicate_keeper_visibility TEXT CHECK (
    (duplicate_keeper_id IS NULL AND duplicate_inputs_sha256 IS NULL AND duplicate_keeper_visibility IS NULL)
 OR (duplicate_keeper_id IS NOT NULL AND duplicate_keeper_id <> photo_id
     AND duplicate_inputs_sha256 IS NOT NULL AND length(duplicate_inputs_sha256) = 64
     AND duplicate_keeper_visibility IS NOT NULL AND duplicate_keeper_visibility IN ('active','junk_auto','junk_user'))
);
