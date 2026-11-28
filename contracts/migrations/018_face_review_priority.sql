-- Priority checks are deliberately outside both study arms. They never count as
-- uniform or low-margin samples, and retain the same review eligibility and exits.
ALTER TABLE face_check_events ADD COLUMN priority INTEGER NOT NULL DEFAULT 0
  CHECK(priority IN (0,1));
CREATE TRIGGER face_check_events_priority BEFORE INSERT ON face_check_events
WHEN NEW.priority=1 AND (NEW.event<>'assigned' OR NEW.arm IS NOT NULL
                        OR NEW.margin IS NOT NULL OR NEW.selector IS NOT NULL)
BEGIN SELECT RAISE(ABORT,'priority belongs only to non-study assignments'); END;
