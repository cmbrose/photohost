-- Coalesce existing failures without losing attempts or changing exact-version
-- successes. The family matches worker.pipeline.version_family's first two fields.
CREATE TEMP TABLE stage_failure_families AS
WITH families AS (
  SELECT hour, stage,
    CASE
      WHEN instr(version, ':') = 0
        OR instr(substr(version, instr(version, ':') + 1), ':') = 0 THEN version
      ELSE substr(version, 1,
        instr(version, ':') + instr(substr(version, instr(version, ':') + 1), ':') - 1)
    END AS version,
    outcome, category, count
  FROM stage_outcome_counts
  WHERE outcome = 'failed'
)
SELECT hour, stage, version, outcome, category, sum(count) AS count
FROM families
GROUP BY hour, stage, version, outcome, category;

DELETE FROM stage_outcome_counts WHERE outcome = 'failed';
INSERT INTO stage_outcome_counts (hour, stage, version, outcome, category, count)
SELECT hour, stage, version, outcome, category, count FROM stage_failure_families;
DROP TABLE stage_failure_families;
