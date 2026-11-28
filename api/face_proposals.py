"""Single-face, opt-in manual review of frozen private name proposals."""
import hashlib
import json

from pydantic import Field, field_validator

from contracts.constants import FACE_VERSION
from .review_priority import PriorityEntry, PriorityFile, read_manifest


class ProposalEntry(PriorityEntry):
    person_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class ProposalFile(PriorityFile):
    model: str = Field(pattern=r"^[a-z0-9][a-z0-9:._-]{0,79}$")
    entries: list[ProposalEntry] = Field(max_length=128)

    @field_validator("entries")
    @classmethod
    def distinct_faces(cls, entries):
        if len({(e.owner_id, e.face_id) for e in entries}) != len(entries):
            raise ValueError("Only one proposed person per face is allowed")
        return entries


ELIGIBLE = """
    WITH hints(position,face_id,person_id,photo_sha,person_sha) AS (VALUES {values})
    SELECT f.id face_id,p.id photo_id,pe.id person_id,pe.name,pe.created_at,p.taken_at_local,p.sha256,
           h.person_sha person_sha256
    FROM hints h CROSS JOIN faces f ON f.id=h.face_id
    JOIN photos p ON p.id=f.photo_id AND p.owner_id=?
    JOIN people pe ON pe.id=h.person_id AND pe.owner_id=p.owner_id
    WHERE pe.name IS NOT NULL AND pe.hidden=0 AND p.visibility='active' AND p.thumbs_ready_at IS NOT NULL
      AND f.model_version=? AND p.sha256=h.photo_sha AND f.cluster_id IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM cluster_person c WHERE c.cluster_id=f.cluster_id)
      AND NOT EXISTS (SELECT 1 FROM face_labels l WHERE l.face_id=f.id)
      AND NOT EXISTS (SELECT 1 FROM face_overrides o WHERE o.face_id=f.id)
      AND NOT EXISTS (SELECT 1 FROM face_label_rejections r WHERE r.face_id=f.id)
      AND NOT EXISTS (SELECT 1 FROM face_suggestion_reviews r WHERE r.cluster_id=f.cluster_id)
      AND NOT EXISTS (SELECT 1 FROM face_suggestion_undo u WHERE u.cluster_id=f.cluster_id)
      AND NOT EXISTS (SELECT 1 FROM face_check_events e WHERE e.owner_id=p.owner_id AND e.face_id=f.id
                      AND e.event IN ('response','skipped'))
      AND NOT EXISTS (SELECT 1 FROM face_proposal_events e WHERE e.owner_id=p.owner_id AND e.face_id=f.id
                      AND e.event NOT IN ('offered','exposed'))
      AND NOT EXISTS (SELECT 1 FROM face_blind_events e WHERE e.owner_id=p.owner_id AND e.face_id=f.id
                      AND e.event <> 'offered')
    ORDER BY h.position
"""


def person_fingerprint(owner, person, created_at, name):
    return hashlib.sha256(json.dumps([owner, person, created_at, name]).encode()).hexdigest()


def eligible_proposals(db, root, owner):
    manifest = read_manifest(root, "face-name-proposals.json", ProposalFile)
    if manifest is None:
        return []
    entries = [e for e in manifest.entries if e.owner_id == owner]
    if not entries:
        return []
    sql = ELIGIBLE.format(values=",".join("(?,?,?,?,?)" for _ in entries))
    args = [v for i, e in enumerate(entries) for v in (i, e.face_id, e.person_id, e.photo_sha256, e.person_sha256)]
    result = []
    for row in db.execute(sql, [*args, owner, FACE_VERSION]):
        item = dict(row)
        identity = item.pop("person_sha256")
        if person_fingerprint(owner, item["person_id"], item.pop("created_at"), item["name"]) != identity:
            continue
        key = [manifest.model, owner, item["face_id"], item["person_id"], item["sha256"], identity]
        item["proposal_key"] = hashlib.sha256(json.dumps(key).encode()).hexdigest()
        item["model"] = manifest.model
        result.append(item)
    return result
