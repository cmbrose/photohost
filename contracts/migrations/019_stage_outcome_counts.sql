-- stage_runs keeps only the latest state per photo, so a failure cleared by a
-- later success is otherwise lost. Hourly counts of each terminal outcome keep
-- that history without photo IDs or error text; the worker prunes old hours.
CREATE TABLE stage_outcome_counts (
  hour TEXT NOT NULL,
  stage TEXT NOT NULL CHECK (stage IN
    ('metadata','thumbs','phash','embed','faces','geocode','classify','group')),
  version TEXT NOT NULL,
  outcome TEXT NOT NULL CHECK (outcome IN ('done','skipped','failed')),
  category TEXT NOT NULL DEFAULT '' CHECK ((outcome='failed') = (category<>'')),
  count INTEGER NOT NULL CHECK (count > 0),
  PRIMARY KEY (hour, stage, version, outcome, category)
) STRICT, WITHOUT ROWID;
