-- Zero means no direct preview receipt, not that the crop was never seen.
ALTER TABLE face_batch_label_events ADD COLUMN preview_confirmed INTEGER NOT NULL DEFAULT 0
    CHECK(preview_confirmed IN (0,1) AND (preview_confirmed=0 OR
          (cluster_id IS NOT NULL AND action IN ('name_clusters','merge_clusters','confirm_suggestion'))));
CREATE UNIQUE INDEX ix_face_batch_preview ON face_batch_label_events(batch_key,cluster_id)
    WHERE preview_confirmed=1;
CREATE INDEX ix_face_batch_label_face ON face_batch_label_events(face_id,id);
