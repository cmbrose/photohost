-- Earlier labels were backfilled from timestamps that do not prove assignment
-- preceded a user action. Keep them, but exclude them from verified training.
ALTER TABLE face_labels ADD COLUMN verified INTEGER NOT NULL DEFAULT 0 CHECK (verified IN (0, 1));

INSERT INTO face_labels(face_id,person_id,labeled_at,verified)
SELECT o.face_id,o.person_id,strftime('%Y-%m-%dT%H:%M:%SZ','now'),1
FROM face_overrides o JOIN faces f ON f.id=o.face_id
JOIN photos p ON p.id=f.photo_id JOIN people pe ON pe.id=o.person_id
WHERE o.person_id IS NOT NULL AND pe.owner_id=p.owner_id
ON CONFLICT(face_id) DO UPDATE SET
  person_id=excluded.person_id,labeled_at=excluded.labeled_at,verified=1;
