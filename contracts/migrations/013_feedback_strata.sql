-- Face check assignments record which sampling arm chose the face and the
-- identity margin it was chosen with, so a targeted arm can be analysed
-- separately from the uniform sample. Earlier rows stay NULL: they predate arms
-- and were all uniform. Only assignment events carry arm fields.
ALTER TABLE face_check_events ADD COLUMN arm TEXT CHECK(arm IN ('uniform','low_margin'));
ALTER TABLE face_check_events ADD COLUMN margin REAL;
ALTER TABLE face_check_events ADD COLUMN selector TEXT;
CREATE TRIGGER face_check_events_arm BEFORE INSERT ON face_check_events
WHEN (NEW.arm IS NOT NULL OR NEW.margin IS NOT NULL OR NEW.selector IS NOT NULL)
  AND (NEW.event <> 'assigned' OR NEW.arm IS NULL OR NEW.selector IS NULL)
BEGIN SELECT RAISE(ABORT,'arm fields belong to assignments'); END;

-- Duplicate feedback records both photos' explicit decisions at review time.
-- NULL means a review saved before this was recorded; 'undecided' means no decision.
ALTER TABLE duplicate_feedback ADD COLUMN candidate_decision TEXT
  CHECK(candidate_decision IN ('junk','keep','undecided'));
ALTER TABLE duplicate_feedback ADD COLUMN keeper_decision TEXT
  CHECK(keeper_decision IN ('junk','keep','undecided'));
