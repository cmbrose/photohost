CREATE INDEX junk_decision_photo_latest ON junk_decision_log(photo_id,id DESC);

DROP VIEW v_duplicate_pairs;
CREATE VIEW v_duplicate_pairs AS
SELECT p.id AS photo_id,k.id AS keeper_id,p.owner_id,
  coalesce(pf.version||':'||pf.status||':'||pf.updated_at,'pending') || '/' ||
  coalesce(kf.version||':'||kf.status||':'||kf.updated_at,'pending') || '/' ||
  coalesce((SELECT max(r.id) FROM duplicate_retries r WHERE r.photo_id=p.id AND r.keeper_id=k.id),0) AS inputs
FROM dup_group_members d
JOIN photos p ON p.id=d.photo_id
JOIN dup_group_members kd INDEXED BY ix_dup_group ON kd.group_id=d.group_id AND kd.suggested_keeper=1
-- Keep the keeper lookup after its group member, not an owner-wide photo scan.
CROSS JOIN photos k ON k.id=kd.photo_id AND k.owner_id=p.owner_id
LEFT JOIN stage_runs pf ON pf.photo_id=p.id AND pf.stage='faces'
LEFT JOIN stage_runs kf ON kf.photo_id=k.id AND kf.stage='faces'
WHERE d.suggested_keeper=0 AND p.original_state='present' AND k.original_state='present'
AND NOT EXISTS (SELECT 1 FROM dup_group_members other JOIN photos op ON op.id=other.photo_id
  WHERE other.group_id=d.group_id AND other.suggested_keeper=1
  AND op.owner_id=p.owner_id AND other.photo_id<>k.id);
