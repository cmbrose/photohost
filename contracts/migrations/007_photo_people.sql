-- People the user tagged on a photo; may coexist with a detected face association.
CREATE TABLE photo_people (
  photo_id INTEGER NOT NULL REFERENCES photos(id),
  person_id INTEGER NOT NULL REFERENCES people(id),
  added_at TEXT NOT NULL,
  PRIMARY KEY (photo_id, person_id)
) STRICT;
CREATE INDEX photo_people_person ON photo_people(person_id);

CREATE TRIGGER photo_people_owner BEFORE INSERT ON photo_people
WHEN (SELECT owner_id FROM people WHERE id=NEW.person_id)
     IS NOT (SELECT owner_id FROM photos WHERE id=NEW.photo_id)
BEGIN SELECT RAISE(ABORT, 'foreign person owner'); END;
CREATE TRIGGER photo_people_owner_update BEFORE UPDATE ON photo_people
WHEN (SELECT owner_id FROM people WHERE id=NEW.person_id)
     IS NOT (SELECT owner_id FROM photos WHERE id=NEW.photo_id)
BEGIN SELECT RAISE(ABORT, 'foreign person owner'); END;

-- Every person in a photo: identified faces plus manual photo tags.
CREATE VIEW v_photo_person AS
SELECT photo_id, person_id FROM v_face_person WHERE person_id IS NOT NULL
UNION
SELECT photo_id, person_id FROM photo_people;

DROP VIEW v_people;
CREATE VIEW v_people AS
SELECT p.id AS person_id, p.owner_id, p.name, p.cover_face_id, p.hidden,
       NULL AS cluster_id, count(DISTINCT named_photo.id) AS photo_count
FROM people p LEFT JOIN v_photo_person pp ON pp.person_id = p.id
LEFT JOIN photos named_photo ON named_photo.id=pp.photo_id AND named_photo.owner_id=p.owner_id
                            AND named_photo.visibility='active'
GROUP BY p.id
UNION ALL
SELECT NULL, ph.owner_id, NULL, min(f.id), 0, f.cluster_id,
       count(DISTINCT f.photo_id)
FROM faces f JOIN photos ph ON ph.id = f.photo_id
JOIN v_face_person fp ON fp.face_id = f.id
WHERE fp.unnamed_cluster_id IS NOT NULL AND ph.visibility='active'
GROUP BY ph.owner_id, f.cluster_id;
