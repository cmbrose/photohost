"""Inputs shared by the offline scorer and the live validator. No writes or study data."""
import hashlib
import json

from .constants import FACE_VERSION

VERSION = "group-replay:1"
MAX_REFERENCES = 4096
MAX_DUPLICATES = 32768
MAX_MEMBERS = 16
PAGE = 12

# face_labels.verified also marks imputed cluster members. Require an actual
# current individual decision or the one crop confirmed for the group action.
REFERENCES = """
    SELECT f.id AS face_id,l.person_id,f.photo_id,f.cluster_id,f.x,f.y,f.w,f.h,
           substr(p.taken_at_local,1,10) AS day,v.embedding
    FROM face_labels l CROSS JOIN faces f ON f.id=l.face_id JOIN photos p ON p.id=f.photo_id
    LEFT JOIN face_overrides o ON o.face_id=f.id
    LEFT JOIN cluster_person cp ON cp.cluster_id=f.cluster_id
    LEFT JOIN people pe ON pe.id=l.person_id
    LEFT JOIN vec_faces v ON v.face_id=f.id
    WHERE l.verified=1 AND p.owner_id=? AND p.visibility='active' AND p.thumbs_ready_at IS NOT NULL
      AND f.model_version=?
      AND (CASE WHEN o.face_id IS NOT NULL THEN o.person_id ELSE cp.person_id END) IS l.person_id
      AND ((l.person_id IS NULL AND o.face_id IS NOT NULL)
           OR (pe.owner_id=p.owner_id AND pe.name<>'' AND pe.hidden=0))
      AND NOT EXISTS (SELECT 1 FROM face_label_rejections r WHERE r.face_id=f.id AND r.person_id=l.person_id)
      AND ((o.face_id IS NOT NULL AND EXISTS (
              SELECT 1 FROM face_correction_events e
              WHERE e.id=(SELECT max(last.id) FROM face_correction_events last WHERE last.face_id=f.id)
                AND e.source='picker_v1' AND e.new_person_id IS l.person_id AND e.reviewed_at=l.labeled_at))
           OR EXISTS (
              SELECT 1 FROM face_batch_label_events b WHERE b.face_id=f.id AND b.owner_id=p.owner_id
                AND b.person_id=l.person_id AND b.labeled_at=l.labeled_at
                AND ((b.action='select_faces' AND o.person_id=b.person_id)
                  OR (b.preview_confirmed=1 AND b.cluster_id=f.cluster_id AND cp.person_id=b.person_id
                      AND (b.suggestion_review_id IS NULL OR EXISTS (
                         SELECT 1 FROM face_suggestion_undo u JOIN face_suggestion_reviews r
                           ON r.cluster_id=u.cluster_id AND r.person_id=u.person_id AND r.decision='yes'
                         WHERE u.id=b.suggestion_review_id AND u.undone=0 AND u.owner_id=b.owner_id
                           AND u.cluster_id=b.cluster_id AND u.person_id=b.person_id))))))
    ORDER BY l.face_id LIMIT ?"""

MEMBERS = """
    SELECT f.id AS face_id,p.owner_id,f.photo_id,p.taken_at_local,substr(p.taken_at_local,1,10) AS day,
           f.x,f.y,f.w,f.h,
           (f.model_version=? AND p.visibility='active' AND p.thumbs_ready_at IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM face_overrides o WHERE o.face_id=f.id)
            AND NOT EXISTS (SELECT 1 FROM face_labels l WHERE l.face_id=f.id)
            AND NOT EXISTS (SELECT 1 FROM face_label_rejections r WHERE r.face_id=f.id)) AS eligible,
           v.embedding
    FROM faces f JOIN photos p ON p.id=f.photo_id LEFT JOIN vec_faces v ON v.face_id=f.id
    WHERE f.cluster_id=? AND NOT EXISTS (SELECT 1 FROM cluster_person WHERE cluster_id=?)
      AND NOT EXISTS (SELECT 1 FROM face_suggestion_reviews WHERE cluster_id=?)
      AND NOT EXISTS (SELECT 1 FROM face_suggestion_undo WHERE cluster_id=?)
    ORDER BY f.id LIMIT ?"""

DUPLICATE_DAYS = """
    SELECT d.group_id,substr(p.taken_at_local,1,10)
    FROM dup_group_members d CROSS JOIN photos p ON p.id=d.photo_id
    WHERE p.owner_id=? AND p.taken_at_local IS NOT NULL LIMIT ?"""


def gallery_inputs(db, owner):
    refs = db.execute(REFERENCES, (owner, FACE_VERSION, MAX_REFERENCES + 1)).fetchall()
    if not refs or len(refs) > MAX_REFERENCES or any(r["embedding"] is None for r in refs):
        return None
    days = db.execute(DUPLICATE_DAYS, (owner, MAX_DUPLICATES + 1)).fetchall()
    if len(days) > MAX_DUPLICATES:
        return None
    # Even an unlabelled duplicate can bridge two capture days. Use the whole
    # owner's duplicate graph, not just the photos with reference embeddings.
    parents, first = {}, {}

    def root(day):
        parents.setdefault(day, day)
        while day != parents[day]:
            parents[day] = parents[parents[day]]
            day = parents[day]
        return day

    for group, day in days:
        a, b = root(day), root(first.setdefault(group, day))
        parents[max(a, b)] = min(a, b)
    families = {day: root(day) for day in parents}
    return refs, families, digest(refs, families)


def digest(rows, families):
    result = hashlib.sha256()
    for row in rows:
        metadata = (*row[:-1], families.get(row["day"], row["day"]))
        result.update(json.dumps(metadata, separators=(",", ":")).encode())
        result.update(row["embedding"])
    return result.hexdigest()


def eligible_members(db, cluster):
    members = db.execute(MEMBERS, (FACE_VERSION, cluster, cluster, cluster, cluster, MAX_MEMBERS + 1)).fetchall()
    if not members or len(members) > MAX_MEMBERS:
        return []
    owner = members[0]["owner_id"]
    if any(not m["eligible"] or not m["day"] or m["owner_id"] != owner or m["embedding"] is None for m in members):
        return []
    return members


def current_suggestions(db, owner, person, *, cluster=None):
    """Caller holds a read snapshot (or the review write transaction). No cache hit is evidence by itself."""
    if not db.execute("SELECT 1 FROM settings WHERE key='review.group_replay_v1' AND value='true'").fetchone():
        return []
    where = "" if cluster is None else " AND cluster_id=?"
    args = (owner, person, VERSION) if cluster is None else (owner, person, VERSION, cluster)
    hits = db.execute(f"""SELECT * FROM group_replay_suggestions
        WHERE owner_id=? AND person_id=? AND version=?{where} ORDER BY score DESC,cluster_id LIMIT ?""",
                      (*args, PAGE * 2)).fetchall()
    if not hits:
        return []
    gallery = gallery_inputs(db, owner)
    if gallery is None:
        return []
    _, families, signature = gallery
    result = []
    for hit in hits:
        if signature != hit["gallery_digest"]:
            continue
        members = eligible_members(db, hit["cluster_id"])
        if not members or members[0]["owner_id"] != owner or digest(members, families) != hit["members_digest"]:
            continue
        face = next((m for m in members if m["face_id"] == hit["face_id"]), None)
        if face is not None:
            token = hashlib.sha256(json.dumps(tuple(hit)).encode()).hexdigest()
            result.append({"cluster_id": hit["cluster_id"], "face_id": hit["face_id"],
                           "taken_at_local": face["taken_at_local"], "similarity": hit["score"],
                           "source": "reviewed_examples", "replay_token": token})
    return result
