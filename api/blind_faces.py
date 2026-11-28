"""A neutral identity queue. Only a human's named answer can label a library face."""
import hashlib
import json
import logging
from datetime import date
from typing import Annotated, Literal

from fastapi import Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from contracts import transaction, utcnow
from contracts.constants import FACE_VERSION
from .review_priority import PriorityFile, read_manifest

LOG = logging.getLogger(__name__)
HEX64 = r"^[a-f0-9]{64}$"


def fingerprint(values):
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def roster(db, owner):
    return [tuple(r) for r in db.execute("""SELECT id,name,created_at FROM people
        WHERE owner_id=? AND name IS NOT NULL AND hidden=0 ORDER BY name COLLATE NOCASE,id""", (owner,))]


def offer_binding(manifest, subject):
    return fingerprint([manifest.study, manifest.owner_id, manifest.roster_sha256,
                        subject.face_id, subject.item_key, subject.state_sha256])


def capture_days(db, owner, items):
    # Presentation only: keep dates out of the frozen SUBJECTS fingerprint and offer binding.
    if not items:
        return {}
    hashes = [photo_sha for _, photo_sha in items]
    marks = ",".join("?" for _ in hashes)
    days = {}
    for photo_sha, local in db.execute(
        f"SELECT sha256,taken_at_local FROM photos WHERE owner_id=? AND sha256 IN ({marks})", [owner, *hashes]
    ):
        try:
            days[photo_sha] = date.fromisoformat(local[:10]).isoformat() if local else None
        except ValueError:
            days[photo_sha] = None
    return days


class Subject(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    face_id: int = Field(gt=0)
    item_key: str = Field(pattern=r"^[a-f0-9]{32}$")
    state_sha256: str = Field(pattern=HEX64)


class Manifest(PriorityFile):
    study: str = Field(pattern=r"^[a-z0-9][a-z0-9:_-]{0,63}$")
    owner_id: int = Field(gt=0, strict=True)
    roster_sha256: str = Field(pattern=HEX64)
    entries: list[Subject] = Field(max_length=128)

    @model_validator(mode="after")
    def unique(self):
        if len({s.item_key for s in self.entries}) != len(self.entries) or len({s.face_id for s in self.entries}) != len(self.entries):
            raise ValueError("Duplicate blind review subject")
        return self


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    response: Literal["named", "none", "not_face", "unsure", "skipped"]
    person_id: int | None = Field(default=None, gt=0, strict=True)
    save_to_library: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def named_only(self):
        if (self.response == "named") != (self.person_id is not None):
            raise ValueError("Choose one name only for a named answer")
        if self.save_to_library and self.response != "named":
            raise ValueError("Only a named answer can save a library label")
        return self


UNTOUCHED_SUBJECTS = """
    SELECT f.id face_id,f.photo_id,p.sha256,f.model_version,f.x,f.y,f.w,f.h,f.cluster_id,cp.person_id
    FROM faces f CROSS JOIN photos p ON p.id=f.photo_id LEFT JOIN cluster_person cp ON cp.cluster_id=f.cluster_id
    WHERE f.id IN ({marks}) AND p.owner_id=? AND p.visibility='active' AND p.thumbs_ready_at IS NOT NULL
      AND f.model_version=?
      AND NOT EXISTS (SELECT 1 FROM face_labels l WHERE l.face_id=f.id)
      AND NOT EXISTS (SELECT 1 FROM face_overrides o WHERE o.face_id=f.id)
      AND NOT EXISTS (SELECT 1 FROM face_label_rejections r WHERE r.face_id=f.id)
      AND NOT EXISTS (SELECT 1 FROM face_suggestion_reviews r WHERE r.cluster_id=f.cluster_id)
      AND NOT EXISTS (SELECT 1 FROM face_suggestion_undo u WHERE u.cluster_id=f.cluster_id)
      AND NOT EXISTS (SELECT 1 FROM face_check_events e WHERE e.owner_id=p.owner_id AND e.face_id=f.id)
      AND NOT EXISTS (SELECT 1 FROM face_proposal_events e WHERE e.owner_id=p.owner_id AND e.face_id=f.id)
"""
SUBJECTS = UNTOUCHED_SUBJECTS + """
      AND NOT EXISTS (SELECT 1 FROM face_blind_events e WHERE e.owner_id=p.owner_id AND e.face_id=f.id
                      AND e.event NOT IN ('offered','exposed'))
"""


def cards(db, owner, page):
    days = capture_days(db, owner, page)
    return [{"item_key": key, "crop_url": f"/photos/media/face/{face_id}?require_ready=true",
             "thumbnail_url": f"/photos/media/thumb/{sha}/256", "capture_day": days[sha]}
            for (key, face_id), sha in page]


def available(db, root, owner):
    try:
        manifest = read_manifest(root, "face-blind-review.json", Manifest)
    except (ValueError, OSError):
        LOG.error("Blind face study manifest is invalid or unreadable")
        raise HTTPException(503, "Blind face review is unavailable") from None
    if manifest is None or manifest.owner_id != owner or not manifest.entries:
        return None, [], []
    ids = [s.face_id for s in manifest.entries]
    query = SUBJECTS.format(marks=",".join("?" for _ in ids))
    rows = {r["face_id"]: r for r in db.execute(query, [*ids, owner, FACE_VERSION])}
    items = [(s, rows[s.face_id]["sha256"]) for s in manifest.entries
             if s.face_id in rows and fingerprint(tuple(rows[s.face_id])) == s.state_sha256]
    if not items:
        return manifest, [], []
    people = roster(db, owner)
    if fingerprint(people) != manifest.roster_sha256:
        raise HTTPException(409, "The list of people changed. This study must be refreshed.")
    return manifest, items, people


def register(app, database, current_user, enabled, face_state, apply_face_label):
    DB = Annotated[object, Depends(database, scope="function")]
    Owner = Annotated[int, Depends(current_user)]
    base = "/photos/api/blind-faces"

    def record(db, owner, manifest, subject, event, chosen=None):
        bound = offer_binding(manifest, subject)
        written = db.execute("""INSERT INTO face_blind_events(owner_id,face_id,study,item_key,binding,event,chosen_person_id,created_at)
            VALUES (?,?,?,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            ON CONFLICT(owner_id,face_id,study,item_key,event) DO NOTHING""",
            (owner, subject.face_id, manifest.study, subject.item_key, bound, event, chosen))
        if not written.rowcount and not db.execute("""SELECT 1 FROM face_blind_events WHERE owner_id=? AND face_id=?
                AND study=? AND item_key=? AND event=? AND binding=?""",
                (owner, subject.face_id, manifest.study, subject.item_key, event, bound)).fetchone():
            raise HTTPException(409, "The review changed. A new study key is required.")
        return written.lastrowid

    def apply_name(db, owner, answer_id, face_id, person_id):
        face = face_state(db, face_id, owner)
        db.execute("""INSERT INTO face_blind_name_applications(answer_id,source,prior_person_id,applied_at)
                      VALUES (?,'answer',?,?)""", (answer_id, face["person_id"], utcnow()))
        apply_face_label(db, face_id, face, person_id, explicit=True)

    def offered(db, owner, key):
        if not enabled(db):
            raise HTTPException(409, "Blind face review is paused")
        manifest, items, people = available(db, app.state.store_root, owner)
        subject = next((s for s, _ in items if s.item_key == key), None)
        if subject is None or not db.execute("""SELECT 1 FROM face_blind_events WHERE owner_id=? AND face_id=?
                AND study=? AND item_key=? AND event='offered' AND binding=?""",
                (owner, subject.face_id, manifest.study, key, offer_binding(manifest, subject))).fetchone():
            raise HTTPException(409, "This face is no longer available for this review.")
        return manifest, subject, people

    @app.post(base + "/earlier-names/apply", status_code=410)
    @app.post(base + "/reopen", status_code=410)
    @app.post(base + "/redo-queue", status_code=410)
    def retired_workflow(owner: Owner):
        raise HTTPException(410, "This temporary blind review workflow has been retired. "
                            "Nothing was changed. Return to Help improve.")

    @app.post(base + "/{key}/redo-exposed", status_code=410)
    @app.post(base + "/{key}/redo-answer", status_code=410)
    def retired_answer(key: str, owner: Owner):
        return retired_workflow(owner)

    @app.post(base + "/queue")
    def blind_batch(db: DB, owner: Owner):
        with transaction(db):
            if not enabled(db):
                return {"enabled": False, "items": [], "people": [], "eligible": 0}
            manifest, items, people = available(db, app.state.store_root, owner)
            page = items[:10]
            for subject, _ in page:
                record(db, owner, manifest, subject, "offered")
            batch = cards(db, owner, [((s.item_key, s.face_id), sha) for s, sha in page])
        return {"enabled": True, "items": batch, "eligible": len(items),
                "people": [{"id": p, "name": name} for p, name, _ in people] if batch else []}

    @app.post(base + "/{key}/exposed", status_code=204)
    def blind_exposed(key: str, db: DB, owner: Owner):
        with transaction(db):
            manifest, subject, _ = offered(db, owner, key)
            record(db, owner, manifest, subject, "exposed")

    @app.post(base + "/{key}/answer", status_code=204)
    def blind_answer(key: str, body: Answer, db: DB, owner: Owner):
        if body.response == "named" and not body.save_to_library:
            # A pre-upgrade tab explicitly promises not to change library names.
            raise HTTPException(409, "Refresh this browser tab to save a name to your library. Nothing was saved.")
        with transaction(db):
            manifest, subject, people = offered(db, owner, key)
            if body.person_id is not None and body.person_id not in {p for p, _, _ in people}:
                raise HTTPException(422, "Choose a name from this study's list")
            answer_id = record(db, owner, manifest, subject, body.response, body.person_id)
            if body.response == "named":
                apply_name(db, owner, answer_id, subject.face_id, body.person_id)
