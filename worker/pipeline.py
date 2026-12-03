import json
import logging
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from contracts import (StorageUnavailable, connect, data_root, original_path, require_originals_marker,
                       thumbnail_path, transaction, utcnow)
from contracts.constants import FACE_DIM, IMAGE_DIM, STAGES
from contracts.stages import DEPENDENCIES, digest, shared_base_versions, stage_version

from .geocode import GeoNames
from .governor import Governor
from .grouping import prepare_groups
from .group_replay import replay_page
from .duplicates import shadow_batch
from .images import metadata, open_image, phash, thumbnails
from .models import CLASSIFY_VERSION, FACE_VERSION, IMAGE_VERSION, Models, vector

LOG = logging.getLogger(__name__)
HEARTBEAT_ATTEMPTS = 3
OUTCOME_RETENTION_DAYS = 90
COUNT_OUTCOME = """INSERT INTO stage_outcome_counts(hour,stage,version,outcome,category,count)
                   VALUES (?,?,?,?,?,?) ON CONFLICT(hour,stage,version,outcome,category)
                   DO UPDATE SET count=count+excluded.count"""


def outcome_hour(timestamp):
    return timestamp[:13] + ":00:00Z"


def version_family(version):
    """Keep the first two fields, without model/configuration/dependency suffixes."""
    return ":".join(version.split(":", 2)[:2])


def failure_category(exc):
    """A bounded label for an exception; never the message, which can name photos or paths."""
    name = type(exc).__name__[:64]
    message = str(exc)
    if isinstance(exc, sqlite3.IntegrityError):
        for marker, kind in (("FOREIGN KEY", "foreign_key"), ("UNIQUE", "unique"),
                             ("NOT NULL", "not_null"), ("CHECK", "check")):
            if marker in message:
                return f"{name}:{kind}"
    if isinstance(exc, sqlite3.OperationalError) and ("locked" in message or "busy" in message):
        return f"{name}:locked"
    return name


def update_photo(db, photo_id, values):
    db.execute("UPDATE photos SET " + ",".join(f"{key}=?" for key in values) + " WHERE id=?",
               (*values.values(), photo_id))


def queue_missing_thumbnails(db, root):
    """Restore omitted previews without resetting recognition or human decisions."""
    require_originals_marker(root)
    needed = reset = 0
    with transaction(db):
        for photo in db.execute("SELECT id,sha256 FROM photos WHERE original_state='present'"):
            paths = [thumbnail_path(photo["sha256"], size, root) for size in (256, 1600)]
            if all(path.is_file() and not path.is_symlink() and path.stat().st_size for path in paths):
                continue
            needed += 1
            reset += db.execute(
                """UPDATE stage_runs SET status='failed',attempts=0,run_after=NULL,
                   error='Derived thumbnails missing after restore',updated_at=?
                   WHERE photo_id=? AND stage='thumbs'""", (utcnow(), photo["id"])).rowcount
    return {"missing_previews": needed, "thumbnail_rows_requeued": reset}


def screen_size(width, height):
    return tuple(sorted((width or 0, height or 0))) in {
        tuple(sorted(pair)) for pair in ((720, 1280), (750, 1334), (828, 1792), (1080, 1920),
                                        (1080, 2160), (1080, 2340), (1080, 2400), (1125, 2436),
                                        (1170, 2532), (1179, 2556), (1242, 2688), (1284, 2778),
                                        (1290, 2796), (1440, 2560), (1440, 3200), (1920, 1200),
                                        (2560, 1440), (3840, 2160))}


class Worker:
    def __init__(self, db=None, root=None, models=None, governor=None, *, clock=utcnow,
                 device="cpu", batch_size=100, tolerate_heartbeat_contention=False):
        self.db = db if db is not None else connect("worker")
        self.root = Path(root) if root is not None else data_root()
        self.device = device
        self.models = models if models is not None else Models(self.root, device)
        self.geodata = GeoNames(self.root)
        self.governor = governor if governor is not None else Governor()
        self.clock = clock
        self.batch_size = batch_size
        self.tolerate_heartbeat_contention = tolerate_heartbeat_contention
        self.settings = {}
        self.labels = []
        self.versions = {}
        self.face_model_conflict = None
        self.replay_retry_at = 0.

    def refresh(self):
        self.settings = {r["key"]: json.loads(r["value"]) for r in self.db.execute("SELECT key,value FROM settings")}
        self.labels = [dict(r) for r in self.db.execute("SELECT * FROM labels WHERE enabled=1 ORDER BY id")]
        self.face_model_conflict = self.db.execute(
            "SELECT 1 FROM faces WHERE model_version<>? LIMIT 1", (FACE_VERSION,)).fetchone()
        for label in self.labels:
            label["prompts"] = json.loads(label["prompts"])
            if not label["prompts"] or not all(isinstance(p, str) and p for p in label["prompts"]):
                raise ValueError(f"Label {label['id']} needs nonempty text prompts")
        base_versions = {**shared_base_versions(), "phash": "dct64:sharpness:1",
                         "embed": IMAGE_VERSION, "geocode": self.geodata.version,
                         "classify": f"classify:4:{CLASSIFY_VERSION}:{IMAGE_VERSION}:" + digest([self.labels, {
                             k: v for k, v in self.settings.items() if k.startswith("junk.") and k != "junk.grace_days"}]),
                         "group": f"group:4:{FACE_VERSION}:" + digest({k: v for k, v in self.settings.items() if k.startswith("group.")})}
        # Dependency versions are transitive, so a code bump cannot leave downstream results stale.
        self.versions = {stage: stage_version(stage, base_versions) for stage in STAGES}
        if hasattr(self.models, "vram_gb"):
            self.models.vram_gb = max(.25, float(self.settings.get("limits.gpu_vram_gb", 4)))

    def heartbeat(self, state="running", detail=None):
        for attempt in range(1, HEARTBEAT_ATTEMPTS + 1):
            try:
                with transaction(self.db):
                    self.db.execute(
                        """INSERT INTO service_status(service,heartbeat_at,state,detail) VALUES ('worker',?,?,?)
                           ON CONFLICT(service) DO UPDATE SET heartbeat_at=excluded.heartbeat_at,
                           state=excluded.state,detail=excluded.detail""",
                        (self.clock(), state, json.dumps(detail or {})))
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", None)
                if code is None or code & 0xff not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                if attempt == HEARTBEAT_ATTEMPTS:
                    LOG.warning("Worker heartbeat contention exhausted %s attempts (sqlite_code=%s); %s",
                                attempt, code, "deferring status update" if self.tolerate_heartbeat_contention
                                else "failing required status update")
                    if not self.tolerate_heartbeat_contention:
                        raise
                    return False
                delay = .1 * attempt
                LOG.warning("Worker heartbeat contention (attempt %s/%s, sqlite_code=%s); retrying in %.1fs",
                            attempt, HEARTBEAT_ATTEMPTS, code, delay)
                time.sleep(delay)
            else:
                if attempt > 1:
                    LOG.info("Worker heartbeat recovered after %s attempts", attempt)
                return True

    def recover(self):
        # One process holds the CLI lock, so all running rows belong to an interrupted predecessor.
        now = self.clock()
        with transaction(self.db):
            self.db.executemany(COUNT_OUTCOME, [
                (outcome_hour(now), r["stage"], version_family(r["version"]), "failed", "Interrupted", r["count"])
                for r in self.db.execute("SELECT stage,version,count(*) AS count FROM stage_runs "
                                         "WHERE status='running' GROUP BY stage,version")])
            self.db.execute("UPDATE stage_runs SET status='failed',attempts=max(0,attempts-1),"
                            "run_after=NULL,error='Interrupted worker; recovering',updated_at=? WHERE status='running'",
                            (now,))

    def retry_failed(self):
        with transaction(self.db):
            self.db.execute("UPDATE stage_runs SET attempts=0,run_after=NULL,updated_at=? WHERE status='failed'", (self.clock(),))

    def eligible(self, photo_id, stage):
        for dependency in DEPENDENCIES[stage]:
            row = self.db.execute("SELECT status,version FROM stage_runs WHERE photo_id=? AND stage=?",
                                  (photo_id, dependency)).fetchone()
            if not row or row["status"] != "done" or row["version"] != self.versions[dependency]:
                return False
        row = self.db.execute("SELECT * FROM stage_runs WHERE photo_id=? AND stage=?", (photo_id, stage)).fetchone()
        if row is None or row["version"] != self.versions[stage]:
            return True
        if stage == "group" and row["status"] == "done":
            # Reconcile a bounded global backlog even if every per-photo stage is current.
            pending = self.db.execute(
                """SELECT 1 FROM faces f JOIN photos p ON p.id=f.photo_id
                   WHERE p.owner_id=(SELECT owner_id FROM photos WHERE id=?)
                   AND p.original_state='present' AND f.model_version=? AND f.cluster_id IS NULL LIMIT 1""",
                (photo_id, FACE_VERSION)).fetchone()
            if pending:
                return True
        return (row["status"] == "failed" and row["attempts"] < 3
                and (row["run_after"] is None or row["run_after"] <= self.clock()))

    def run_stage(self, photo_id, stage):
        photo = self.db.execute("SELECT * FROM photos WHERE id=?", (photo_id,)).fetchone()
        previous = self.db.execute("SELECT * FROM stage_runs WHERE photo_id=? AND stage=?", (photo_id, stage)).fetchone()
        attempts = previous["attempts"] if previous and previous["version"] == self.versions[stage] else 0
        with transaction(self.db):
            self.db.execute(
                """INSERT INTO stage_runs(photo_id,stage,version,status,attempts,updated_at)
                   VALUES (?,?,?,'running',?,?) ON CONFLICT(photo_id,stage) DO UPDATE SET
                   version=excluded.version,status='running',attempts=excluded.attempts,
                   error=NULL,run_after=NULL,updated_at=excluded.updated_at""",
                (photo_id, stage, self.versions[stage], attempts + 1, self.clock()))
        path = original_path(photo["sha256"], photo["ext"], self.root)
        try:
            if stage not in ("geocode", "classify") and (photo["original_state"] != "present" or not path.is_file()):
                # A detached originals mount must not turn every pending stage into a permanent skip.
                if photo["original_state"] == "present":
                    require_originals_marker(self.root)
                with transaction(self.db):
                    self._finish(photo_id, stage, "skipped")
                return "skipped"
            commit = self.compute(stage, photo, path)
            with transaction(self.db):
                commit(self.db)
                self._finish(photo_id, stage, "done")
                if getattr(commit, "more_work", False):
                    self.db.execute("UPDATE stage_runs SET version=version||':continuation' WHERE photo_id=? AND stage=?",
                                    (photo_id, stage))
            return "done"
        except StorageUnavailable:
            # Leave the row running: the restart's recover() reopens it without spending an attempt.
            raise
        except Exception as exc:
            now = datetime.fromisoformat(self.clock().replace("Z", "+00:00"))
            after = (now + timedelta(seconds=(60, 600, 3600)[min(attempts, 2)])).strftime("%Y-%m-%dT%H:%M:%SZ")
            with transaction(self.db):
                self.db.execute(
                    "UPDATE stage_runs SET status='failed',error=?,run_after=?,updated_at=? WHERE photo_id=? AND stage=?",
                    (f"{type(exc).__name__}: {exc}"[:2000], after, self.clock(), photo_id, stage))
                self._count(stage, "failed", failure_category(exc))
            self.heartbeat("error", {"stage": stage, "photo_id": photo_id, "error": str(exc)[:500]})
            return "failed"

    def _finish(self, photo_id, stage, status):
        self.db.execute("UPDATE stage_runs SET status=?,error=NULL,run_after=NULL,updated_at=? WHERE photo_id=? AND stage=?",
                        (status, self.clock(), photo_id, stage))
        self._count(stage, status)

    def _count(self, stage, outcome, category=""):
        version = self.versions[stage]
        if outcome == "failed":
            version = version_family(version)
        self.db.execute(COUNT_OUTCOME, (outcome_hour(self.clock()), stage, version, outcome, category, 1))

    def prune_outcome_counts(self):
        now = datetime.fromisoformat(self.clock().replace("Z", "+00:00"))
        cutoff = (now - timedelta(days=OUTCOME_RETENTION_DAYS)).strftime("%Y-%m-%dT%H:00:00Z")
        with transaction(self.db):
            self.db.execute("DELETE FROM stage_outcome_counts WHERE hour<?", (cutoff,))

    def compute(self, stage, photo, path):
        photo_id = photo["id"]
        if stage == "metadata":
            sources = list(self.db.execute("SELECT * FROM source_items WHERE photo_id=? ORDER BY id", (photo_id,)))
            values = metadata(path, sources)
        elif stage == "thumbs":
            thumbnails(path, photo, self.root)
            return lambda db: db.execute("UPDATE photos SET thumbs_ready_at=? WHERE id=? AND thumbs_ready_at IS NULL",
                                         (self.clock(), photo_id))
        elif stage == "phash":
            values = phash(path)
        elif stage == "embed":
            embedding = vector(self.models.embed(open_image(path)), IMAGE_DIM).tobytes()
            def commit(db):
                db.execute("DELETE FROM vec_photos WHERE photo_id=?", (photo_id,))
                db.execute("INSERT INTO vec_photos(photo_id,embedding) VALUES (?,?)", (photo_id, embedding))
            return commit
        elif stage == "faces":
            return self.prepare_faces(photo, path)
        elif stage == "geocode":
            values = self.geodata.lookup(photo["lat"], photo["lon"])
        elif stage == "classify":
            return self.prepare_classification(photo)
        elif stage == "group":
            return prepare_groups(self.db, photo, self.settings, self.clock())
        else:
            raise ValueError(f"Unknown stage {stage}")
        return lambda db: update_photo(db, photo_id, values)

    def prepare_faces(self, photo, path):
        if self.face_model_conflict:
            raise RuntimeError("Face model upgrade requires an explicit identity-preserving migration")
        detections = self.models.faces(open_image(path))
        existing = list(self.db.execute("SELECT * FROM faces WHERE photo_id=? ORDER BY x,y", (photo["id"],)))
        if existing and any(f["model_version"] != FACE_VERSION for f in existing):
            raise RuntimeError("Face model upgrade requires an explicit identity-preserving migration")
        # Stable ids protect API face overrides across retries and code-version reruns.
        if existing and (len(existing) != len(detections) or any(
                max(abs(old[k] - new[k]) for k in ("x", "y", "w", "h")) > .02
                for old, new in zip(existing, detections))):
            raise RuntimeError("Changed face detections require identity-preserving migration")
        prepared = [(d, vector(d["embedding"], FACE_DIM).tobytes()) for d in detections]
        def commit(db):
            for index, (detection, embedding) in enumerate(prepared):
                if existing:
                    face_id = existing[index]["id"]
                    db.execute("DELETE FROM vec_faces WHERE face_id=?", (face_id,))
                else:
                    face_id = db.execute(
                        "INSERT INTO faces(photo_id,x,y,w,h,det_score,model_version) VALUES (?,?,?,?,?,?,?)",
                        (photo["id"], *(detection[k] for k in ("x", "y", "w", "h", "det_score")), FACE_VERSION)).lastrowid
                db.execute("INSERT INTO vec_faces(face_id,embedding) VALUES (?,?)", (face_id, embedding))
        return commit

    def prepare_classification(self, photo):
        row = self.db.execute("SELECT embedding FROM vec_photos WHERE photo_id=?", (photo["id"],)).fetchone()
        embedding = vector(np.frombuffer(row[0], dtype="<f4"), IMAGE_DIM)
        scores = self.models.classify(embedding, self.labels) if self.labels else {}
        values = []
        predictions = []
        predicted_at = self.clock()
        model_version = self.versions["classify"]
        score, reason, screenshot = 0.0, None, False
        non_junk_match = False
        for label in self.labels:
            probability = float(scores[label["id"]])
            if not np.isfinite(probability) or not 0 <= probability <= 1:
                raise ValueError("Classification returned an invalid probability")
            values.append((photo["id"], label["id"], probability))
            predictions.append((photo["id"], label["id"], probability, model_version,
                                label["name"], json.dumps(label["prompts"]), predicted_at))
            if not label["junk_reason"] and probability >= .2:
                non_junk_match = True
            if label["junk_reason"] and probability > score:
                score, reason = probability, label["junk_reason"]
                screenshot = label["name"].lower() in ("screenshot", "screenshots")
        if non_junk_match:
            score, reason, screenshot = 0.0, None, False
        duplicate = self.db.execute("SELECT suggested_keeper FROM dup_group_members WHERE photo_id=?", (photo["id"],)).fetchone()
        if duplicate and not duplicate[0] and score < .85:
            score, reason, screenshot = .85, "near-duplicate", False
        if photo["sharpness"] is not None and photo["sharpness"] < 20 and score < .65:
            score, reason, screenshot = .65, "blurry or dark", False
        auto = float(self.settings.get("junk.auto_threshold", .95))
        triage = float(self.settings.get("junk.triage_threshold", .5))
        safe_auto = (screenshot and not photo["camera_make"] and not photo["camera_model"]
                     and screen_size(photo["width"], photo["height"]))
        tier = "auto" if safe_auto and score >= auto else "triage" if score >= triage else "none"
        columns = dict(junk_score=score, junk_reason=reason, junk_tier=tier,
                       junk_tiered_at=self.clock() if photo["junk_tier"] != tier else photo["junk_tiered_at"])
        def commit(db):
            db.execute("DELETE FROM photo_labels WHERE photo_id=?", (photo["id"],))
            db.executemany("INSERT INTO photo_labels(photo_id,label_id,score) VALUES (?,?,?)", values)
            db.executemany(
                "INSERT INTO photo_label_predictions"
                "(photo_id,label_id,score,model_version,label_name,prompts,predicted_at) VALUES (?,?,?,?,?,?,?)",
                predictions)
            update_photo(db, photo["id"], columns)
        return commit

    def cycle(self):
        self.refresh()
        self.prune_outcome_counts()
        outcomes = {"done": 0, "failed": 0, "skipped": 0}
        paused = False
        # Stage-first traversal ensures the entire cheap browse backlog precedes model work.
        for stage in STAGES:
            candidates = list(self.db.execute(
                "SELECT id FROM photos WHERE original_state='present' OR "
                "(?='geocode' AND lat IS NOT NULL AND lon IS NOT NULL) "
                "OR (?='classify' AND EXISTS(SELECT 1 FROM vec_photos v WHERE v.photo_id=photos.id)) "
                "ORDER BY CASE WHEN ?='geocode' AND lat IS NOT NULL AND lon IS NOT NULL THEN 0 ELSE 1 END, "
                "sort_at DESC,id DESC", (stage, stage, stage)))
            processed = 0
            for photo in candidates:
                if processed >= self.batch_size:
                    break
                if not self.eligible(photo["id"], stage):
                    continue
                if not self.governor.allowed(stage, self.settings, self.device):
                    self.heartbeat("paused", {"stage": stage, "queue_depth": len(candidates), **outcomes})
                    paused = True
                    break
                started = time.monotonic()
                self.heartbeat("running", {"stage": stage, "photo_id": photo["id"], "queue_depth": len(candidates), **outcomes})
                outcomes[self.run_stage(photo["id"], stage)] += 1
                processed += 1
                self.governor.rest(stage, self.settings, self.device, time.monotonic() - started, self.heartbeat)
            if processed >= self.batch_size and stage in ("metadata", "thumbs"):
                break
        if not paused and self.settings.get("review.group_replay_v1") is True and time.monotonic() >= self.replay_retry_at:
            started = time.monotonic()
            try:
                visited = replay_page(self.db, self.clock(),
                                      allowed=lambda: self.governor.allowed("group", self.settings, self.device))
            except sqlite3.DatabaseError:
                LOG.exception("Group suggestion replay failed; retrying in one minute")
                self.replay_retry_at = time.monotonic() + 60
                outcomes["replay_errors"] = 1
            else:
                if visited:
                    self.governor.rest("group", self.settings, self.device, time.monotonic() - started, self.heartbeat)
        shadow_errors = shadow_batch(
            self.db, self.root, self.clock(),
            allowed=lambda: self.governor.allowed("phash", self.settings, self.device),
            rest=lambda elapsed: self.governor.rest("phash", self.settings, self.device, elapsed, self.heartbeat))
        if shadow_errors:
            outcomes["shadow_errors"] = shadow_errors
        final = "paused" if paused else "error" if outcomes["failed"] or shadow_errors or outcomes.get("replay_errors") else "running"
        self.heartbeat(final, outcomes)
        return outcomes
