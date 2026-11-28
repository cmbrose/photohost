-- Evidence from the review selector's verified gallery, not the original group assignment.
ALTER TABLE face_check_events ADD COLUMN rival_person_id INTEGER;
ALTER TABLE face_check_events ADD COLUMN rival_cosine REAL
    CHECK ((rival_person_id IS NULL AND rival_cosine IS NULL) OR
           (event='assigned' AND arm IS NOT NULL AND prior_person_id IS NOT NULL AND
            rival_cosine IS NOT NULL AND rival_cosine BETWEEN -1.00001 AND 1.00001 AND
            (rival_person_id IS NULL OR (rival_person_id > 0 AND rival_person_id <> prior_person_id))));
