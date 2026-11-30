import asyncio
import contextlib
import hashlib
import io
import json
import logging
import math
import os
import re
import sqlite3
import struct
import threading
import time
import weakref
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Annotated, Callable, Literal, NamedTuple, get_args
from uuid import uuid4

import anyio
import httpx
import numpy as np
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from contracts import connect, original_path, thumbnail_path, transaction, utcnow
from contracts.constants import DUPLICATE_SHADOW_VERSION, FACE_VERSION, STAGES
from contracts.db import face_feedback_enabled
from contracts.feedback import DUPLICATE_CONFLICT, recent_routine_confirmations, review_progress
from contracts.group_replay import PAGE as SUGGESTIONS_PAGE, VERSION as REPLAY_VERSION, current_suggestions
from contracts.stages import current_faces_stage_version
from contracts.store import data_root
from .backup import nightly_backup
from .changelog import PATH as CHANGELOG_PATH, load as load_changelog
from .blind_faces import available as blind_faces_available, register as register_blind_faces
from .face_proposals import eligible_proposals
from .search import ModelUnavailable, TextEncoder, parse_people_query
from .review_priority import load_face_priority
from .memories import register as register_memories
from .suggestions import register as register_suggestions

PREFIX = "/photos"
API = PREFIX + "/api"
FRONTEND = Path(__file__).parent / "frontend" / "dist"
NO_CACHE = {"Cache-Control": "no-store"}
ORIGINAL_CACHE = {"Cache-Control": "private, no-cache"}


class FaceCheckScores(NamedTuple):
    has_vector: bool
    margin: float | None = None
    rival_id: int | None = None
    rival_cosine: float | None = None


class HashedAssets(StaticFiles):
    # Vite names every file under dist/assets by content hash, so a cached copy never goes stale;
    # without this, browsers revalidate each asset (an extra round trip apiece on mobile links).
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.status_code in (200, 304):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


# Photos without thumbnails stay out of browse views; pairs need both photos ready.
PAIR_READY = ("NOT EXISTS (SELECT 1 FROM photos ready WHERE ready.id IN (pair.photo_id,pair.keeper_id) "
              "AND ready.thumbs_ready_at IS NULL)")
# CROSS JOIN pins the small group lookup first; otherwise SQLite may scan every owner photo per group.
TRIAGE_GROUP_MEMBERS = (
    "SELECT p.*,d.suggested_keeper FROM dup_group_members d CROSS JOIN photos p ON p.id=d.photo_id "
    "WHERE d.group_id=? AND p.owner_id=? AND p.thumbs_ready_at IS NOT NULL "
    "ORDER BY p.sharpness DESC,(p.width*p.height) DESC,p.sort_at,p.id")
LOG = logging.getLogger(__name__)
DEFAULT_ALLOWED_HOSTS = "localhost,127.0.0.1,::1"
# Below the proxy's 60 s timeout, leaving time to return an explicit failure.
QUERY_BUDGET_SECONDS = 30
# Requests holding a database connection at once; the rest wait up to the admission time, then get
# 503. Keeps a burst of slow reads from taking every thread-pool worker (40) or piling up unbounded.
DB_REQUEST_SLOTS = 8
DB_ADMISSION_WAIT_SECONDS = 10

def allowed_hosts_from_env():
    raw = os.environ.get("PHOTOHOST_ALLOWED_HOSTS") or DEFAULT_ALLOWED_HOSTS
    return frozenset(h.strip().strip("[]").lower() for h in raw.split(",") if h.strip())


def host_name(header):
    """Return the hostname of a Host header without its port (IPv6 brackets removed)."""
    header = header.strip().lower()
    if header.startswith("["):
        end = header.find("]")
        return header[1:end] if end > 0 else ""
    return header.rsplit(":", 1)[0] if header.count(":") == 1 else header


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def same_origin(headers):
    """False when a state-changing request was issued by a page on another origin."""
    site = headers.get("sec-fetch-site")
    if site is not None and site not in ("same-origin", "none"):
        return False
    origin = headers.get("origin")
    if origin is None:
        return True
    scheme, _, netloc = origin.partition("://")
    return scheme in ("http", "https") and bool(netloc) and host_name(netloc) == host_name(headers.get("host", ""))


def current_user() -> int:
    """The single-user boundary; replace here when authentication is introduced."""
    return 1


def client_id_locked(db, owner):
    # Changing the app registration while signed in would let a LAN client
    # redirect the next consent prompt; it may only change once signed out.
    row = db.execute("SELECT state FROM auth_state WHERE owner_id=?", (owner,)).fetchone()
    return row is not None and row[0] != "signed_out"


class ReadBudget:
    """SQLite progress handler that interrupts a read once its deadline passes."""

    def __init__(self, seconds):
        self.seconds = seconds
        self.restart()

    def restart(self):
        self.deadline = time.monotonic() + self.seconds
        self.interrupted = False

    def __call__(self):
        self.interrupted = time.monotonic() > self.deadline
        return self.interrupted


class ServerBusy(Exception):
    """Every database slot stayed busy for the whole admission wait."""


class RequestSlots:
    """Bounds how many requests hold a database connection at once."""

    def __init__(self, slots, wait_seconds):
        self.slots, self.wait_seconds = slots, wait_seconds
        # One semaphore per event loop: tests may serve the same app from several loops.
        self._semaphores = weakref.WeakKeyDictionary()

    @asynccontextmanager
    async def hold(self):
        loop = asyncio.get_running_loop()
        semaphore = self._semaphores.get(loop)
        if semaphore is None:
            semaphore = self._semaphores[loop] = asyncio.Semaphore(self.slots)
        try:
            async with asyncio.timeout(self.wait_seconds):
                await semaphore.acquire()
        except TimeoutError:
            raise ServerBusy from None
        try:
            yield
        finally:
            semaphore.release()


def open_request_db(request):
    # sqlite-vec's embedding chunks exceed the default 2 MiB page cache, causing
    # repeated reads during a full face-check scan. Other requests keep the default.
    cache_size_kib = 65536 if request.method == "POST" and request.url.path == API + "/face-check/queue" else None
    db = connect("api", request.app.state.db_path, check_same_thread=False, cache_size_kib=cache_size_kib)
    if request.method in SAFE_METHODS:
        request.state.read_budget = ReadBudget(request.app.state.query_budget)
        db.set_progress_handler(request.state.read_budget, 10_000)
    return db


async def interrupt_on_disconnect(request, db):
    # The body is already read (safe methods have none), so the next message is the disconnect.
    while (await request.receive())["type"] != "http.disconnect":
        pass
    request.state.client_gone = True
    db.interrupt()


@asynccontextmanager
async def request_db(request):
    # Database routes are sync, so FastAPI runs them in its thread pool and a slow query never
    # holds the event loop. The request owns its connection exclusively: open, route code and
    # close run one after another (the thread pool never abandons a running route, even when the
    # request is cancelled), so the connection may cross threads but is never used concurrently.
    db = await anyio.to_thread.run_sync(open_request_db, request)
    watcher = asyncio.create_task(interrupt_on_disconnect(request, db)) if request.method in SAFE_METHODS else None
    try:
        yield db
    finally:
        with anyio.CancelScope(shield=True):
            if watcher is not None:
                watcher.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watcher
            await anyio.to_thread.run_sync(db.close)


async def database(request: Request):
    async with request.app.state.db_slots.hold(), request_db(request) as db:
        yield db


async def unqueued_database(request: Request):
    # Health must answer even when every slot is busy; the thread pool still bounds it.
    async with request_db(request) as db:
        yield db


# Function scope closes the connection and frees the slot when the route returns, not after a
# slow client has finished downloading the response.
DB = Annotated[sqlite3.Connection, Depends(database, scope="function")]
HealthDB = Annotated[sqlite3.Connection, Depends(unqueued_database, scope="function")]
Owner = Annotated[int, Depends(current_user)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Name(Input):
    name: str = Field(min_length=1, max_length=160)


class IDs(Input):
    photo_ids: list[int] = Field(min_length=1, max_length=500)


class AlbumSelection(IDs):
    name: str = Field(min_length=1, max_length=160)
    create_if_missing: bool = False


class Decision(IDs):
    decision: Literal["keep", "junk", "cleared"]


class AlbumMove(IDs):
    direction: Literal["earlier", "later"]


class GroupDecision(Input):
    action: Literal["keep_all", "junk_all", "keep_selected"]
    keep_ids: list[int] = Field(default_factory=list, max_length=500)


class DuplicateFeedback(Input):
    decision: Literal["false_positive", "correct"] | None = None
    label: Literal["exact_duplicate", "redundant_near_duplicate", "keep_both"] | None = None


class DuplicatePhotoDecision(Input):
    # prefer_candidate keeps B and junks keeper A in one explicit decision.
    decision: Literal["keep", "junk", "prefer_candidate"]
    resolve_conflict: bool = False


class Source(Input):
    drive_id: str = Field(min_length=1, max_length=512)
    folder_item_id: str = Field(min_length=1, max_length=512)
    path: str = Field(min_length=1, max_length=2048)


class SourceUpdate(Input):
    enabled: bool


class PersonUpdate(Input):
    name: str | None = Field(default=None, max_length=160)
    hidden: bool = False


PreviewId = Annotated[int, Field(gt=0, le=2**63 - 1)]


class GroupPreviews(Input):
    preview_faces: dict[PreviewId, PreviewId] = Field(default_factory=dict, max_length=100)


class ClusterName(GroupPreviews):
    name: str = Field(min_length=1, max_length=160)
    cluster_ids: list[int] = Field(default_factory=list, max_length=99)


class Merge(GroupPreviews):
    person_ids: list[int] = Field(default_factory=list, max_length=100)
    cluster_ids: list[int] = Field(default_factory=list, max_length=100)


class PhotoFaceEdit(Input):
    photo_face_token: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class Split(PhotoFaceEdit):
    face_ids: list[int] = Field(min_length=1, max_length=500)
    name: str | None = Field(default=None, max_length=160)


class SuggestionReview(Input):
    decision: Literal["yes", "no"]
    preview_face_id: PreviewId | None = None
    replay_token: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    replay_list: Literal["usual", "additional"] | None = None


class SuggestionUndo(Input):
    review_id: int = Field(gt=0)


class FaceLabel(PhotoFaceEdit):
    person_id: int | None
    picker_prior_person_id: int | None = None


class FaceCheckQueue(Input):
    limit: int = Field(10, ge=1, le=25)
    in_hand: list[PreviewId] = Field(default_factory=list, max_length=10)


class FaceCheckEvent(Input):
    event: Literal["exposed", "started", "dismissed", "skipped", "completed"]
    surface: Literal["banner", "page"]
    face_id: int | None = None


class FaceCheckAnswer(Input):
    response: Literal["yes", "no_other", "no_unknown", "unsure"]
    prior_person_id: int
    person_id: int | None = None


class ProposalKey(Input):
    proposal_key: str = Field(pattern=r"^[a-f0-9]{64}$")


class ProposalAnswer(ProposalKey):
    response: Literal["yes", "no_other", "not_this_person", "no_unknown", "unsure", "skipped"]
    person_id: int | None = None


class PhotoPerson(Input):
    person_id: int


class Settings(Input):
    values: dict[str, object]


Prompt = Annotated[str, Field(min_length=1, max_length=500)]


class LabelCreate(Input):
    name: str = Field(min_length=1, max_length=160)
    prompts: list[Prompt] = Field(min_length=1, max_length=50)
    enabled: bool = True
    junk_reason: str | None = Field(default=None, max_length=160)


class PhotoCategory(Input):
    name: str = Field(min_length=1, max_length=160)
    decision: Literal["added", "removed"]


class LabelUpdate(Input):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    prompts: list[Prompt] | None = Field(default=None, min_length=1, max_length=50)
    enabled: bool | None = None
    junk_reason: str | None = Field(default=None, max_length=160)


def rows(db, sql, args=()):
    return [dict(row) for row in db.execute(sql, args)]


VEC_KNN_MAX = 4096  # sqlite-vec's largest k
SORTED_TEXT_MATCHES = 300
CommonSort = Literal["date", "date_asc", "added", "added_asc", "updated", "recently_labeled"]
PhotoSort = Literal[CommonSort, "album", "relevance"]


def photo_order(sort, people):
    tie = "p.sort_at DESC,p.id DESC"
    if sort == "recently_labeled":
        scope = f" AND pe.id IN ({marks(people)})" if people else ""
        return f"""(SELECT max(stamp) FROM (
            SELECT fp.person_id,t.labeled_at AS stamp FROM v_face_person fp
            JOIN face_label_times t ON t.face_id=fp.face_id WHERE fp.photo_id=p.id
            UNION ALL
            SELECT person_id,strftime('%Y-%m-%dT%H:%M:%fZ',added_at)
            FROM photo_people WHERE photo_id=p.id
        ) labels JOIN people pe ON pe.id=labels.person_id
        WHERE pe.owner_id=p.owner_id AND pe.hidden=0{scope}) DESC,{tie}""", people
    return {
        "date": tie, "date_asc": "p.sort_at,p.id",
        "added": "p.ingested_at DESC,p.id DESC", "added_asc": "p.ingested_at,p.id",
        "updated": f"p.library_updated_at DESC,{tie}",
        "album": "ap.position,p.id",
    }[sort], []


def nearest_photos(db, vector, candidates, args, offset, limit):
    """Return the exact (photo_id, distance) page ordered by distance,photo_id using vec0 KNN.

    The candidate subquery filters inside the KNN, so other owners' or filtered-out vectors cannot
    starve the page. Returns None when the page cannot be proven exact within VEC_KNN_MAX (deep
    offsets, or a distance tie spanning the cutoff), and the caller uses a full scan instead.
    """
    end = offset + limit
    k = end + 1
    while k <= VEC_KNN_MAX:
        # MATERIALIZED keeps vec0 from seeing the outer ORDER BY, which it rejects.
        hits = db.execute("WITH knn AS MATERIALIZED (SELECT photo_id,distance FROM vec_photos "
                          f"WHERE embedding MATCH ? AND k=? AND photo_id IN ({candidates})) "
                          "SELECT photo_id,distance FROM knn ORDER BY distance,photo_id", [vector, k, *args]).fetchall()
        if len(hits) < k or hits[end - 1][1] != hits[-1][1]:
            return [(row[0], row[1]) for row in hits[offset:end]]
        if k == VEC_KNN_MAX:
            return None
        k = min(k * 2, VEC_KNN_MAX)
    return None


def owned(db, table, item_id, owner):
    # table is chosen only by service code, never by HTTP input.
    row = db.execute(f"SELECT * FROM {table} WHERE id=? AND owner_id=?", (item_id, owner)).fetchone()
    if row is None:
        raise HTTPException(404, "Not found")
    return dict(row)


def unique_ids(ids):
    return list(dict.fromkeys(ids))


def marks(ids):
    return ",".join("?" for _ in ids)


def unit_rows(blobs):
    matrix = np.stack([np.frombuffer(blob, dtype="<f4") for blob in blobs]).astype(np.float32)
    return matrix / np.maximum(np.linalg.norm(matrix, axis=1, keepdims=True), 1e-12)


def owned_photos(db, ids, owner):
    ids = unique_ids(ids)
    result = rows(db, f"SELECT * FROM photos WHERE owner_id=? AND id IN ({marks(ids)})", [owner, *ids])
    if len(result) != len(ids):
        raise HTTPException(404, "One or more photos were not found")
    return result


def photo_json(photo):
    photo = dict(photo)
    photo["thumbnail_url"] = f"{PREFIX}/media/thumb/{photo['sha256']}/256"
    photo["preview_url"] = f"{PREFIX}/media/thumb/{photo['sha256']}/1600"
    photo["original_url"] = f"{PREFIX}/media/original/{photo['sha256']}"
    return photo


def pending_preview():
    svg = '<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256"><rect width="256" height="256" fill="#e9e9e4"/><text x="128" y="130" text-anchor="middle" fill="#73776b" font-family="sans-serif" font-size="12">Preview processing</text></svg>'
    return Response(svg, media_type="image/svg+xml", headers=NO_CACHE)


def face_preview(path, box):
    from PIL import Image

    x, y, w, h = box
    if (not all(math.isfinite(value) for value in box) or x < 0 or y < 0 or w <= 0 or h <= 0
            or x + w > 1.000001 or y + h > 1.000001):
        raise ValueError("Invalid face coordinates")
    with Image.open(path) as image:
        width, height = image.size
        side = min(max(w * width, h * height) * 1.6, width, height)
        left = max(0, min((x + w / 2) * width - side / 2, width - side))
        top = max(0, min((y + h / 2) * height - side / 2, height - side))
        crop = image.crop((math.floor(left), math.floor(top), math.ceil(left + side), math.ceil(top + side)))
        crop.thumbnail((256, 256))
        result = io.BytesIO()
        crop.convert("RGB").save(result, format="WEBP", quality=85)
        return result.getvalue()


def decision_pairs(db, choices):
    # Freeze all keeper states before changing any photo in a bulk/group decision.
    pairs = {}
    for start in range(0, len(choices), 500):
        ids = [photo["id"] for photo, _ in choices[start:start + 500]]
        for candidate, keeper, inputs, visibility in db.execute(
                f"""SELECT pair.photo_id,pair.keeper_id,pair.inputs,k.visibility FROM v_duplicate_pairs pair
                    JOIN photos k ON k.id=pair.keeper_id WHERE pair.photo_id IN ({marks(ids)})""", ids):
            pairs[candidate] = (keeper, hashlib.sha256(inputs.encode()).hexdigest(), visibility)
    return pairs


def decisions(db, choices, duplicate_feedback_id=None):
    now = utcnow()
    pairs = decision_pairs(db, choices)
    for photo, decision in choices:
        # The worker writes the junk score and its classifier predictions in one transaction.
        scored_by = db.execute("SELECT model_version FROM photo_label_predictions WHERE photo_id=? "
                               "ORDER BY id DESC LIMIT 1", (photo["id"],)).fetchone()
        db.execute("UPDATE photos SET decision=?,decided_at=? WHERE id=?",
                   (None if decision == "cleared" else decision, None if decision == "cleared" else now, photo["id"]))
        db.execute("""INSERT INTO junk_decision_log
                      (photo_id,decision,score,reason,tier,decided_at,duplicate_feedback_id,
                      prior_decision,score_model_version,duplicate_keeper_id,duplicate_inputs_sha256,duplicate_keeper_visibility)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (photo["id"], decision, photo["junk_score"], photo["junk_reason"], photo["junk_tier"],
                    now, duplicate_feedback_id, photo["decision"] or "undecided",
                    scored_by[0] if scored_by else None, *pairs.get(photo["id"], (None, None, None))))


def tagged_people(db, photo_id, owner):
    # Keep manual tags visible in the API even when a face is also identified.
    return rows(db, """SELECT pe.id AS person_id,pe.name,pe.cover_face_id,pp.added_at FROM photo_people pp
        JOIN people pe ON pe.id=pp.person_id JOIN photos p ON p.id=pp.photo_id
        WHERE pp.photo_id=? AND p.owner_id=? AND pe.owner_id=p.owner_id AND pe.hidden=0
        ORDER BY pe.name COLLATE NOCASE,pe.id""", (photo_id, owner))


def cluster_owned(db, cluster_id, owner):
    exists = db.execute("SELECT 1 FROM faces f JOIN photos p ON p.id=f.photo_id WHERE f.cluster_id=? AND p.owner_id=?",
                        (cluster_id, owner)).fetchone()
    foreign = db.execute("SELECT 1 FROM faces f JOIN photos p ON p.id=f.photo_id WHERE f.cluster_id=? AND p.owner_id<>?",
                         (cluster_id, owner)).fetchone()
    if not exists or foreign:
        raise HTTPException(404, "Cluster not found")


def settings_values(db):
    return {r["key"]: json.loads(r["value"]) for r in db.execute("SELECT key,value FROM settings")}


async def sync_request(request, method, path, **kwargs):
    try:
        async with httpx.AsyncClient(
            base_url=request.app.state.sync_url, timeout=30,
            transport=request.app.state.sync_transport,
        ) as client:
            response = await client.request(method, path, **kwargs)
        if response.status_code >= 400:
            try:
                message = response.json().get("detail", response.text)
            except ValueError:
                message = response.text
            raise HTTPException(response.status_code if response.status_code < 500 else 502, str(message))
        return response.json()
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"Sync service unavailable: {exc}") from exc


def create_app(*, db_path=None, store_root=None, sync_transport=None, text_encoder=None, frontend=None,
               allowed_hosts=None, changelog=None):
    def beat():
        db = connect("api", db_path)
        try:
            with transaction(db):
                db.execute("INSERT INTO service_status(service,heartbeat_at,state,detail) VALUES ('api',?,'running','{}') "
                           "ON CONFLICT(service) DO UPDATE SET heartbeat_at=excluded.heartbeat_at,state=excluded.state,detail=excluded.detail", (utcnow(),))
        finally:
            db.close()

    async def pulse():
        while True:
            try:
                # Off the event loop: the write may wait up to the busy timeout for a lock.
                if owns_background_work():
                    await asyncio.to_thread(beat)
                app.state.heartbeat_error = None
            except (sqlite3.Error, RuntimeError) as exc:
                app.state.heartbeat_error = {"error": str(exc), "at": utcnow()}
                LOG.exception("API heartbeat failed")
            await asyncio.sleep(app.state.heartbeat_seconds)

    slot = os.environ.get("PHOTOHOST_SLOT")
    routing = Path("/run/photohost-routing")

    def owns_background_work():
        return not slot or (routing / "active").is_symlink() and (routing / "active").readlink() == Path(slot)

    def slot_backup():
        # A backup already in progress may cross the activation boundary.
        from fcntl import flock, LOCK_EX
        with (app.state.store_root or data_root()).joinpath("backups", ".nightly.lock").open("a") as lock:
            flock(lock, LOCK_EX)
            if owns_background_work():
                return nightly_backup(db_path, app.state.store_root)

    async def backups():
        while True:
            try:
                if owns_background_work():
                    result = await asyncio.to_thread(slot_backup) if slot else await asyncio.to_thread(
                        nightly_backup, db_path, app.state.store_root)
                    if result:
                        app.state.backup = result
            except Exception as exc:
                app.state.backup = {"state": "error", "error": str(exc), "checked_at": utcnow()}
                LOG.exception("Nightly database backup failed")
            await asyncio.sleep(60)

    def prewarm_text_encoder(encoder, delay):
        # Waits until the API is serving, so the load never lengthens a deploy's startup window.
        time.sleep(delay)
        # Lowers only this thread's CPU priority (Linux), so requests served during the load keep precedence.
        with contextlib.suppress(AttributeError, OSError):
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
        started = time.monotonic()
        try:
            encoder.warm()
        except ModelUnavailable as exc:
            LOG.warning("Text search model not prewarmed: %s", exc)
        except Exception:
            LOG.exception("Text search model prewarm failed")
        else:
            LOG.info("Text search model prewarmed in %.1f s", time.monotonic() - started)

    @asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(pulse())
        backup_task = asyncio.create_task(backups())
        # Load the model before the first free-text search needs it.
        encoder = app.state.text_encoder
        if hasattr(encoder, "warm") and os.environ.get("PHOTOHOST_TEXT_PREWARM", "1") != "0":
            if slot:
                # The old slot is serving; do not move first-search latency into the handover.
                try:
                    await asyncio.to_thread(encoder.warm)
                except ModelUnavailable as exc:
                    from contracts.constants import IMAGE_CHECKPOINT_FILENAME
                    if Path(os.environ.get("PHOTOHOST_SIGLIP_CHECKPOINT",
                                           data_root() / "models" / IMAGE_CHECKPOINT_FILENAME)).exists():
                        raise
                    LOG.warning("Text search model not prewarmed: %s", exc)
            else:
                threading.Thread(target=prewarm_text_encoder, args=(encoder, app.state.text_prewarm_delay),
                                 name="text-prewarm", daemon=True).start()
        # The first face-check batch in a new process otherwise rescores the whole review pool.
        if os.environ.get("PHOTOHOST_FACE_CHECK_PREWARM", "1") != "0":
            if slot:
                await asyncio.to_thread(prewarm_face_check, False)
            else:
                # Held before serving starts, so an early queue request waits for the load instead of racing it.
                margin_lock.acquire()
                threading.Thread(target=prewarm_face_check, args=(True,), kwargs={"held": True},
                                 name="face-check-prewarm", daemon=True).start()
        yield
        task.cancel()
        backup_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        with contextlib.suppress(asyncio.CancelledError):
            await backup_task

    # No served docs: Swagger UI loads third-party CDN assets. The schema is still
    # available offline via app.openapi() (snapshot in api/openapi.json).
    app = FastAPI(title="PhotoHost API", version="1.0.0", openapi_url=None,
                  docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.db_path = db_path
    app.state.store_root = Path(store_root) if store_root else None
    app.state.sync_url = os.environ.get("PHOTOHOST_SYNC_URL", "http://sync:8001")
    app.state.sync_transport = sync_transport
    app.state.text_encoder = text_encoder or TextEncoder()
    app.state.text_prewarm_delay = 5
    app.state.query_budget = QUERY_BUDGET_SECONDS
    app.state.db_slots = RequestSlots(DB_REQUEST_SLOTS, DB_ADMISSION_WAIT_SECONDS)
    app.state.backup = {"state": "pending"}
    app.state.heartbeat_error = None
    app.state.heartbeat_seconds = 30
    app.state.allowed_hosts = frozenset(allowed_hosts) if allowed_hosts is not None else allowed_hosts_from_env()
    app.state.changelog = changelog or CHANGELOG_PATH
    register_suggestions(app, database, current_user)
    register_memories(app, database, current_user, photo_json)

    @app.middleware("http")
    async def cache_policy(request, call_next):
        response = await call_next(request)
        if response.status_code >= 400 or request.url.path.startswith(API):
            response.headers["Cache-Control"] = "no-store"
        if request.url.path.startswith(API) and (build := frontend_build()):
            # Lets long-open tabs notice a deploy instead of running stale review code.
            response.headers["X-PhotoHost-Build"] = build
        return response

    @app.middleware("http")
    async def origin_guard(request, call_next):
        # CSRF: browsers always label cross-site requests; non-browser clients send neither header.
        if request.method not in SAFE_METHODS and not same_origin(request.headers):
            return Response("Cross-origin request refused", 403, media_type="text/plain", headers=NO_CACHE)
        return await call_next(request)

    @app.middleware("http")
    async def host_guard(request, call_next):
        # Rejects DNS-rebinding requests: a hostile page re-pointed at this server
        # still sends its own hostname in Host.
        if host_name(request.headers.get("host", "")) not in app.state.allowed_hosts:
            return Response("Unrecognized host", 421, media_type="text/plain", headers=NO_CACHE)
        return await call_next(request)

    @app.exception_handler(sqlite3.IntegrityError)
    async def conflict(request, exc):
        return Response(json.dumps({"detail": "This operation conflicts with an existing item."}), 409, media_type="application/json", headers=NO_CACHE)

    @app.exception_handler(sqlite3.OperationalError)
    async def read_budget_exceeded(request, exc):
        message = str(exc)
        client_gone = getattr(request.state, "client_gone", False)
        budget = getattr(request.state, "read_budget", None)
        cancelled = client_gone or (budget is not None and budget.interrupted)
        # vec0 replaces SQLITE_INTERRUPT from its chunk reads with these SQLITE_ERROR wrappers.
        masked_interrupt = (getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_ERROR
                            and cancelled
                            and (message == "chunks iter error"
                                 or (message.startswith("could not open vectors blob for chunk ")
                                     and message.removeprefix("could not open vectors blob for chunk ").isdigit())))
        if message != "interrupted" and not masked_interrupt:
            raise exc
        if masked_interrupt:
            LOG.info("SQLite vector read stopped after cancellation: %s", message)
        if client_gone:
            route = request.scope.get("route")
            LOG.info("Stopped %s %s after the client disconnected", request.method,
                     getattr(route, "path", "/{other}"))
            return Response(status_code=499, headers=NO_CACHE)
        seconds = app.state.query_budget
        LOG.warning("Stopped %s %s after the %s s read budget", request.method, request.url.path, seconds)
        return Response(json.dumps({"detail": f"Stopped after {seconds:g} s. Narrow the filters and retry."}), 503,
                        media_type="application/json", headers=NO_CACHE)

    @app.exception_handler(ServerBusy)
    async def server_busy(request, exc):
        slots = app.state.db_slots
        LOG.warning("Refused %s %s: all %s database slots stayed busy for %s s", request.method,
                    request.url.path, slots.slots, slots.wait_seconds)
        return Response(json.dumps({"detail": "The server is busy with other requests. Retry shortly."}), 503,
                        media_type="application/json", headers={**NO_CACHE, "Retry-After": "2"})

    @app.get(API + "/health")
    def health(db: HealthDB):
        db.execute("SELECT 1")
        return {"status": "ok"}

    @app.get(API + "/changelog")
    def get_changelog():
        try:
            return {"entries": load_changelog(app.state.changelog)}
        except (OSError, ValueError) as exc:
            LOG.error("Changelog unavailable: %s", exc)
            raise HTTPException(503, "The changelog is unavailable.") from exc

    @app.get(API + "/ready")
    def ready(response: Response, db: DB):
        db.execute("SELECT id FROM photos LIMIT 1").fetchone()
        if release := os.environ.get("PHOTOHOST_RELEASE"):
            response.headers["X-PhotoHost-Release"] = release
        return {"status": "ok"}

    @app.get(API + "/timeline")
    def timeline(db: DB, owner: Owner):
        return {"months": rows(db, "SELECT substr(sort_at,1,7) AS month,count(*) AS count FROM photos "
                               "WHERE owner_id=? AND visibility='active' AND thumbs_ready_at IS NOT NULL GROUP BY month ORDER BY month DESC", (owner,))}

    def photo_filters(
        db: DB, owner: Owner,
        month: str | None = Query(None, pattern=r"^\d{4}-\d{2}$"),
        start_date: str | None = Query(None, pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$", description="Earliest timeline date (inclusive)."),
        end_date: str | None = Query(None, pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$", description="Latest timeline date (inclusive)."),
        person_id: int | None = None, cluster_id: int | None = None,
        person_ids: list[int] = Query(default=[], max_length=100, description="Repeat to match every selected person's tags (AND)."),
        country: str | None = None, region: str | None = None, city: str | None = None,
        exact_place: bool = Query(False, description="Match all place components; omitted or empty components match missing values."),
        exact_region: bool = Query(False, description="Match a Places state group, including missing country or region, without requiring a city."),
        label_id: int | None = None, album_id: int | None = None,
        visibility: Literal["active", "junk", "all"] = "active",
        original_state: Literal["present", "purged", "unrecoverable"] | None = None,
        sort: PhotoSort | None = Query(None, description="Defaults to relevance for text, album position within an album, otherwise newest date taken. Non-relevance text sorts order the 300 closest matches. Recently labeled uses current visible people, limited to selected people when specified."),
    ):
        # Returns a builder so /search can add its @mentions as ordinary person filters:
        # every person-scoped view then shares one filter, ordering and sort-choice path.
        return lambda mentioned=(), text="": build_photo_filters(
            db, owner, month, start_date, end_date, [*person_ids, *([person_id] if person_id is not None else []), *mentioned],
            cluster_id, country, region, city, exact_place, exact_region, label_id, album_id, visibility, original_state, sort, text)

    def build_photo_filters(db, owner, month, start_date, end_date, person_ids, cluster_id, country, region, city,
                            exact_place, exact_region, label_id, album_id, visibility, original_state, sort, text):
        where, args = ["p.owner_id=?", "p.thumbs_ready_at IS NOT NULL"], [owner]
        if visibility != "all":
            where.append("p.visibility='active'" if visibility == "active" else "p.visibility<>'active'")
        for column, value in (("country", country), ("region", region), ("city", city)):
            if not value and (exact_place or (exact_region and column != "city")):
                where.append(f"COALESCE(p.{column}, '')=''")
            elif value is not None:
                where.append(f"p.{column}=?")
                args.append(value)
        if exact_region and not exact_place and not country and not region:
            # The unknown state/country group in Places contains city-only photos, not unlocated photos.
            where.append("NULLIF(p.city,'') IS NOT NULL")
        if original_state is not None:
            where.append("p.original_state=?")
            args.append(original_state)
        if month:
            where.append("substr(p.sort_at,1,7)=?")
            args.append(month)
        try:
            start = date.fromisoformat(start_date) if start_date is not None else None
            end = date.fromisoformat(end_date) if end_date is not None else None
        except ValueError as exc:
            raise HTTPException(422, "Enter valid calendar dates.") from exc
        if start is not None and end is not None and start > end:
            raise HTTPException(422, "End date must be on or after start date.")
        if start is not None:
            where.append("p.sort_at>=?")
            args.append(start.isoformat())
        if end is not None and end < date.max:
            where.append("p.sort_at<?")
            args.append(date.fromordinal(end.toordinal() + 1).isoformat())
        people = unique_ids(person_ids)
        for selected_person in people:
            owned(db, "people", selected_person, owner)
            # View filters stay uncorrelated IN subqueries. As correlated EXISTS, two
            # of them together made SQLite rescan both UNION views per photo (hours).
            where.append("p.id IN (SELECT pp.photo_id FROM v_photo_person pp JOIN people pe ON pe.id=pp.person_id "
                         "WHERE pp.person_id=? AND pe.owner_id=? AND pe.hidden=0)")
            args.extend((selected_person, owner))
        if cluster_id is not None:
            cluster_owned(db, cluster_id, owner)
            where.append("p.id IN (SELECT photo_id FROM v_face_person WHERE unnamed_cluster_id=?)")
            args.append(cluster_id)
        if label_id is not None:
            where.append("p.id IN (SELECT photo_id FROM v_photo_labels WHERE label_id=? AND included=1)")
            args.append(label_id)
        join = ""
        sorts = list(get_args(CommonSort))
        if album_id is not None:
            owned(db, "albums", album_id, owner)
            join = " JOIN album_photos ap ON ap.photo_id=p.id AND ap.album_id=?"
            args.insert(0, album_id)
            sorts.insert(0, "album")
        if text:
            sorts.insert(0, "relevance")
        applied = sort or sorts[0]
        if applied not in sorts:
            raise HTTPException(422, "Relevance requires search words." if applied == "relevance" else "Album order requires an album.")
        return f"FROM photos p{join} WHERE {' AND '.join(where)}", args, {"sort": applied, "sorts": sorts}, people

    def browse_page(db, source, args, ordering, people, limit, offset):
        order, order_args = photo_order(ordering["sort"], people)
        total = db.execute(f"SELECT count(*) {source}", args).fetchone()[0]
        items = rows(db, f"SELECT p.* {source} ORDER BY {order} LIMIT ? OFFSET ?", [*args, *order_args, limit, offset])
        return {"items": [photo_json(p) for p in items], "total": total, **ordering}

    @app.get(API + "/photos")
    def photos(
        db: DB, filters: Annotated[Callable, Depends(photo_filters)],
        offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500),
    ):
        return {**browse_page(db, *filters(), limit, offset), "offset": offset, "limit": limit}

    def photo_faces(db, owner, photo_id):
        return rows(db, """SELECT f.*,fp.person_id,fp.unnamed_cluster_id,pe.name,
            (o.face_id IS NULL AND coalesce(l.verified,0)=0 AND (fp.person_id IS NULL OR pe.name<>'')
             AND NOT EXISTS (SELECT 1 FROM face_label_rejections n WHERE n.face_id=f.id)) AS confirmable
            FROM faces f JOIN photos p ON p.id=f.photo_id JOIN v_face_person fp ON fp.face_id=f.id
            LEFT JOIN people pe ON pe.id=fp.person_id AND pe.owner_id=p.owner_id
            LEFT JOIN face_overrides o ON o.face_id=f.id LEFT JOIN face_labels l ON l.face_id=f.id
            WHERE f.photo_id=? AND p.owner_id=? AND (fp.person_id IS NULL OR pe.hidden=0)
            ORDER BY f.id""", (photo_id, owner))

    def photo_face_token(owner, photo_id, faces):
        if len(faces) > 1 and any(f["confirmable"] for f in faces):
            return hashlib.sha256(json.dumps([owner, photo_id, faces], sort_keys=True,
                                             separators=(",", ":")).encode()).hexdigest()
        return None

    @app.get(API + "/photos/{photo_id}")
    def photo_detail(photo_id: int, db: DB, owner: Owner):
        photo = photo_json(owned(db, "photos", photo_id, owner))
        photo["labels"] = rows(db, "SELECT l.id,l.name,pl.score,pl.decision,pl.reviewed_at,pl.included "
                              "FROM v_photo_labels pl JOIN labels l ON l.id=pl.label_id "
                              "JOIN photos p ON p.id=pl.photo_id WHERE pl.photo_id=? AND p.owner_id=? "
                              "ORDER BY pl.included DESC,l.name", (photo_id, owner))
        photo["faces"] = photo_faces(db, owner, photo_id)
        if face_feedback_enabled(db) and (token := photo_face_token(owner, photo_id, photo["faces"])):
            photo["photo_face_token"] = token
        for face in photo["faces"]:
            del face["confirmable"]
        photo["people"] = tagged_people(db, photo_id, owner)
        photo["source_items"] = rows(db, "SELECT si.path,si.name,s.path AS source_path,si.remote_deleted FROM source_items si "
                                    "JOIN sources s ON s.id=si.source_id JOIN photos p ON p.id=si.photo_id "
                                    "WHERE si.photo_id=? AND s.owner_id=? AND p.owner_id=?", (photo_id, owner, owner))
        photo["albums"] = rows(db, "SELECT a.id,a.name FROM albums a JOIN album_photos ap ON ap.album_id=a.id "
                              "WHERE ap.photo_id=? AND a.owner_id=?", (photo_id, owner))
        return photo

    @app.post(API + "/photos/{photo_id}/categories")
    def review_photo_category(photo_id: int, body: PhotoCategory, db: DB, owner: Owner):
        with transaction(db):
            owned(db, "photos", photo_id, owner)
            label = db.execute("SELECT * FROM labels WHERE name=? COLLATE NOCASE ORDER BY id LIMIT 1",
                               (body.name,)).fetchone()
            if label is None:
                if body.decision == "removed":
                    raise HTTPException(404, "Category not found")
                label_id = db.execute(
                    "INSERT INTO labels(name,prompts) VALUES (?,?)",
                    (body.name, json.dumps([f"a photo of {body.name}"]))).lastrowid
                label = db.execute("SELECT * FROM labels WHERE id=?", (label_id,)).fetchone()
            elif body.decision == "added" and not label["enabled"]:
                db.execute("UPDATE labels SET enabled=1 WHERE id=?", (label["id"],))
            prediction = db.execute(
                "SELECT id FROM photo_label_predictions WHERE photo_id=? AND label_id=? ORDER BY id DESC LIMIT 1",
                (photo_id, label["id"])).fetchone()
            score = db.execute("SELECT score FROM photo_labels WHERE photo_id=? AND label_id=?",
                               (photo_id, label["id"])).fetchone()
            db.execute(
                "INSERT INTO photo_label_reviews"
                "(photo_id,label_id,owner_id,decision,reviewed_at,label_name,prompts,prediction_id,observed_score) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (photo_id, label["id"], owner, body.decision, utcnow(), label["name"], label["prompts"],
                 prediction["id"] if prediction else None, score["score"] if score else None))
        return {"id": label["id"], "decision": body.decision}

    @app.post(API + "/decisions")
    def decide(body: Decision, db: DB, owner: Owner):
        with transaction(db):
            items = owned_photos(db, body.photo_ids, owner)
            decisions(db, [(photo, body.decision) for photo in items])
        return {"updated": len(items)}

    @app.post(API + "/photos/{photo_id}/restore")
    def restore(photo_id: int, db: DB, owner: Owner):
        with transaction(db):
            photo = owned(db, "photos", photo_id, owner)
            if photo["original_state"] == "unrecoverable":
                raise HTTPException(409, "The original can no longer be recovered from OneDrive.")
            decisions(db, [(photo, "keep")])
        return {"status": "restore_pending" if photo["original_state"] == "purged" else "kept"}

    @app.get(API + "/duplicate-preview")
    def duplicate_preview(db: DB, owner: Owner, after: int = Query(0, ge=0),
                                limit: int = Query(12, ge=1, le=24),
                                view: Literal["ready", "unreviewed", "reviewed", "conflicts", "all"] = "unreviewed",
                                include_summary: bool = True):
        # Latest "Keep both" review of a pair whose candidate is still the user's junk decision.
        conflict = DUPLICATE_CONFLICT
        candidates = rows(db,
            f"""SELECT pair.*,e.id AS evaluation_id,e.outcome,e.evidence,e.evaluated_at,e.version,
                ({conflict}) AS keep_both_conflict
               FROM v_duplicate_pairs pair LEFT JOIN duplicate_evaluations e
               ON e.photo_id=pair.photo_id AND e.keeper_id=pair.keeper_id
               AND e.version=? AND e.inputs=pair.inputs
               WHERE pair.owner_id=? AND pair.photo_id>? AND {PAIR_READY}
               AND (?='all' OR (?='conflicts' AND {conflict}) OR (?='reviewed' AND EXISTS (
                 SELECT 1 FROM duplicate_feedback f JOIN duplicate_evaluations old
                   ON old.id=f.evaluation_id
                 WHERE old.photo_id=pair.photo_id AND old.keeper_id=pair.keeper_id
                   AND f.owner_id=pair.owner_id))
                 OR (? IN ('unreviewed','ready') AND (?<>'ready' OR e.outcome IN ('propose','abstain')) AND NOT EXISTS (
                 SELECT 1 FROM duplicate_feedback f JOIN duplicate_evaluations old
                   ON old.id=f.evaluation_id
                 WHERE old.photo_id=pair.photo_id AND old.keeper_id=pair.keeper_id
                   AND f.owner_id=pair.owner_id)))
               ORDER BY pair.photo_id LIMIT ?""",
            (DUPLICATE_SHADOW_VERSION, owner, after, view, view, view, view, view, limit + 1))
        items = []
        for pair in candidates[:limit]:
            candidate = photo_json(owned(db, "photos", pair["photo_id"], owner))
            keeper = photo_json(owned(db, "photos", pair["keeper_id"], owner))
            feedback = db.execute(
                """SELECT id,decision,label,reviewed_at FROM duplicate_feedback WHERE evaluation_id=? AND owner_id=?
                   ORDER BY id DESC LIMIT 1""", (pair["evaluation_id"], owner)).fetchone()
            pair_feedback = db.execute(
                """SELECT f.id,f.decision,f.label,f.reviewed_at FROM duplicate_feedback f
                   JOIN duplicate_evaluations e ON e.id=f.evaluation_id
                   WHERE e.photo_id=? AND e.keeper_id=? AND f.owner_id=? ORDER BY f.id DESC LIMIT 1""",
                (pair["photo_id"], pair["keeper_id"], owner)).fetchone()
            rejected = pair_feedback is not None and pair_feedback["decision"] == "false_positive"
            pair.update(candidate=candidate, keeper=keeper,
                        evidence=json.loads(pair["evidence"]) if pair["evidence"] else None,
                        feedback=dict(feedback) if feedback else None,
                        pair_feedback=dict(pair_feedback) if pair_feedback else None,
                        proposal=(pair["outcome"] == "propose" and candidate["decision"] is None
                                  and candidate["visibility"] == "active"
                                  and keeper["visibility"] == "active" and not rejected),
                        protected_keep=candidate["decision"] == "keep",
                        rejected=bool(rejected),
                        keep_both_conflict=bool(pair["keep_both_conflict"]))
            items.append(pair)
        summary = rows(db,
            f"""SELECT coalesce(json_extract(e.evidence,'$.match_class'),'uncertain') AS match_class,
                 count(*) AS pairs,sum(e.outcome='propose') AS proposed,
                 sum(e.outcome='abstain') AS abstained,sum(e.outcome='error') AS errors,
                 sum(e.id IS NULL) AS pending,
                 sum(e.outcome='propose' AND f.decision='correct') AS correct,
                 sum(e.outcome='propose' AND f.decision='false_positive') AS false_positive,
                 sum(e.outcome='propose' AND f.label='exact_duplicate') AS exact_duplicate,
                 sum(e.outcome='propose' AND f.label='redundant_near_duplicate') AS redundant_near_duplicate,
                 sum(e.outcome='propose' AND f.label='keep_both') AS keep_both
               FROM v_duplicate_pairs pair LEFT JOIN duplicate_evaluations e
                 ON e.photo_id=pair.photo_id AND e.keeper_id=pair.keeper_id
                 AND e.version=? AND e.inputs=pair.inputs
               LEFT JOIN duplicate_feedback f ON f.evaluation_id=e.id
                 AND f.id=(SELECT max(f2.id) FROM duplicate_feedback f2 WHERE f2.evaluation_id=e.id)
               WHERE pair.owner_id=? AND {PAIR_READY} GROUP BY match_class""", (DUPLICATE_SHADOW_VERSION, owner)) if include_summary else []
        for group in summary:
            for key in ("proposed", "abstained", "errors", "correct", "false_positive",
                        "exact_duplicate", "redundant_near_duplicate", "keep_both"):
                group[key] = group[key] or 0
            reviewed = group["correct"] + group["false_positive"]
            group["reviewed_precision"] = group["correct"] / reviewed if reviewed else None
        conflicts = db.execute(f"SELECT count(*) FROM v_duplicate_pairs pair WHERE pair.owner_id=? AND {conflict} AND {PAIR_READY}",
                               (owner,)).fetchone()[0]
        return {"items": items, "next_cursor": items[-1]["photo_id"] if len(candidates) > limit else None,
                "mode": "shadow", "view": view, "version": DUPLICATE_SHADOW_VERSION, "summary": summary,
                "keep_both_junk": conflicts}

    @app.post(API + "/duplicate-preview/{evaluation_id}/feedback")
    def duplicate_feedback(evaluation_id: int, body: DuplicateFeedback, db: DB, owner: Owner):
        if (body.decision is None) == (body.label is None):
            raise HTTPException(422, "Provide exactly one duplicate decision or label")
        evaluation = db.execute("SELECT * FROM duplicate_evaluations WHERE id=?", (evaluation_id,)).fetchone()
        if evaluation is None:
            raise HTTPException(404, "Evaluation not found")
        owned_photos(db, [evaluation["photo_id"], evaluation["keeper_id"]], owner)
        with transaction(db):
            if body.decision == "false_positive" or body.label == "keep_both":
                unresolved = db.execute(
                    f"""SELECT 1 FROM v_duplicate_pairs pair WHERE pair.owner_id=?
                        AND pair.photo_id=? AND pair.keeper_id=? AND {DUPLICATE_CONFLICT}""",
                    (owner, evaluation["photo_id"], evaluation["keeper_id"])).fetchone()
                if unresolved:
                    raise HTTPException(409, "This pair is already marked Keep both. Reload the page and use "
                                        "Keep B or Leave B as junk in the conflict review to resolve its junk decision.")
            state = {r[0]: r[1] or "undecided" for r in db.execute(
                "SELECT id,decision FROM photos WHERE id IN (?,?)", (evaluation["photo_id"], evaluation["keeper_id"]))}
            result = db.execute(
                """INSERT INTO duplicate_feedback(evaluation_id,owner_id,decision,reviewed_at,
                     candidate_decision,keeper_decision,label) VALUES (?,?,?,?,?,?,?)""",
                (evaluation_id, owner,
                 body.decision or ("false_positive" if body.label == "keep_both" else "correct"),
                 utcnow(), state[evaluation["photo_id"]], state[evaluation["keeper_id"]], body.label))
        return {"id": result.lastrowid,
                "decision": body.decision or ("false_positive" if body.label == "keep_both" else "correct"),
                "label": body.label, "mode": "shadow"}

    @app.post(API + "/duplicate-preview/feedback/{feedback_id}/decision")
    def duplicate_photo_decision(feedback_id: int, body: DuplicatePhotoDecision,
                                       db: DB, owner: Owner):
        feedback = db.execute(
            """SELECT f.id,e.photo_id,e.keeper_id FROM duplicate_feedback f
               JOIN duplicate_evaluations e ON e.id=f.evaluation_id
               WHERE f.id=? AND f.owner_id=?""", (feedback_id, owner)).fetchone()
        if feedback is None:
            raise HTTPException(404, "Duplicate feedback not found")
        with transaction(db):
            pair = owned_photos(db, [feedback["photo_id"], feedback["keeper_id"]], owner)
            photo = next(item for item in pair if item["id"] == feedback["photo_id"])
            keeper = next(item for item in pair if item["id"] == feedback["keeper_id"])
            if body.resolve_conflict:
                conflict = db.execute(
                    f"""SELECT 1 FROM v_duplicate_pairs pair WHERE pair.owner_id=?
                        AND pair.photo_id=? AND pair.keeper_id=? AND {DUPLICATE_CONFLICT}
                        AND ?=(SELECT f.id FROM duplicate_feedback f JOIN duplicate_evaluations e
                            ON e.id=f.evaluation_id WHERE e.photo_id=pair.photo_id
                            AND e.keeper_id=pair.keeper_id AND f.owner_id=pair.owner_id
                            ORDER BY f.id DESC LIMIT 1)""",
                    (owner, feedback["photo_id"], feedback["keeper_id"], feedback_id)).fetchone()
                if conflict is None:
                    raise HTTPException(409, "This conflict has changed or was already resolved. Refresh before deciding.")
            if body.decision != "junk" and photo["original_state"] == "unrecoverable":
                raise HTTPException(409, "The original can no longer be recovered from OneDrive.")
            if body.decision == "prefer_candidate":
                decisions(db, [(photo, "keep"), (keeper, "junk")], duplicate_feedback_id=feedback_id)
                return {"status": "preferred", "kept": photo["id"], "junk": keeper["id"]}
            decisions(db, [(photo, body.decision)], duplicate_feedback_id=feedback_id)
        return {"status": "kept" if body.decision == "keep" else "junk"}

    @app.post(API + "/duplicate-preview/{evaluation_id}/retry")
    def retry_duplicate(evaluation_id: int, db: DB, owner: Owner):
        evaluation = db.execute("SELECT * FROM duplicate_evaluations WHERE id=?", (evaluation_id,)).fetchone()
        if evaluation is None:
            raise HTTPException(404, "Evaluation not found")
        owned_photos(db, [evaluation["photo_id"], evaluation["keeper_id"]], owner)
        with transaction(db):
            db.execute("INSERT INTO duplicate_retries(photo_id,keeper_id,requested_at) VALUES (?,?,?)",
                       (evaluation["photo_id"], evaluation["keeper_id"], utcnow()))
        return {"mode": "shadow", "status": "queued"}

    @app.get(API + "/triage")
    def triage(db: DB, owner: Owner, limit: int = Query(200, ge=1, le=500), offset: int = Query(0, ge=0)):
        items = rows(db, "SELECT p.*,d.group_id,d.suggested_keeper FROM photos p LEFT JOIN dup_group_members d ON d.photo_id=p.id "
                     "WHERE p.owner_id=? AND p.junk_tier='triage' AND p.decision IS NULL AND p.thumbs_ready_at IS NOT NULL "
                     "ORDER BY (d.group_id IS NULL),"
                     "EXISTS(SELECT 1 FROM dup_group_members g JOIN faces f ON f.photo_id=g.photo_id WHERE g.group_id=d.group_id),"
                     "d.group_id,p.junk_reason,p.sharpness DESC,(p.width*p.height) DESC,p.sort_at,p.id LIMIT ? OFFSET ?", (owner, limit, offset))
        total = db.execute("SELECT count(*) FROM photos WHERE owner_id=? AND junk_tier='triage' AND decision IS NULL AND thumbs_ready_at IS NOT NULL", (owner,)).fetchone()[0]
        # Include every owner-visible member of displayed duplicate groups, even if it is not itself flagged.
        groups = {}
        for item in items:
            if item["group_id"] is not None and item["group_id"] not in groups:
                groups[item["group_id"]] = [photo_json(p) for p in rows(db, TRIAGE_GROUP_MEMBERS, (item["group_id"], owner))]
        return {"items": [photo_json(p) for p in items], "groups": groups, "total": total}

    @app.post(API + "/triage/groups/{group_id}")
    def decide_group(group_id: int, body: GroupDecision, db: DB, owner: Owner):
        with transaction(db):
            items = rows(db, TRIAGE_GROUP_MEMBERS, (group_id, owner))
            if not items:
                raise HTTPException(404, "Group not found")
            keep = set(body.keep_ids)
            if not keep.issubset({p["id"] for p in items}):
                raise HTTPException(422, "Selected keeper is not in this group")
            items = [p for p in items if p["decision"] is None]
            if not any(p["junk_tier"] == "triage" for p in items):
                raise HTTPException(409, "This group has no photos left to review. Refresh Triage.")
            if body.action == "keep_selected" and not keep:
                raise HTTPException(422, "Select a photo to keep or choose Junk all.")
            if not keep.issubset({p["id"] for p in items}):
                raise HTTPException(409, "A selected photo already has a decision. Refresh Triage before continuing.")
            decisions(db, [(item, "keep" if body.action == "keep_all" or
                            (body.action == "keep_selected" and item["id"] in keep) else "junk") for item in items])
        return {"updated": len(items)}

    @app.get(API + "/places")
    def places(db: DB, owner: Owner, include_junk: bool = False):
        visibility = "" if include_junk else "AND visibility='active'"
        return {"items": rows(db, "SELECT country,region,city,count(*) AS photo_count,min(id) AS cover_photo_id FROM photos "
                             f"WHERE owner_id=? {visibility} AND thumbs_ready_at IS NOT NULL AND (NULLIF(country,'') IS NOT NULL OR "
                             "NULLIF(region,'') IS NOT NULL OR NULLIF(city,'') IS NOT NULL) "
                             "GROUP BY country,region,city ORDER BY country,region,city", (owner,))}

    @app.get(API + "/categories")
    def categories(db: DB, owner: Owner):
        return {"items": rows(db, "SELECT l.id,l.name,count(p.id) AS photo_count,min(p.id) AS cover_photo_id FROM labels l "
                             "LEFT JOIN v_photo_labels pl ON pl.label_id=l.id AND pl.included=1 "
                             "LEFT JOIN photos p ON p.id=pl.photo_id AND p.owner_id=? AND p.visibility='active' AND p.thumbs_ready_at IS NOT NULL "
                             "WHERE l.enabled=1 GROUP BY l.id ORDER BY l.name", (owner,))}

    @app.get(API + "/labels")
    def labels(db: DB, owner: Owner):
        items = rows(db, "SELECT * FROM labels ORDER BY name,id")
        for item in items:
            item["prompts"] = json.loads(item["prompts"])
            item["enabled"] = bool(item["enabled"])
        return {"items": items}

    @app.post(API + "/labels", status_code=201)
    def create_label(body: LabelCreate, db: DB, owner: Owner):
        with transaction(db):
            item_id = db.execute("INSERT INTO labels(name,prompts,junk_reason,enabled) VALUES (?,?,?,?)",
                                 (body.name, json.dumps(body.prompts), body.junk_reason or None, int(body.enabled))).lastrowid
        return {"id": item_id}

    @app.patch(API + "/labels/{label_id}")
    @app.put(API + "/labels/{label_id}")
    def update_label(label_id: int, body: LabelUpdate, db: DB, owner: Owner):
        fields = body.model_dump(exclude_unset=True)
        if not fields or any(fields.get(key) is None for key in ("name", "prompts", "enabled") if key in fields):
            raise HTTPException(422, "Supply at least one label field; name, prompts, and enabled cannot be null")
        with transaction(db):
            if not db.execute("SELECT id FROM labels WHERE id=?", (label_id,)).fetchone():
                raise HTTPException(404, "Label not found")
            for key, value in fields.items():
                stored = json.dumps(value) if key == "prompts" else int(value) if key == "enabled" else value
                db.execute(f"UPDATE labels SET {key}=? WHERE id=?", (stored, label_id))
        return {"id": label_id}

    @app.get(API + "/search")
    def search(request: Request, db: DB, owner: Owner, filters: Annotated[Callable, Depends(photo_filters)],
               q: str = Query("", description="Search words and @person mentions. May be empty when person_id or person_ids selects a person, "
                                               "which is how a person sharing a name with another person is searched."),
               limit: int = Query(100, ge=1, le=300), offset: int = Query(0, ge=0)):
        query = q.strip()
        if len(query) > 500:
            raise HTTPException(422, "Search must contain between 1 and 500 characters")
        visible = rows(db, "SELECT id,name FROM people WHERE owner_id=? AND hidden=0 AND name IS NOT NULL AND trim(name)<>''", (owner,))
        try:
            text, mentioned = parse_people_query(query, visible)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        source, args, ordering, person_ids = filters(mentioned, text)
        if not query and not person_ids:
            raise HTTPException(422, "Search must contain between 1 and 500 characters")
        names = {person["id"]: person["name"] for person in visible}
        meta = {"query": query, "text": text, "people": [{"id": i, "name": names[i]} for i in person_ids if i in names]}
        if not text:
            return {**browse_page(db, source, args, ordering, person_ids, limit, offset), **meta}
        try:
            embedding = app.state.text_encoder(text)
        except ModelUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc
        # A cold model load can take seconds; only database work counts against the budget.
        request.state.read_budget.restart()
        if len(embedding) != 768 or not all(math.isfinite(x) for x in embedding):
            raise HTTPException(503, "Text encoder returned an invalid embedding")
        vector = struct.pack("<768f", *embedding)
        # Filter within the KNN candidate relation, before LIMIT, so another owner's
        # nearest vectors cannot starve this owner's results.
        # Counting via the vec0 primary key avoids reading embeddings (a vec0 scan costs ~6 s at 23k).
        total = db.execute(f"SELECT count(*) {source} "
                           "AND p.id IN (SELECT photo_id FROM vec_photos)", args).fetchone()[0]
        # A word search scores every embedded photo. Reordering the entire library would
        # erase the words' effect; reorder a stable set of best matches, never just one page.
        relevance = ordering["sort"] == "relevance"
        start, size = (offset, limit) if relevance else (0, SORTED_TEXT_MATCHES)
        ranked = nearest_photos(db, vector, f"SELECT p.id {source}", args, start, size)
        if ranked is None:
            hits = rows(db, "SELECT v.photo_id,vec_distance_cosine(v.embedding,?) AS distance FROM vec_photos v "
                        f"WHERE v.photo_id IN (SELECT p.id {source}) ORDER BY distance,v.photo_id LIMIT ? OFFSET ?",
                        [vector, *args, size, start])
            distances = {hit["photo_id"]: hit["distance"] for hit in hits}
        else:
            distances = dict(ranked)
        if not relevance:
            meta["match_pool_limited"] = total > size
            total = len(distances)
        if not distances:
            items = []
        elif relevance:
            found = {p["id"]: p for p in rows(db, f"SELECT * FROM photos WHERE id IN ({marks(distances)})", list(distances))}
            items = [found[i] for i in distances]
        else:
            order, order_args = photo_order(ordering["sort"], person_ids)
            items = rows(db, f"SELECT p.* {source} AND p.id IN ({marks(distances)}) ORDER BY {order} LIMIT ? OFFSET ?",
                         [*args, *distances, *order_args, limit, offset])
        return {"items": [photo_json({**p, "distance": distances[p["id"]]}) for p in items], "total": total, **meta, **ordering}

    def unknown_groups(db, owner, after=None, limit=None):
        bounds = ""
        args = [owner]
        if after is not None:
            photo_count, cluster_id = after
            bounds = "HAVING photo_count < ? OR (photo_count = ? AND f.cluster_id > ?) "
            args.extend((photo_count, photo_count, cluster_id))
        page_limit = "" if limit is None else "LIMIT ?"
        if limit is not None:
            args.append(limit)
        return rows(db, "WITH unnamed AS (SELECT NULL AS person_id,p.owner_id,NULL AS name,min(f.id) AS cover_face_id,0 AS hidden,"
                    "f.cluster_id AS cluster_id,count(DISTINCT p.id) AS photo_count "
                    "FROM v_face_person fp JOIN faces f ON f.id=fp.face_id JOIN photos p ON p.id=fp.photo_id "
                    "WHERE p.owner_id=? AND p.visibility='active' AND p.thumbs_ready_at IS NOT NULL AND fp.unnamed_cluster_id IS NOT NULL "
                    f"GROUP BY f.cluster_id {bounds}ORDER BY photo_count DESC,cluster_id {page_limit}) "
                    "SELECT unnamed.*,(SELECT photo_id FROM faces WHERE id=unnamed.cover_face_id) AS cover_photo_id "
                    "FROM unnamed ORDER BY photo_count DESC,cluster_id", args)

    @app.get(API + "/people")
    def people(db: DB, owner: Owner, named_only: bool = False):
        named = rows(db, "WITH photo_counts AS ("
                     "SELECT pp.person_id,count(*) AS photo_count FROM v_photo_person pp "
                     "JOIN photos p ON p.id=pp.photo_id WHERE p.owner_id=? AND p.visibility='active' AND p.thumbs_ready_at IS NOT NULL "
                     "GROUP BY pp.person_id), "
                     "named AS (SELECT pe.id AS person_id,pe.owner_id,pe.name,pe.hidden,NULL AS cluster_id,"
                     "coalesce(pc.photo_count,0) AS photo_count,"
                     "CASE WHEN max(CASE WHEN p.id IS NOT NULL "
                     "AND fp.face_id=pe.cover_face_id THEN 1 ELSE 0 END)=1 THEN pe.cover_face_id "
                     "ELSE min(CASE WHEN p.id IS NOT NULL THEN fp.face_id END) END AS cover_face_id "
                     "FROM people pe LEFT JOIN photo_counts pc ON pc.person_id=pe.id "
                     "LEFT JOIN v_face_person fp ON fp.person_id=pe.id "
                     "LEFT JOIN photos p ON p.id=fp.photo_id AND p.owner_id=pe.owner_id AND p.visibility='active' AND p.thumbs_ready_at IS NOT NULL "
                     "WHERE pe.owner_id=? AND pe.hidden=0 GROUP BY pe.id) "
                     "SELECT named.*,(SELECT photo_id FROM faces WHERE id=named.cover_face_id) AS cover_photo_id "
                     "FROM named ORDER BY name IS NULL,name", (owner, owner))
        return {"items": named if named_only else named + unknown_groups(db, owner)}

    @app.get(API + "/people/unknown")
    def unknown_people(db: DB, owner: Owner, limit: int = Query(24, ge=1, le=100),
                             after: str | None = Query(None, pattern=r"^[1-9][0-9]{0,18}:[0-9]{1,19}$")):
        # Keep the boundary's size in the cursor; the cluster may have been named since that page.
        boundary = tuple(map(int, after.split(":"))) if after is not None else None
        if boundary is not None and max(boundary) > 2**63 - 1:
            raise HTTPException(422, "Invalid unknown face cursor")
        groups = unknown_groups(db, owner, boundary, limit + 1)
        items = groups[:limit]
        cursor = f"{items[-1]['photo_count']}:{items[-1]['cluster_id']}" if len(groups) > limit else None
        result = {"items": items, "next_cursor": cursor}
        if after is None:
            result["total"] = db.execute(
                "SELECT count(DISTINCT fp.unnamed_cluster_id) FROM v_face_person fp "
                "JOIN photos p ON p.id=fp.photo_id WHERE p.owner_id=? AND p.visibility='active' AND p.thumbs_ready_at IS NOT NULL",
                (owner,),
            ).fetchone()[0]
        return result

    def cluster_person(db, cluster_id, owner):
        cluster_owned(db, cluster_id, owner)
        mapping = db.execute("SELECT cp.person_id FROM cluster_person cp JOIN people p ON p.id=cp.person_id WHERE cp.cluster_id=? AND p.owner_id=?", (cluster_id, owner)).fetchone()
        if mapping:
            return mapping[0]
        cover = db.execute("SELECT min(f.id) FROM faces f JOIN photos p ON p.id=f.photo_id WHERE f.cluster_id=? AND p.owner_id=?", (cluster_id, owner)).fetchone()[0]
        person_id = db.execute("INSERT INTO people(owner_id,cover_face_id,created_at) VALUES (?,?,?)", (owner, cover, utcnow())).lastrowid
        db.execute("INSERT INTO cluster_person VALUES (?,?)", (cluster_id, person_id))
        return person_id

    def unowned_cluster(db, cluster_id):
        return db.execute("SELECT 1 FROM cluster_person WHERE cluster_id=?", (cluster_id,)).fetchone() is None

    def check_previews(db, owner, clusters, previews, *, suggestion=False):
        if not previews:
            return
        if not previews.keys() <= set(clusters):
            raise HTTPException(422, "A preview must belong to a group in this action.")
        selection = "f.id" if suggestion else "min(f.id)"
        grouping = "" if suggestion else " GROUP BY f.cluster_id"
        face_filter = f" AND f.id IN ({marks(previews)})" if suggestion else ""
        visible = {(r[0], r[1]) for r in db.execute(
            f"""SELECT f.cluster_id,{selection} FROM faces f CROSS JOIN photos p ON p.id=f.photo_id
                WHERE f.cluster_id IN ({marks(previews)}) AND p.owner_id=? AND p.visibility='active'
                AND NOT EXISTS (SELECT 1 FROM face_overrides o WHERE o.face_id=f.id)
                AND NOT EXISTS (SELECT 1 FROM cluster_person c WHERE c.cluster_id=f.cluster_id)
                AND p.thumbs_ready_at IS NOT NULL{face_filter}{grouping}""",
            (*previews, owner, *(previews.values() if suggestion else ())))}
        if not previews.items() <= visible:
            raise HTTPException(409, "This face preview changed. Reload the groups before assigning a name.")

    def record_label_batch(db, person_id, source, parameters, labeled_at, action, review_id=None, preview_ids=()):
        if face_feedback_enabled(db):
            is_preview = f"f.id IN ({marks(preview_ids)})" if preview_ids else "0"
            db.execute(f"""INSERT INTO face_batch_label_events
                (batch_key,action,owner_id,face_id,cluster_id,person_id,labeled_at,suggestion_review_id,preview_confirmed)
                SELECT ?,?,p.owner_id,f.id,f.cluster_id,?,?,?,{is_preview} FROM ({source}) members
                JOIN faces f ON f.id=members.face_id JOIN photos p ON p.id=f.photo_id""",
                       (uuid4().hex, action, person_id, labeled_at, review_id, *preview_ids, *parameters))

    def label_faces(db, person_id, source, parameters, *, batch_action=None, preview_ids=()):
        labeled_at = utcnow()
        db.execute("INSERT INTO face_labels(face_id,person_id,labeled_at,verified) SELECT face_id,?,?,1 FROM (" + source + ") WHERE true "
                   "ON CONFLICT(face_id) DO UPDATE SET person_id=excluded.person_id,labeled_at=excluded.labeled_at,verified=1",
                   (person_id, labeled_at, *parameters))
        db.execute("DELETE FROM face_label_rejections WHERE person_id=? AND face_id IN (" + source + ")",
                   (person_id, *parameters))
        if batch_action is not None:
            record_label_batch(db, person_id, source, parameters, labeled_at, batch_action, preview_ids=preview_ids)
        return labeled_at

    def named_people(db, owner):
        return rows(db, """
            SELECT pe.id AS person_id,pe.name,pe.cover_face_id,
                   max(l.labeled_at) AS last_labeled_at
            FROM people pe LEFT JOIN face_labels l ON l.person_id=pe.id AND l.verified=1
            WHERE pe.owner_id=? AND pe.name IS NOT NULL AND pe.hidden=0
            GROUP BY pe.id ORDER BY last_labeled_at DESC,pe.name COLLATE NOCASE,pe.id""", (owner,))

    @app.get(API + "/faces/{face_id}/people")
    def face_people(face_id: int, db: DB, owner: Owner):
        if not db.execute("SELECT 1 FROM faces f JOIN photos p ON p.id=f.photo_id WHERE f.id=? AND p.owner_id=?",
                         (face_id, owner)).fetchone():
            raise HTTPException(404, "Face not found")
        return {"items": named_people(db, owner)}

    @app.get(API + "/photos/{photo_id}/people")
    def photo_people_choices(photo_id: int, db: DB, owner: Owner):
        owned(db, "photos", photo_id, owner)
        return {"items": named_people(db, owner)}

    @app.post(API + "/photos/{photo_id}/people", status_code=201,
              description="Tag a named person on a photo whose face was not detected or identified.")
    def add_photo_person(photo_id: int, body: PhotoPerson, db: DB, owner: Owner):
        with transaction(db):
            owned(db, "photos", photo_id, owner)
            person = owned(db, "people", body.person_id, owner)
            if not person["name"] or person["hidden"]:
                raise HTTPException(422, "Choose a named, visible person")
            if db.execute("SELECT 1 FROM v_face_person WHERE photo_id=? AND person_id=?",
                          (photo_id, body.person_id)).fetchone():
                raise HTTPException(409, "This person is already identified in the photo")
            db.execute("INSERT INTO photo_people(photo_id,person_id,added_at) VALUES (?,?,?) "
                       "ON CONFLICT(photo_id,person_id) DO NOTHING", (photo_id, body.person_id, utcnow()))
            return {"items": tagged_people(db, photo_id, owner)}

    @app.delete(API + "/photos/{photo_id}/people/{person_id}")
    def remove_photo_person(photo_id: int, person_id: int, db: DB, owner: Owner):
        with transaction(db):
            owned(db, "photos", photo_id, owner)
            owned(db, "people", person_id, owner)
            db.execute("DELETE FROM photo_people WHERE photo_id=? AND person_id=?", (photo_id, person_id))
            return {"items": tagged_people(db, photo_id, owner)}

    def face_state(db, face_id, owner):
        return db.execute("""
            SELECT fp.person_id,fp.cluster_id,f.photo_id,
                (pc.face_id IS NOT NULL AND pc.cluster_id IS fp.cluster_id AND pc.person_id IS fp.person_id) photo_confirmed,
                CASE WHEN l.verified=1 AND l.person_id IS fp.person_id
                          AND (l.person_id IS NOT NULL OR o.face_id IS NOT NULL) THEN 'verified_label'
                     WHEN o.face_id IS NOT NULL THEN 'override'
                     WHEN fp.person_id IS NOT NULL THEN 'cluster_mapping'
                     ELSE 'unassigned' END AS prior_basis
            FROM faces f JOIN photos p ON p.id=f.photo_id JOIN v_face_person fp ON fp.face_id=f.id
            LEFT JOIN face_overrides o ON o.face_id=f.id LEFT JOIN face_labels l ON l.face_id=f.id
            LEFT JOIN photo_face_confirmations pc ON pc.face_id=f.id AND pc.superseded_at IS NULL
            WHERE f.id=? AND p.owner_id=?""", (face_id, owner)).fetchone()

    def named_choice(db, person_id, owner):
        person = owned(db, "people", person_id, owner)
        if not person["name"] or person["hidden"]:
            raise HTTPException(422, "Choose a named, visible person")
        return person

    def save_face_label(db, face_id, face, person_id, source):
        """Explicit sources certify the decision; an unspecified client only overrides."""
        explicit = source != "unspecified"
        if face_feedback_enabled(db):
            basis = face["prior_basis"]
            if source == "picker_v1" and face["photo_confirmed"]:
                basis = "unassigned" if face["person_id"] is None else "cluster_mapping"
            db.execute("""
                INSERT INTO face_correction_events
                   (face_id,source,prior_person_id,new_person_id,prior_basis,prediction_id,reviewed_at)
                VALUES (?,?,?,?,?,(SELECT id FROM face_named_predictions WHERE face_id=?
                          AND cluster_id=? AND person_id=? AND ?='cluster_mapping'
                          ORDER BY id DESC LIMIT 1),?)""",
                (face_id, source, face["person_id"], person_id, basis,
                 face_id, face["cluster_id"], face["person_id"], basis, utcnow()))
        apply_face_label(db, face_id, face, person_id, explicit)

    def apply_face_label(db, face_id, face, person_id, explicit):
        if explicit and face["person_id"] is not None and face["person_id"] != person_id:
            db.execute("INSERT INTO face_label_rejections VALUES (?,?,?) "
                      "ON CONFLICT(face_id,person_id) DO UPDATE SET rejected_at=excluded.rejected_at",
                      (face_id, face["person_id"], utcnow()))
        db.execute("INSERT INTO face_overrides VALUES (?,?) "
                  "ON CONFLICT(face_id) DO UPDATE SET person_id=excluded.person_id",
                  (face_id, person_id))
        if explicit:
            label_faces(db, person_id, "SELECT ? AS face_id", (face_id,))
        elif face["prior_basis"] != "verified_label" or person_id != face["person_id"]:
            # The override is authoritative, but an unspecified client cannot
            # certify a new training example or retract a human rejection.
            db.execute("INSERT INTO face_labels(face_id,person_id,labeled_at,verified) VALUES (?,?,?,0) "
                       "ON CONFLICT(face_id) DO UPDATE SET person_id=excluded.person_id,"
                       "labeled_at=excluded.labeled_at,verified=0", (face_id, person_id, utcnow()))

    def confirm_photo_context(db, owner, photo_id, edited_ids, token):
        if not token or not face_feedback_enabled(db):
            return {}
        faces = photo_faces(db, owner, photo_id)
        edited = set(edited_ids)
        if token != photo_face_token(owner, photo_id, faces) or not edited <= {f["id"] for f in faces}:
            return {"photo_context_changed": True}
        now, key = utcnow(), uuid4().hex
        peers = [f for f in faces if f["confirmable"] and f["id"] not in edited]
        for f in peers:
            db.execute("INSERT INTO face_overrides VALUES (?,?)", (f["id"], f["person_id"]))
            db.execute("""INSERT INTO face_labels(face_id,person_id,labeled_at,verified) VALUES (?,?,?,1)
                ON CONFLICT(face_id) DO UPDATE SET person_id=excluded.person_id,labeled_at=excluded.labeled_at,verified=1""",
                       (f["id"], f["person_id"], now))
            db.execute("""INSERT INTO photo_face_confirmations
                (edit_key,edited_face_id,face_id,person_id,cluster_id,confirmed_at) VALUES (?,?,?,?,?,?)""",
                       (key, edited_ids[0], f["id"], f["person_id"], f["cluster_id"], now))
        return {"other_faces_confirmed": len(peers)}

    @app.patch(API + "/faces/{face_id}/label")
    def relabel_face(face_id: int, body: FaceLabel, db: DB, owner: Owner):
        with transaction(db):
            face = face_state(db, face_id, owner)
            if face is None:
                raise HTTPException(404, "Face not found")
            person = named_choice(db, body.person_id, owner) if body.person_id is not None else None
            picker = "picker_prior_person_id" in body.model_fields_set
            if picker and body.picker_prior_person_id != face["person_id"]:
                raise HTTPException(409, "This face changed. Reopen the photo before choosing a person.")
            if body.photo_face_token and not picker:
                raise HTTPException(422, "A photo confirmation requires the face picker's prior identity.")
            confirmation = confirm_photo_context(db, owner, face["photo_id"], [face_id], body.photo_face_token)
            save_face_label(db, face_id, face, body.person_id, "picker_v1" if picker else "unspecified")
        return {"id": face_id, "person_id": body.person_id, "name": person["name"] if person else None,
                "unnamed_cluster_id": None, **confirmation}

    # Face check: a stable random sample of named faces that only inherited their
    # identity from an automatic cluster. Faces with any explicit decision are excluded.
    FACE_CHECK = "face_check_v1"
    FACE_CHECK_ELIGIBLE = """
        SELECT f.id AS face_id,f.photo_id,fp.person_id,pe.name,p.taken_at_local,p.sha256
        FROM faces f JOIN photos p ON p.id=f.photo_id JOIN v_face_person fp ON fp.face_id=f.id
        JOIN people pe ON pe.id=fp.person_id
        WHERE p.owner_id=:owner AND p.visibility='active' AND p.thumbs_ready_at IS NOT NULL AND pe.owner_id=:owner
          AND pe.name IS NOT NULL AND pe.hidden=0
          AND NOT EXISTS (SELECT 1 FROM face_overrides o WHERE o.face_id=f.id)
          AND NOT EXISTS (SELECT 1 FROM face_labels l WHERE l.face_id=f.id AND l.verified=1)
          AND NOT EXISTS (SELECT 1 FROM face_label_rejections r WHERE r.face_id=f.id)
          AND NOT EXISTS (SELECT 1 FROM face_blind_events e WHERE e.owner_id=p.owner_id AND e.face_id=f.id
                          AND e.event <> 'offered')
          AND NOT EXISTS (SELECT 1 FROM face_check_events e WHERE e.owner_id=:owner
                          AND e.face_id=f.id AND e.event IN ('response','skipped'))"""

    def face_check_rank(owner, face_id):
        return hashlib.sha256(f"{FACE_CHECK}:{owner}:{face_id}".encode()).hexdigest()

    def face_check_enabled(db):
        return settings_values(db).get("feedback.face_check_v1") is True

    def proposals_enabled(db):
        return face_feedback_enabled(db) and face_check_enabled(db)

    @contextlib.contextmanager
    def face_queue_transaction(db, held):
        if not held:
            with transaction(db):
                yield
            return
        # WAL lookahead must not hold the writer lock during selection. A
        # conflicting write invalidates this snapshot, including its new picks.
        try:
            with db:
                db.execute("BEGIN")
                yield
        except sqlite3.OperationalError as exc:
            if (getattr(exc, "sqlite_errorcode", 0) & 0xff) == sqlite3.SQLITE_BUSY:
                raise HTTPException(412, "The review queue changed. No new batch was saved.") from exc
            raise

    register_blind_faces(app, database, current_user, proposals_enabled, face_state, apply_face_label)

    def face_proposals(db, owner):
        try:
            return eligible_proposals(db, app.state.store_root, owner)
        except (OSError, ValueError):
            LOG.error("Private face name proposals are unavailable or invalid")
            raise HTTPException(503, "Face name suggestions are unavailable") from None

    def proposal_step(db, owner, item, event, chosen=None):
        db.execute("""INSERT INTO face_proposal_events
            (owner_id,face_id,proposed_person_id,proposal_key,model,event,chosen_person_id,created_at)
            VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(owner_id,face_id,proposal_key,event) DO NOTHING""",
            (owner, item["face_id"], item["person_id"], item["proposal_key"], item["model"], event, chosen, utcnow()))

    def offered_proposal(db, owner, face_id, key):
        if not proposals_enabled(db):
            raise HTTPException(409, "Face suggestions are paused")
        item = next((i for i in face_proposals(db, owner) if i["face_id"] == face_id and i["proposal_key"] == key), None)
        if item is None or not db.execute("""SELECT 1 FROM face_proposal_events
                WHERE owner_id=? AND face_id=? AND proposal_key=? AND event='offered'""",
                (owner, face_id, key)).fetchone():
            raise HTTPException(409, "This face or suggestion changed. Reload the suggestions.")
        return item

    @app.post(API + "/face-proposals/queue")
    def proposal_queue(body: FaceCheckQueue, db: DB, owner: Owner):
        held = set(body.in_hand)
        with face_queue_transaction(db, held):
            if not proposals_enabled(db):
                return {"enabled": False, "items": [], "eligible": 0}
            candidates = face_proposals(db, owner)
            if held:
                offered = {r[0] for r in db.execute(f"""SELECT DISTINCT face_id FROM face_proposal_events
                    WHERE owner_id=? AND event='offered' AND face_id IN ({marks(held)})""", (owner, *held))}
                if held != offered:
                    raise HTTPException(422, "Only previously offered faces can be held by the current batch.")
                candidates = [i for i in candidates if i["face_id"] not in held]
            items = candidates[:body.limit]
            for item in items:
                proposal_step(db, owner, item, "offered")
                del item["model"]
                item["thumbnail_url"] = f"{PREFIX}/media/thumb/{item.pop('sha256')}/256"
        return {"items": items, "eligible": len(candidates), "enabled": True}

    @app.post(API + "/face-proposals/{face_id}/exposed", status_code=204)
    def expose_proposal(face_id: int, body: ProposalKey, db: DB, owner: Owner):
        with transaction(db):
            proposal_step(db, owner, offered_proposal(db, owner, face_id, body.proposal_key), "exposed")
        return Response(status_code=204)

    @app.post(API + "/face-proposals/{face_id}/answer")
    def answer_proposal(face_id: int, body: ProposalAnswer, db: DB, owner: Owner):
        if (body.response == "no_other") != (body.person_id is not None):
            raise HTTPException(422, "Choose a person only when identifying someone else")
        with transaction(db):
            item = offered_proposal(db, owner, face_id, body.proposal_key)
            suggested = item["person_id"]
            chosen = suggested if body.response == "yes" else body.person_id
            if body.response == "no_other":
                named_choice(db, chosen, owner)
                if chosen == suggested:
                    raise HTTPException(422, "Choose a different person")
            proposal_step(db, owner, item, body.response, chosen)
            if body.response in ("no_other", "not_this_person", "no_unknown"):
                db.execute("INSERT INTO face_label_rejections VALUES (?,?,?)", (face_id, suggested, utcnow()))
            if body.response in ("yes", "no_other", "no_unknown"):
                apply_face_label(db, face_id, face_state(db, face_id, owner), chosen, explicit=True)
        return {"face_id": face_id, "response": body.response}

    def face_check_event(db, owner, event, surface, face_id=None, prior_person_id=None,
                         response=None, new_person_id=None, arm=None, scores=None, priority=False):
        db.execute("""INSERT INTO face_check_events(study,owner_id,event,surface,face_id,sample_rank,
                        prior_person_id,response,new_person_id,created_at,arm,margin,selector,priority,
                        rival_person_id,rival_cosine) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (FACE_CHECK, owner, event, surface, face_id,
                    face_check_rank(owner, face_id) if face_id is not None else None,
                    prior_person_id, response, new_person_id, utcnow(), arm, scores.margin if scores else None,
                    FACE_CHECK_SELECTOR if arm else None, int(priority),
                    scores.rival_id if scores else None, scores.rival_cosine if scores else None))

    # The low-margin arm targets faces whose automatic identity is closer to another
    # person's verified faces than to its own: margin = best own - best other cosine.
    # margin:2 serves that stratum lowest margin first and gives it four picks per uniform pick.
    FACE_CHECK_SELECTOR = "margin:2"
    FACE_CHECK_LOW_MARGIN = 0.0
    FACE_CHECK_TARGETED_PER_UNIFORM = 4
    FACE_CHECK_MARGIN_CACHE_LIMIT = 32768
    # margin_lock serializes the queue and the startup prewarm; retain scalar scores, never candidate vectors.
    margin_cache = {"owner": None, "exemplars": set(), "scores": {}}
    margin_lock = threading.Lock()

    def prewarm_face_check(background=True, held=False):
        if not held:
            margin_lock.acquire()
        try:
            with contextlib.suppress(AttributeError, OSError):
                if background:
                    os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
            started = time.monotonic()
            db = connect("api", app.state.db_path, cache_size_kib=65536)
            try:
                settings = settings_values(db)
                last = db.execute("SELECT owner_id FROM face_check_events ORDER BY id DESC LIMIT 1").fetchone()
                if (last is None or settings.get("feedback.face_check_v1") is not True
                        or settings.get("feedback.face_check_targeted_v1") is not True):
                    return
                owner = last[0]
                # A read snapshot only: the queue's write transaction is never held up by this load.
                db.execute("BEGIN")
                try:
                    assigned = {r[0] for r in db.execute(
                        "SELECT face_id FROM face_check_events WHERE owner_id=? AND event='assigned'", (owner,))}
                    fresh = [item for item in rows(db, FACE_CHECK_ELIGIBLE, {"owner": owner})
                             if item["face_id"] not in assigned]
                    face_check_margins(db, owner)(fresh)
                finally:
                    db.execute("ROLLBACK")
            finally:
                db.close()
            LOG.info("Face check margins prewarmed in %.1f s", time.monotonic() - started)
        except Exception:
            LOG.exception("Face check prewarm failed")
        finally:
            margin_lock.release()

    def face_check_margins(db, owner):
        exemplars = db.execute(
            """SELECT l.person_id,v.embedding,f.id FROM face_labels l
               JOIN v_face_person fp ON fp.face_id=l.face_id AND fp.person_id=l.person_id
               JOIN people pe ON pe.id=l.person_id JOIN faces f ON f.id=l.face_id
               JOIN photos p ON p.id=f.photo_id JOIN vec_faces v ON v.face_id=f.id
               WHERE l.verified=1 AND pe.owner_id=? AND p.owner_id=? AND pe.name IS NOT NULL
                 AND pe.hidden=0 AND f.model_version=? ORDER BY l.person_id""",
            (owner, owner, FACE_VERSION)).fetchall()
        signatures = [(row[0], row[2], hashlib.sha256(row[1]).digest()) for row in exemplars]
        current = set(signatures)
        reusable = margin_cache["owner"] == owner and margin_cache["exemplars"].issubset(current)
        cached = margin_cache["scores"] if reusable else {}
        added = [row for row, signature in zip(exemplars, signatures)
                 if not reusable or signature not in margin_cache["exemplars"]]
        banks = {}

        def score(scoring, found, incremental):
            key = bool(incremental)
            if key not in banks:
                rows = added if incremental else exemplars
                people = [row[0] for row in rows]
                starts = [i for i, person in enumerate(people) if i == 0 or people[i - 1] != person]
                bank_people = [people[i] for i in starts]
                banks[key] = (unit_rows([row[1] for row in rows]) if rows else None,
                              starts, {p: n for n, p in enumerate(bank_people)}, bank_people)
            bank, starts, column, bank_people = banks[key]
            if bank is None:
                return [(None, None, None)] * len(scoring)
            best = np.maximum.reduceat(unit_rows([found[item["face_id"]] for item in scoring]) @ bank.T,
                                       starts, axis=1)
            own_columns = np.array([column.get(item["person_id"], -1) for item in scoring])
            indices = np.arange(len(scoring))
            has_own = own_columns >= 0
            own = np.full(len(scoring), np.nan, dtype=np.float32)
            own[has_own] = best[indices[has_own], own_columns[has_own]]
            best[indices[has_own], own_columns[has_own]] = -np.inf
            winners = best.argmax(axis=1)
            other = best[indices, winners]
            unique = np.isfinite(other) & (np.count_nonzero(best == other[:, None], axis=1) == 1)
            return [(float(a) if present else None, float(b) if np.isfinite(b) else None,
                     bank_people[w] if distinct else None)
                    for a, b, present, w, distinct in zip(own, other, has_own, winners, unique)]

        updated = {}

        def maximum(previous, value):
            if previous is None:
                return value
            return previous if value is None else max(previous, value)

        def margins(items):
            """Margins of items (dicts with face_id and person_id); None if a face has no embedding."""
            # Fetch in face-ID order so adjacent samples reuse vec0 embedding chunks,
            # rather than rereading them in the random review order.
            ordered = sorted(items, key=lambda item: item["face_id"])
            result = {item["face_id"]: FaceCheckScores(False) for item in items}
            for start in range(0, len(ordered), 4096):
                chunk = ordered[start:start + 4096]
                found = dict(db.execute(
                    f"""SELECT f.id,v.embedding FROM faces f JOIN vec_faces v ON v.face_id=f.id
                        WHERE f.model_version=? AND f.id IN ({marks(chunk)})""",
                    (FACE_VERSION, *[item["face_id"] for item in chunk])).fetchall())
                known = [item for item in chunk if item["face_id"] in found]
                fingerprints = {item["face_id"]: (item["person_id"], hashlib.sha256(found[item["face_id"]]).digest())
                                for item in known}
                groups = {False: [], True: []}
                for item in known:
                    previous = cached.get(item["face_id"])
                    groups[previous is not None and previous[0] == fingerprints[item["face_id"]]].append(item)
                for incremental, group in groups.items():
                    for offset in range(0, len(group), 1024):
                        scoring = group[offset:offset + 1024]
                        scores = score(scoring, found, incremental)
                        for item, (own, other, rival) in zip(scoring, scores):
                            face = item["face_id"]
                            if incremental:
                                _, old_own, old_other, old_rival = cached[face]
                                own = maximum(old_own, own)
                                if old_other is not None and (other is None or old_other > other):
                                    other, rival = old_other, old_rival
                                elif old_other == other and old_rival != rival:
                                    rival = None  # Equal best values for different people do not identify a winner.
                            margin = None if own is None else float(np.float32(own) - np.float32(
                                other if other is not None else -1.0))
                            result[face] = FaceCheckScores(True, margin, rival, other)
                            if len(updated) < FACE_CHECK_MARGIN_CACHE_LIMIT or face in updated:
                                updated[face] = (fingerprints[face], own, other, rival)
                found.clear()
            margin_cache.update(owner=owner, exemplars=current, scores=updated)
            return result
        return margins

    def face_check_item(db, owner, face_id):
        item = db.execute(FACE_CHECK_ELIGIBLE + " AND f.id=:face", {"owner": owner, "face": face_id}).fetchone()
        assigned = db.execute("SELECT 1 FROM face_check_events WHERE owner_id=? AND face_id=? AND event='assigned'",
                              (owner, face_id)).fetchone()
        if item is None or assigned is None:
            raise HTTPException(409, "This face is no longer in the check. Load the next faces.")
        return item

    @app.get(API + "/face-check")
    def face_check_status(db: DB, owner: Owner):
        enabled = face_check_enabled(db)
        eligible = db.execute(f"SELECT count(*) FROM ({FACE_CHECK_ELIGIBLE})", {"owner": owner}).fetchone()[0]
        def banner_events(event, days, surface="banner"):
            return db.execute("""SELECT count(*),max(created_at) FROM face_check_events
                WHERE owner_id=? AND event=? AND surface=? AND julianday(created_at)>=julianday('now',?)""",
                              (owner, event, surface, f"-{days} days")).fetchone()
        exposures, last_exposed = banner_events("exposed", 7)
        dismissed, _ = banner_events("dismissed", 14)
        completed, _ = banner_events("completed", 7, "page")
        shown_today = last_exposed is not None and db.execute(
            "SELECT julianday('now')-julianday(?)<20.0/24", (last_exposed,)).fetchone()[0]
        # At most once a day and three times a week; quiet for two weeks after a dismissal.
        banner = (enabled and eligible > 0 and not completed and not dismissed
                  and not shown_today and exposures < 3)
        return {"enabled": enabled, "eligible": eligible, "show_banner": bool(banner)}

    @app.get(API + "/contributions")
    def contributions(db: DB, owner: Owner):
        # A read-only inventory: opening guidance never assigns a face or records an exposure.
        db.execute("BEGIN")
        try:
            eligible = db.execute(f"SELECT count(*) FROM ({FACE_CHECK_ELIGIBLE})",
                                  {"owner": owner}).fetchone()[0] if face_check_enabled(db) else 0
            conflicts = db.execute(
                f"SELECT count(*) FROM v_duplicate_pairs pair WHERE pair.owner_id=? AND {DUPLICATE_CONFLICT} AND {PAIR_READY}",
                (owner,)).fetchone()[0]
            triage = db.execute("""SELECT count(*) FROM photos WHERE owner_id=? AND visibility='active' AND thumbs_ready_at IS NOT NULL
                AND junk_tier='triage' AND decision IS NULL""", (owner,)).fetchone()[0]
            duplicates = db.execute(f"""SELECT count(*) FROM v_duplicate_pairs pair
                JOIN duplicate_evaluations e ON e.photo_id=pair.photo_id AND e.keeper_id=pair.keeper_id
                AND e.version=? AND e.inputs=pair.inputs AND e.outcome IN ('propose','abstain')
                WHERE pair.owner_id=? AND {PAIR_READY} AND NOT EXISTS (
                    SELECT 1 FROM duplicate_feedback f JOIN duplicate_evaluations old ON old.id=f.evaluation_id
                    WHERE old.photo_id=pair.photo_id AND old.keeper_id=pair.keeper_id AND f.owner_id=pair.owner_id)""",
                (DUPLICATE_SHADOW_VERSION, owner)).fetchone()[0]
            progress = review_progress(db, owner)
            routine = (recent_routine_confirmations(db, owner) if eligible and triage
                       and settings_values(db).get("feedback.face_check_targeted_v1") is True else 0)
            proposal_error = None
            blind_error = None
            try:
                blind_count = len(blind_faces_available(db, app.state.store_root, owner)[1]) if proposals_enabled(db) else 0
            except HTTPException as exc:
                if exc.status_code not in (409, 503):
                    raise
                blind_count, blind_error = 0, exc.detail
            try:
                proposals = len(face_proposals(db, owner)) if proposals_enabled(db) else 0
            except HTTPException as exc:
                if exc.status_code != 503:
                    raise
                proposals, proposal_error = 0, exc.detail
        finally:
            db.rollback()
        return {"tasks": {"conflicts": conflicts, "faces": eligible, "triage": triage, "duplicates": duplicates,
                          **({"face_proposals": proposals} if proposals else {}),
                          **({"blind_faces": blind_count} if blind_count else {})},
                **({"blind_error": blind_error} if blind_error else {}),
                **({"recent_routine_confirmations": routine} if routine else {}),
                **({"proposal_error": proposal_error} if proposal_error else {}),
                "progress": progress, "window_days": 7, "as_of": utcnow()}

    @app.post(API + "/face-check/queue")
    def face_check_queue(body: FaceCheckQueue, db: DB, owner: Owner):
        held = set(body.in_hand)

        def select_batch():
            if not face_check_enabled(db):
                return {"enabled": False, "items": []}, [], []
            candidates = rows(db, FACE_CHECK_ELIGIBLE, {"owner": owner})
            candidates.sort(key=lambda item: face_check_rank(owner, item["face_id"]))
            try:
                priorities = load_face_priority(app.state.store_root)
            except (OSError, ValueError):
                LOG.error("Face review priority is unavailable or invalid")
                raise HTTPException(503, "Face review ordering is unavailable. Please try again later.")
            def prioritized(item):
                return (owner, item["face_id"], item["person_id"], item["sha256"]) in priorities
            assigned = {r[0] for r in db.execute(
                "SELECT face_id FROM face_check_events WHERE owner_id=? AND event='assigned'", (owner,))}
            if held:
                if not held <= assigned:
                    raise HTTPException(422, "Only previously assigned faces can be held by the current batch.")
                candidates = [i for i in candidates if i["face_id"] not in held]
            # Unanswered assignments return first so an assigned face is never silently replaced.
            items = [item for item in candidates if item["face_id"] in assigned][:body.limit]
            fresh = [item for item in candidates if item["face_id"] not in assigned]
            urgent = [item for item in fresh if prioritized(item)][:body.limit - len(items)]
            urgent_ids = {item["face_id"] for item in urgent}
            with margin_lock:
                picks = face_check_picks(db, owner, [item for item in fresh if item["face_id"] not in urgent_ids],
                                        body.limit - len(items) - len(urgent))
            # Rank order keeps the page blind to which arm chose a face.
            items = sorted(items + urgent + [pick[0] for pick in picks],
                           key=lambda item: (not prioritized(item), face_check_rank(owner, item["face_id"])))
            for item in items:
                item["thumbnail_url"] = f"{PREFIX}/media/thumb/{item.pop('sha256')}/256"
            return {"enabled": True, "items": items, "eligible": len(candidates)}, urgent, picks

        def save_batch(batch):
            response, urgent, picks = batch
            for item in urgent:
                face_check_event(db, owner, "assigned", "page", item["face_id"], item["person_id"],
                                 priority=True)
            for item, arm, scores in picks:
                face_check_event(db, owner, "assigned", "page", item["face_id"], item["person_id"],
                                 arm=arm, scores=scores)
            return response

        if held:
            with face_queue_transaction(db, held):
                return save_batch(select_batch())
        started = time.monotonic()
        selection_s = transaction_s = 0.0

        def report(response, mode, attempts):
            LOG.info("Face check queue mode=%s attempts=%d selection_s=%.3f transaction_s=%.3f total_s=%.3f",
                     mode, attempts, selection_s, transaction_s, time.monotonic() - started)
            return response

        # Select without the writer lock, then fence the plan on this same
        # connection. Any intervening commit requires a new read snapshot.
        for attempt in range(2):
            with db:
                db.execute("BEGIN")
                version = db.execute("PRAGMA data_version").fetchone()[0]
                selection_started = time.monotonic()
                batch = select_batch()
                selection_s += time.monotonic() - selection_started
            transaction_started = time.monotonic()
            with transaction(db):
                valid = db.execute("PRAGMA data_version").fetchone()[0] == version
                if valid:
                    response = save_batch(batch)
            transaction_s += time.monotonic() - transaction_started
            if valid:
                return report(response, "optimistic", attempt + 1)
        # During ingest even unrelated worker commits can invalidate both plans.
        # Fall back to the previous locked selection rather than denying review.
        transaction_started = time.monotonic()
        with transaction(db):
            selection_started = time.monotonic()
            batch = select_batch()
            selection_s += time.monotonic() - selection_started
            response = save_batch(batch)
        transaction_s += time.monotonic() - transaction_started
        return report(response, "locked", 3)

    def face_check_picks(db, owner, fresh, limit):
        """Mix low-margin picks (lowest margin first) with uniform picks in stable SHA-256 rank order."""
        if limit <= 0 or not fresh:
            return []
        margins = face_check_margins(db, owner)
        known = {}
        chosen = set()
        stratum = None

        def low_margin():
            nonlocal stratum
            if stratum is None:
                known.update(margins([item for item in fresh if item["face_id"] not in known]))
                # Faces whose person has no exemplars stay in the stratum, after every measured margin.
                stratum = [(index, item) for index, item in enumerate(fresh)
                           if known[item["face_id"]].has_vector and (known[item["face_id"]].margin is None
                                                                     or known[item["face_id"]].margin < FACE_CHECK_LOW_MARGIN)]
                stratum.sort(key=lambda pair: (known[pair[1]["face_id"]].margin is None,
                                               known[pair[1]["face_id"]].margin or 0.0, pair[0]))
            return next((item for _, item in stratum if item["face_id"] not in chosen), None)

        def uniform():
            item = next((item for item in fresh if item["face_id"] not in chosen), None)
            if item is not None and item["face_id"] not in known:
                known.update(margins([item]))
            return item

        counts = dict(db.execute("""SELECT arm,count(*) FROM face_check_events WHERE owner_id=?
                                    AND event='assigned' AND arm IS NOT NULL GROUP BY arm""", (owner,)).fetchall())
        targeted = settings_values(db).get("feedback.face_check_targeted_v1") is True
        picks = []
        while len(picks) < limit:
            item, arm = None, "uniform"
            # Keep the arms near their target ratio across batches; a uniform pick follows every four targeted.
            if targeted and counts.get("low_margin", 0) < FACE_CHECK_TARGETED_PER_UNIFORM * (counts.get("uniform", 0) + 1):
                item, arm = low_margin(), "low_margin"
            if item is None:
                item, arm = uniform(), "uniform"
            if item is None:
                break
            chosen.add(item["face_id"])
            counts[arm] = counts.get(arm, 0) + 1
            picks.append((item, arm, known[item["face_id"]]))
        return picks

    @app.post(API + "/face-check/events", status_code=204)
    def face_check_record(body: FaceCheckEvent, db: DB, owner: Owner):
        banner = {"exposed", "started", "dismissed"}
        page = {"exposed", "skipped", "completed"}
        if body.event not in (banner if body.surface == "banner" else page):
            raise HTTPException(422, "Event is not valid for this surface")
        per_face = body.surface == "page" and body.event != "completed"
        if per_face != (body.face_id is not None):
            raise HTTPException(422, "A face is required only for page exposure or skip")
        with transaction(db):
            if not face_check_enabled(db):
                raise HTTPException(409, "Face check is paused")
            prior = face_check_item(db, owner, body.face_id)["person_id"] if per_face else None
            face_check_event(db, owner, body.event, body.surface, body.face_id, prior)
        return Response(status_code=204)

    @app.post(API + "/face-check/{face_id}/answer")
    def face_check_answer(face_id: int, body: FaceCheckAnswer, db: DB, owner: Owner):
        if (body.response == "no_other") != (body.person_id is not None):
            raise HTTPException(422, "Choose a person only when answering that it is someone else")
        with transaction(db):
            if not face_check_enabled(db):
                raise HTTPException(409, "Face check is paused")
            item = face_check_item(db, owner, face_id)
            if item["person_id"] != body.prior_person_id:
                raise HTTPException(409, "This face changed. Load the next faces.")
            if body.response == "no_other":
                named_choice(db, body.person_id, owner)
                if body.person_id == body.prior_person_id:
                    raise HTTPException(422, "Choose a different person")
            face_check_event(db, owner, "response", "page", face_id, item["person_id"],
                             body.response, body.person_id)
            if body.response != "unsure":
                face = face_state(db, face_id, owner)
                person_id = {"yes": item["person_id"], "no_unknown": None}.get(body.response, body.person_id)
                save_face_label(db, face_id, face, person_id, FACE_CHECK)
        return {"face_id": face_id, "response": body.response}

    def cluster_label_members(person_id, clusters):
        return ("SELECT face_id FROM v_face_person WHERE person_id=? "
                f"AND cluster_id IN ({marks(clusters)})", (person_id, *clusters))

    @app.get(API + "/people/{person_id}/suggestions")
    def person_suggestions(person_id: int, db: DB, owner: Owner):
        with db:
            db.execute("BEGIN")
            person = owned(db, "people", person_id, owner)
            if not person["name"] or person["hidden"]:
                raise HTTPException(404, "Named person not found")
            ordinary = visual_suggestions(db, owner, person_id)
            return suggestion_lists(ordinary, current_suggestions(db, owner, person_id))

    def suggestion_lists(ordinary, current):
        replay = {r["cluster_id"]: r for r in current}
        for item in ordinary:
            match = replay.pop(item["cluster_id"], None)
            if match is not None and match["face_id"] == item["face_id"]:
                item.update(source=match["source"], replay_token=match["replay_token"])
        return {"items": ordinary, "additional_items": list(replay.values())[:SUGGESTIONS_PAGE]}

    @app.get(API + "/people/additional-groups")
    def additional_group_people(db: DB, owner: Owner, after: int = Query(0, ge=0, le=2**63 - 1)):
        # Compare only people with cached hits, two per request; never run visual matching for the entire roster.
        with db:
            db.execute("BEGIN")
            if not db.execute("SELECT 1 FROM settings WHERE key='review.group_replay_v1' AND value='true'").fetchone():
                return {"enabled": False, "items": [], "next_cursor": None}
            candidates = rows(db, """SELECT DISTINCT h.person_id,p.name FROM group_replay_suggestions h
                CROSS JOIN people p ON p.id=h.person_id AND p.owner_id=h.owner_id
                WHERE h.owner_id=? AND h.person_id>? AND h.version=? AND p.hidden=0 AND p.name<>''
                ORDER BY h.person_id LIMIT 3""", (owner, after, REPLAY_VERSION))
            people = []
            for person in candidates[:2]:
                pid = person["person_id"]
                current = current_suggestions(db, owner, pid)
                if current:
                    extra = suggestion_lists(visual_suggestions(db, owner, pid), current)["additional_items"]
                    if extra:
                        people.append({**person, "count": len(extra)})
            return {"enabled": True, "items": people,
                    "next_cursor": candidates[1]["person_id"] if len(candidates) > 2 else None}

    def visual_suggestions(db, owner, person_id):
        # Compare every unassigned face with every face of the person; both sets are small enough for a
        # direct product, and a capped KNN per sampled reference misses most candidates.
        # Materialize reference ids first: joined directly, the planner drives from a full vec0 scan (~1.5 s).
        references = [row[0] for row in db.execute(
            """WITH refs AS MATERIALIZED (SELECT fp.face_id FROM v_face_person fp
               JOIN faces f ON f.id=fp.face_id JOIN photos p ON p.id=f.photo_id
               WHERE fp.person_id=? AND f.model_version=? AND p.owner_id=? AND p.visibility='active' AND p.thumbs_ready_at IS NOT NULL)
               SELECT v.embedding FROM refs JOIN vec_faces v ON v.face_id=refs.face_id""",
            (person_id, FACE_VERSION, owner))]
        eligible = rows(db, """SELECT f.id AS face_id,f.cluster_id,p.taken_at_local,v.embedding
                      FROM faces f JOIN photos p ON p.id=f.photo_id JOIN vec_faces v ON v.face_id=f.id
                      WHERE p.owner_id=? AND p.visibility='active' AND p.thumbs_ready_at IS NOT NULL AND f.model_version=?
                      AND f.cluster_id IS NOT NULL
                      AND NOT EXISTS (SELECT 1 FROM cluster_person cp WHERE cp.cluster_id=f.cluster_id)
                      AND NOT EXISTS (SELECT 1 FROM face_overrides o WHERE o.face_id=f.id)
                      AND NOT EXISTS (SELECT 1 FROM face_suggestion_reviews r
                                      WHERE r.cluster_id=f.cluster_id AND r.person_id=?)""",
                        (owner, FACE_VERSION, person_id))
        if not references or not eligible:
            return []

        best = (unit_rows([row["embedding"] for row in eligible]) @ unit_rows(references).T).max(axis=1)
        candidates = {}
        for row, similarity in zip(eligible, best.tolist()):
            if similarity < .35:
                continue
            current = candidates.get(row["cluster_id"])
            if current is None or similarity > current["similarity"]:
                candidates[row["cluster_id"]] = {
                    "cluster_id": row["cluster_id"], "face_id": row["face_id"],
                    "taken_at_local": row["taken_at_local"], "similarity": similarity, "source": "visual_match",
                }
        return sorted(candidates.values(), key=lambda item: (-item["similarity"], item["cluster_id"]))[:SUGGESTIONS_PAGE]

    def suggestion_state(db, person_id, cluster_id):
        state = {
            "mapping": rows(db, "SELECT * FROM cluster_person WHERE cluster_id=?", (cluster_id,)),
            "review": rows(db, "SELECT * FROM face_suggestion_reviews WHERE cluster_id=? AND person_id=?",
                           (cluster_id, person_id)),
            "faces": rows(db, "SELECT * FROM faces WHERE cluster_id=? ORDER BY id", (cluster_id,)),
        }
        for table in ("face_labels", "face_label_rejections", "face_overrides"):
            state[table] = rows(db, f"SELECT * FROM {table} WHERE face_id IN "
                               "(SELECT id FROM faces WHERE cluster_id=?) ORDER BY face_id"
                               + (",person_id" if table == "face_label_rejections" else ""), (cluster_id,))
        return state

    @app.post(API + "/people/{person_id}/suggestions/{cluster_id}")
    def review_person_suggestion(person_id: int, cluster_id: int, body: SuggestionReview,
                                      db: DB, owner: Owner):
        with transaction(db):
            person = owned(db, "people", person_id, owner)
            if not person["name"] or person["hidden"]:
                raise HTTPException(404, "Named person not found")
            cluster_owned(db, cluster_id, owner)
            replay = None
            if body.replay_list is not None and body.replay_token is None:
                raise HTTPException(422, "A replay list requires a replay suggestion.")
            if body.replay_token is not None:
                current = current_suggestions(db, owner, person_id, cluster=cluster_id)
                if (not current or current[0]["replay_token"] != body.replay_token
                        or ((body.decision == "yes" or body.preview_face_id is not None)
                            and current[0]["face_id"] != body.preview_face_id)):
                    raise HTTPException(409, "This suggestion or its preview changed. Reopen the dialog before answering.")
                replay = current[0]
            previews = {cluster_id: body.preview_face_id} if body.preview_face_id is not None else {}
            check_previews(db, owner, [cluster_id], previews, suggestion=True)
            mapping = db.execute("SELECT person_id FROM cluster_person WHERE cluster_id=?", (cluster_id,)).fetchone()
            if mapping and mapping["person_id"] != person_id:
                raise HTTPException(409, "Face group is already assigned")
            with_faces = db.execute(
                """SELECT 1 FROM faces f JOIN photos p ON p.id=f.photo_id
                   WHERE f.cluster_id=? AND p.owner_id=? AND p.visibility='active' AND p.thumbs_ready_at IS NOT NULL LIMIT 1""",
                (cluster_id, owner)).fetchone()
            if not with_faces:
                raise HTTPException(404, "Face group not found")
            before = suggestion_state(db, person_id, cluster_id)
            db.execute(
                """INSERT INTO face_suggestion_reviews(cluster_id,person_id,decision,reviewed_at)
                   VALUES (?,?,?,?) ON CONFLICT(cluster_id,person_id) DO UPDATE SET
                   decision=excluded.decision,reviewed_at=excluded.reviewed_at""",
                (cluster_id, person_id, body.decision, utcnow()))
            if body.decision == "yes":
                if not mapping:
                    db.execute("INSERT INTO cluster_person VALUES (?,?)", (cluster_id, person_id))
                members = cluster_label_members(person_id, [cluster_id])
                labeled_at = label_faces(db, person_id, *members)
            reviewed_at = utcnow()
            review_id = db.execute(
                "INSERT INTO face_suggestion_undo(owner_id,person_id,cluster_id,before_state,after_state,created_at) "
                "VALUES (?,?,?,?,?,?)",
                (owner, person_id, cluster_id, json.dumps(before),
                 json.dumps(suggestion_state(db, person_id, cluster_id)), reviewed_at)).lastrowid
            if body.decision == "yes":
                record_label_batch(db, person_id, *members, labeled_at, "confirm_suggestion", review_id, previews.values())
            if replay is not None and face_feedback_enabled(db):
                db.execute("""INSERT INTO group_replay_answers
                    (review_id,face_id,decision,version,score,replay_token,reported_list,preview_attested,reviewed_at)
                    VALUES (?,?,?,?,?,?,?,?,?)""",
                    (review_id, replay["face_id"], body.decision, REPLAY_VERSION, replay["similarity"], body.replay_token,
                     body.replay_list, int(body.preview_face_id is not None), reviewed_at))
        return {"decision": body.decision, "review_id": review_id}

    @app.post(API + "/people/{person_id}/suggestions/{cluster_id}/undo")
    def undo_person_suggestion(person_id: int, cluster_id: int, body: SuggestionUndo,
                                     db: DB, owner: Owner):
        with transaction(db):
            owned(db, "people", person_id, owner)
            cluster_owned(db, cluster_id, owner)
            review = db.execute(
                "SELECT * FROM face_suggestion_undo WHERE id=? AND owner_id=? AND person_id=? AND cluster_id=?",
                (body.review_id, owner, person_id, cluster_id)).fetchone()
            if review is None:
                raise HTTPException(404, "Review not found")
            latest = db.execute(
                "SELECT max(id) FROM face_suggestion_undo WHERE cluster_id=? AND person_id=? AND undone=0",
                (cluster_id, person_id)).fetchone()[0]
            if (review["undone"] or latest != review["id"]
                    or suggestion_state(db, person_id, cluster_id) != json.loads(review["after_state"])):
                raise HTTPException(409, "Face group changed since this choice. Refresh before reviewing it again.")
            before = json.loads(review["before_state"])
            db.execute("DELETE FROM face_suggestion_reviews WHERE cluster_id=? AND person_id=?",
                       (cluster_id, person_id))
            db.execute("DELETE FROM cluster_person WHERE cluster_id=?", (cluster_id,))
            for table, key in (("cluster_person", "mapping"), ("face_suggestion_reviews", "review"),
                               ("face_labels", "face_labels"), ("face_label_rejections", "face_label_rejections")):
                records = before[key]
                if table in ("face_labels", "face_label_rejections"):
                    db.execute(f"DELETE FROM {table} WHERE face_id IN (SELECT id FROM faces WHERE cluster_id=?)",
                               (cluster_id,))
                if records:
                    columns = ",".join(records[0])
                    db.executemany(f"INSERT INTO {table}({columns}) VALUES ({marks(records[0])})",
                                   [tuple(record.values()) for record in records])
            db.execute("UPDATE face_suggestion_undo SET undone=1,undone_at=? WHERE id=?", (utcnow(), review["id"]))
        return {"undone": True}

    @app.post(API + "/people/clusters/{cluster_id}", status_code=201)
    def name_cluster(cluster_id: int, body: ClusterName, db: DB, owner: Owner):
        with transaction(db):
            cluster_owned(db, cluster_id, owner)
            check_previews(db, owner, [cluster_id, *body.cluster_ids], body.preview_faces)
            confirmed = [cluster_id] if unowned_cluster(db, cluster_id) else []
            person_id = cluster_person(db, cluster_id, owner)
            for cluster in unique_ids(body.cluster_ids):
                cluster_owned(db, cluster, owner)
                if unowned_cluster(db, cluster):
                    confirmed.append(cluster)
                db.execute("INSERT INTO cluster_person VALUES (?,?) ON CONFLICT(cluster_id) DO UPDATE SET person_id=excluded.person_id", (cluster, person_id))
            db.execute("UPDATE people SET name=?,hidden=0 WHERE id=?", (body.name.strip(), person_id))
            if confirmed:
                label_faces(db, person_id, *cluster_label_members(person_id, confirmed), batch_action="name_clusters",
                            preview_ids=body.preview_faces.values())
        return {"id": person_id}

    @app.post(API + "/people/clusters/{cluster_id}/unknown")
    def mark_cluster_unknown(cluster_id: int, db: DB, owner: Owner):
        with transaction(db):
            person_id = cluster_person(db, cluster_id, owner)
            db.execute("UPDATE people SET hidden=1 WHERE id=?", (person_id,))
        return {"id": person_id}

    @app.patch(API + "/people/{person_id}")
    def update_person(person_id: int, body: PersonUpdate, db: DB, owner: Owner):
        if not body.model_fields_set:
            raise HTTPException(422, "At least one person field is required")
        with transaction(db):
            person = owned(db, "people", person_id, owner)
            name = (body.name.strip() if body.name else None) if "name" in body.model_fields_set else person["name"]
            hidden = int(body.hidden) if "hidden" in body.model_fields_set else person["hidden"]
            db.execute("UPDATE people SET name=?,hidden=? WHERE id=?", (name, hidden, person_id))
        return {"id": person_id}

    @app.post(API + "/people/{person_id}/merge")
    def merge_person(person_id: int, body: Merge, db: DB, owner: Owner):
        with transaction(db):
            owned(db, "people", person_id, owner)
            check_previews(db, owner, body.cluster_ids, body.preview_faces)
            for source in unique_ids(body.person_ids):
                owned(db, "people", source, owner)
                if source == person_id:
                    continue
                db.execute("UPDATE cluster_person SET person_id=? WHERE person_id=?", (person_id, source))
                db.execute("UPDATE face_overrides SET person_id=? WHERE person_id=?", (person_id, source))
                db.execute("UPDATE face_labels SET person_id=? WHERE person_id=?", (person_id, source))
                db.execute("INSERT INTO photo_people SELECT photo_id,?,? "
                           "FROM photo_people WHERE person_id=? AND true "
                           "ON CONFLICT(photo_id,person_id) DO UPDATE SET added_at=excluded.added_at",
                           (person_id, utcnow(), source))
                db.execute("DELETE FROM photo_people WHERE person_id=?", (source,))
                db.execute("INSERT OR IGNORE INTO face_label_rejections SELECT face_id,?,rejected_at "
                           "FROM face_label_rejections WHERE person_id=?", (person_id, source))
                db.execute("DELETE FROM face_label_rejections WHERE person_id=?", (source,))
                db.execute("DELETE FROM people WHERE id=?", (source,))
            confirmed = []
            for cluster in unique_ids(body.cluster_ids):
                cluster_owned(db, cluster, owner)
                if unowned_cluster(db, cluster):
                    confirmed.append(cluster)
                db.execute("INSERT INTO cluster_person VALUES (?,?) ON CONFLICT(cluster_id) DO UPDATE SET person_id=excluded.person_id", (cluster, person_id))
            if confirmed:
                label_faces(db, person_id, *cluster_label_members(person_id, confirmed), batch_action="merge_clusters",
                            preview_ids=body.preview_faces.values())
            db.execute("DELETE FROM face_label_rejections WHERE person_id=? AND face_id IN "
                       "(SELECT face_id FROM face_labels WHERE person_id=?)", (person_id, person_id))
        return {"id": person_id}

    @app.post(API + "/people/split", status_code=201)
    def split_person(body: Split, db: DB, owner: Owner):
        ids = unique_ids(body.face_ids)
        with transaction(db):
            faces = rows(db, f"SELECT f.id,f.photo_id FROM faces f JOIN photos p ON p.id=f.photo_id WHERE p.owner_id=? AND f.id IN ({marks(ids)})", [owner, *ids])
            if len(faces) != len(ids):
                raise HTTPException(404, "Face not found")
            if body.photo_face_token and len({f["photo_id"] for f in faces}) != 1:
                raise HTTPException(422, "Only faces from one photo can confirm other names.")
            confirmation = confirm_photo_context(db, owner, faces[0]["photo_id"], ids, body.photo_face_token)
            if confirmation.get("photo_context_changed"):
                raise HTTPException(409, "Faces on this photo changed. Reopen it before splitting the selection.")
            person_id = db.execute("INSERT INTO people(owner_id,name,cover_face_id,created_at) VALUES (?,?,?,?)", (owner, body.name, ids[0], utcnow())).lastrowid
            db.executemany("INSERT INTO face_overrides VALUES (?,?) ON CONFLICT(face_id) DO UPDATE SET person_id=excluded.person_id", [(face, person_id) for face in ids])
            label_faces(db, person_id, f"SELECT id AS face_id FROM faces WHERE id IN ({marks(ids)})", ids,
                        batch_action="select_faces")
        return {"id": person_id, **confirmation}

    @app.get(API + "/albums")
    def albums(db: DB, owner: Owner):
        return {"items": rows(db, "SELECT a.*,count(p.id) AS photo_count,coalesce("
                             "(SELECT pc.id FROM photos pc WHERE pc.id=a.cover_photo_id AND pc.owner_id=a.owner_id AND pc.visibility='active' AND pc.thumbs_ready_at IS NOT NULL),min(p.id)) AS resolved_cover_id "
                             "FROM albums a LEFT JOIN album_photos ap ON ap.album_id=a.id "
                             "LEFT JOIN photos p ON p.id=ap.photo_id AND p.owner_id=a.owner_id AND p.visibility='active' AND p.thumbs_ready_at IS NOT NULL "
                             "WHERE a.owner_id=? GROUP BY a.id ORDER BY a.created_at DESC,a.id DESC", (owner,))}

    @app.post(API + "/albums", status_code=201)
    def create_album(body: Name, db: DB, owner: Owner):
        with transaction(db):
            item_id = db.execute("INSERT INTO albums(owner_id,name,created_at) VALUES (?,?,?)", (owner, body.name.strip(), utcnow())).lastrowid
        return {"id": item_id, "name": body.name.strip()}

    @app.patch(API + "/albums/{album_id}")
    def rename_album(album_id: int, body: Name, db: DB, owner: Owner):
        with transaction(db):
            owned(db, "albums", album_id, owner)
            db.execute("UPDATE albums SET name=? WHERE id=?", (body.name.strip(), album_id))
        return {"id": album_id}

    @app.delete(API + "/albums/{album_id}", status_code=204)
    def delete_album(album_id: int, db: DB, owner: Owner):
        with transaction(db):
            owned(db, "albums", album_id, owner)
            db.execute("DELETE FROM album_photos WHERE album_id=?", (album_id,))
            db.execute("DELETE FROM albums WHERE id=?", (album_id,))
        return Response(status_code=204)

    @app.post(API + "/albums/{album_id}/photos")
    def add_album_photos(album_id: int, body: IDs, db: DB, owner: Owner):
        with transaction(db):
            owned(db, "albums", album_id, owner)
            owned_photos(db, body.photo_ids, owner)
            append_album_photos(db, album_id, unique_ids(body.photo_ids))
        return {"id": album_id}

    def append_album_photos(db, album_id, ids):
        position = db.execute("SELECT coalesce(max(position),-1)+1 FROM album_photos WHERE album_id=?", (album_id,)).fetchone()[0]
        before = position
        for pid in ids:
            position += db.execute("INSERT INTO album_photos VALUES (?,?,?) ON CONFLICT(album_id,photo_id) DO NOTHING",
                                   (album_id, pid, position)).rowcount
        return position - before

    @app.post(API + "/albums/save-selection")
    def save_album_selection(body: AlbumSelection, db: DB, owner: Owner):
        ids = unique_ids(body.photo_ids)
        name = body.name
        with transaction(db):
            count = db.execute(f"SELECT count(*) FROM photos WHERE owner_id=? AND visibility='active' "
                               f"AND thumbs_ready_at IS NOT NULL AND id IN ({marks(ids)})", (owner, *ids)).fetchone()[0]
            if count != len(ids):
                raise HTTPException(409, "Some photos are no longer available. No photos were added.")
            matches = db.execute("SELECT id FROM albums WHERE owner_id=? AND name=? LIMIT 2", (owner, name)).fetchall()
            if len(matches) > 1:
                raise HTTPException(409, "More than one album has that name. Choose a unique album name.")
            if matches:
                album_id = matches[0][0]
            elif body.create_if_missing:
                album_id = db.execute("INSERT INTO albums(owner_id,name,created_at) VALUES (?,?,?)", (owner, name, utcnow())).lastrowid
            else:
                raise HTTPException(409, "No album has that name now. Choose another destination.")
            added = append_album_photos(db, album_id, ids)
        return {"id": album_id, "name": name, "added": added, "already_present": len(ids) - added}

    @app.delete(API + "/albums/{album_id}/photos")
    def remove_album_photos(album_id: int, body: IDs, db: DB, owner: Owner):
        with transaction(db):
            owned(db, "albums", album_id, owner)
            owned_photos(db, body.photo_ids, owner)
            db.executemany("DELETE FROM album_photos WHERE album_id=? AND photo_id=?", [(album_id, p) for p in body.photo_ids])
            db.execute("UPDATE albums SET cover_photo_id=NULL WHERE id=? AND cover_photo_id NOT IN "
                       "(SELECT photo_id FROM album_photos WHERE album_id=?)", (album_id, album_id))
        return {"id": album_id}

    @app.put(API + "/albums/{album_id}/order")
    def order_album(album_id: int, body: IDs, db: DB, owner: Owner):
        with transaction(db):
            owned(db, "albums", album_id, owner)
            ids = unique_ids(body.photo_ids)
            existing = {r[0] for r in db.execute("SELECT ap.photo_id FROM album_photos ap JOIN photos p ON p.id=ap.photo_id WHERE ap.album_id=? AND p.owner_id=?", (album_id, owner))}
            if set(ids) != existing or len(ids) != len(body.photo_ids):
                raise HTTPException(422, "Order must contain each album photo exactly once")
            db.executemany("UPDATE album_photos SET position=? WHERE album_id=? AND photo_id=?", [(pos, album_id, pid) for pos, pid in enumerate(ids)])
        return {"id": album_id}

    @app.post(API + "/albums/{album_id}/move")
    def move_album_photos(album_id: int, body: AlbumMove, db: DB, owner: Owner):
        with transaction(db):
            owned(db, "albums", album_id, owner)
            members = rows(db,
                "SELECT ap.photo_id,ap.position FROM album_photos ap JOIN photos p ON p.id=ap.photo_id "
                "WHERE ap.album_id=? AND p.owner_id=? ORDER BY ap.position,p.id", (album_id, owner))
            ids = [member["photo_id"] for member in members]
            slots = [member["position"] for member in members]
            original_positions = {member["photo_id"]: member["position"] for member in members}
            selected = set(body.photo_ids)
            if not selected.issubset(set(ids)):
                raise HTTPException(422, "Each selected photo must belong to this album")
            indexes = [index for index, photo_id in enumerate(ids) if photo_id in selected]
            direction = -1 if body.direction == "earlier" else 1
            for index in indexes if direction < 0 else reversed(indexes):
                neighbor = index + direction
                if 0 <= neighbor < len(ids) and ids[neighbor] not in selected:
                    ids[index], ids[neighbor] = ids[neighbor], ids[index]
            db.executemany("UPDATE album_photos SET position=? WHERE album_id=? AND photo_id=?",
                           [(slots[index], album_id, photo_id) for index, photo_id in enumerate(ids)
                            if original_positions[photo_id] != slots[index]])
        return {"id": album_id}

    @app.get(API + "/sources")
    def sources(db: DB, owner: Owner):
        return {"items": rows(db, "SELECT * FROM sources WHERE owner_id=? ORDER BY added_at,id", (owner,))}

    @app.post(API + "/sources", status_code=201)
    def add_source(body: Source, db: DB, owner: Owner):
        with transaction(db):
            source_id = db.execute("INSERT INTO sources(owner_id,kind,drive_id,folder_item_id,path,added_at) VALUES (?,'onedrive',?,?,?,?)",
                                   (owner, body.drive_id, body.folder_item_id, body.path, utcnow())).lastrowid
        return {"id": source_id}

    @app.patch(API + "/sources/{source_id}")
    def update_source(source_id: int, body: SourceUpdate, db: DB, owner: Owner):
        with transaction(db):
            owned(db, "sources", source_id, owner)
            db.execute("UPDATE sources SET enabled=? WHERE id=?", (int(body.enabled), source_id))
        return {"id": source_id}

    @app.get(API + "/folders")
    async def folders(request: Request, owner: Owner, parent: str = "root", drive_id: str | None = None,
                      parent_path: str | None = None, shared: bool = False):
        if shared:
            return await sync_request(request, "GET", "/internal/folders", params={"shared": "true"})
        params = {"parent": parent}
        if drive_id:
            params["drive_id"] = drive_id
        if parent_path is not None:
            params["parent_path"] = parent_path
        return await sync_request(request, "GET", "/internal/folders", params=params)

    @app.get(API + "/shared-folder")
    async def shared_folder(request: Request, owner: Owner, url: str = Query(min_length=1, max_length=4096)):
        return await sync_request(request, "GET", "/internal/shared-folder", params={"url": url})

    @app.post(API + "/sync", status_code=202)
    async def sync_now(request: Request, owner: Owner):
        return await sync_request(request, "POST", "/internal/sync")

    @app.post(API + "/auth/device-code")
    async def device_code(request: Request, owner: Owner):
        return await sync_request(request, "POST", "/internal/auth/device-code")

    @app.get(API + "/settings")
    def get_settings(db: DB, owner: Owner):
        values = settings_values(db)
        values.setdefault("onedrive.client_id", "")
        return {"values": values, "client_id_env_override": bool(os.environ.get("PHOTOHOST_CLIENT_ID")),
                "client_id_locked": client_id_locked(db, owner)}

    @app.put(API + "/settings")
    def put_settings(body: Settings, db: DB, owner: Owner):
        rules = {
            "sync.poll_minutes": (1, 1440), "junk.grace_days": (1, 3650),
            "junk.auto_threshold": (0, 1), "junk.triage_threshold": (0, 1),
            "limits.download_concurrency": (1, 16), "limits.download_mbps": (0.1, 1000),
            "limits.gpu_vram_gb": (0.1, 128), "limits.gpu_duty_cycle": (0, 1),
            "limits.yield_gpu_util": (0, 1), "limits.yield_cpu_load": (0, 1),
        }
        with transaction(db):
            values = settings_values(db)
            for key, value in body.values.items():
                if key in rules:
                    low, high = rules[key]
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
                        raise HTTPException(422, f"{key} must be between {low} and {high}")
                    if key in ("sync.poll_minutes", "junk.grace_days", "limits.download_concurrency") and int(value) != value:
                        raise HTTPException(422, f"{key} must be a whole number")
                elif key in ("feedback.face_v1", "feedback.face_check_v1", "feedback.face_check_targeted_v1",
                             "review.group_replay_v1"):
                    if not isinstance(value, bool):
                        raise HTTPException(422, f"{key} must be a boolean")
                elif key == "onedrive.client_id":
                    if not isinstance(value, str) or value and not re.fullmatch(r"[a-fA-F0-9-]{36}", value):
                        raise HTTPException(422, "Client ID must be an Entra application UUID")
                    if value != values.get("onedrive.client_id", "") and client_id_locked(db, owner):
                        raise HTTPException(409, "Client ID cannot change while a OneDrive account is signed in")
                elif key == "limits.full_speed_hours":
                    if value is not None and not (
                        isinstance(value, list) and len(value) == 2 and
                        all(isinstance(hour, int) and not isinstance(hour, bool) and 0 <= hour <= 23 for hour in value)
                    ):
                        raise HTTPException(422, "Full-speed hours must be null or [start_hour, end_hour]")
                else:
                    raise HTTPException(422, f"Unknown setting: {key}")
                values[key] = value
            if values["junk.triage_threshold"] > values["junk.auto_threshold"]:
                raise HTTPException(422, "Triage threshold cannot exceed automatic junk threshold")
            db.executemany("INSERT INTO settings(key,value,updated_at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                           [(k, json.dumps(v), utcnow()) for k, v in body.values.items()])
        return {"values": values}

    @app.get(API + "/status")
    def status(db: DB, owner: Owner):
        counts = dict(db.execute("SELECT count(*) AS total,sum(visibility='active') AS active,sum(visibility<>'active') AS junk,"
                                 "sum(original_state='purged') AS purged,sum(original_state='unrecoverable') AS unrecoverable,"
                                 "sum(visibility='active' AND original_state='purged') AS restore_pending "
                                 "FROM photos WHERE owner_id=?", (owner,)).fetchone())
        face_version = current_faces_stage_version()
        queue = []
        for stage in STAGES:
            version = face_version if stage == "faces" else None
            queue.append(dict(db.execute("SELECT ? AS stage,count(*) AS total,"
                "coalesce(sum(sr.status='done'),0) AS done,coalesce(sum(sr.status='running'),0) AS running,"
                "coalesce(sum(sr.status='failed'),0) AS failed,coalesce(sum(sr.status='skipped'),0) AS skipped,"
                "coalesce(sum(sr.status IS NULL),0) AS pending FROM photos p LEFT JOIN stage_runs sr "
                "ON sr.photo_id=p.id AND sr.stage=? AND (? IS NULL OR sr.version=?) "
                "WHERE p.owner_id=?", (stage, stage, version, version, owner)).fetchone()))
        return {
            "counts": {k: v or 0 for k, v in counts.items()},
            "services": rows(db, "SELECT * FROM service_status ORDER BY service"),
            "auth": dict(db.execute("SELECT * FROM auth_state WHERE owner_id=?", (owner,)).fetchone() or {"state": "signed_out"}),
            "queue": queue,
            "errors": rows(db, "SELECT sr.*,p.sha256 FROM stage_runs sr JOIN photos p ON p.id=sr.photo_id "
                           "WHERE p.owner_id=? AND sr.status='failed' AND (sr.stage<>'faces' OR sr.version=?) "
                           "ORDER BY sr.updated_at DESC LIMIT 50", (owner, face_version)),
            "sources": rows(db, "SELECT * FROM sources WHERE owner_id=?", (owner,)),
            "thresholds": {k: v for k, v in settings_values(db).items() if k.startswith("junk.")},
            "backup": app.state.backup,
            "heartbeat_error": app.state.heartbeat_error,
        }

    @app.get(PREFIX + "/media/thumb/{sha256}/{size}")
    def thumbnail_by_hash(sha256: str, size: Literal["256", "1600"], db: DB, owner: Owner, request: Request):
        photo = db.execute("SELECT id FROM photos WHERE sha256=? AND owner_id=?", (sha256, owner)).fetchone()
        if photo is None:
            raise HTTPException(404, "Not found")
        response = media(photo["id"], size, db, owner, request)
        if response.headers.get("Cache-Control") != "no-store":
            response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
        return response

    @app.get(PREFIX + "/media/original/{sha256}")
    def original_by_hash(sha256: str, db: DB, owner: Owner, request: Request):
        photo = db.execute("SELECT id FROM photos WHERE sha256=? AND owner_id=?", (sha256, owner)).fetchone()
        if photo is None:
            raise HTTPException(404, "Not found")
        return media(photo["id"], "original", db, owner, request)

    @app.get(PREFIX + "/media/face/{face_id}", response_class=Response,
             responses={200: {"content": {"image/webp": {}, "image/svg+xml": {}}}})
    def face_by_id(face_id: int, db: DB, owner: Owner, require_ready: bool = False):
        face = db.execute(
            "SELECT f.x,f.y,f.w,f.h,p.sha256 FROM faces f JOIN photos p ON p.id=f.photo_id "
            "WHERE f.id=? AND p.owner_id=?", (face_id, owner)).fetchone()
        if face is None:
            raise HTTPException(404, "Not found")
        try:
            path = thumbnail_path(face["sha256"], 1600, app.state.store_root)
        except ValueError as exc:
            raise HTTPException(404, "Invalid stored media identity") from exc
        if not path.is_file():
            if require_ready:
                raise HTTPException(409, "Face preview is not ready")
            return pending_preview()
        try:
            content = face_preview(path, tuple(face[key] for key in ("x", "y", "w", "h")))
        except (OSError, ValueError) as exc:
            LOG.exception("Face preview failed for face %s", face_id)
            raise HTTPException(503, "Face preview could not be generated") from exc
        return Response(content, media_type="image/webp", headers={"Cache-Control": "private, max-age=86400"})

    @app.get(PREFIX + "/media/{photo_id}/{size}")
    def media(photo_id: int, size: Literal["256", "1600", "original"], db: DB, owner: Owner, request: Request):
        photo = owned(db, "photos", photo_id, owner)
        try:
            path = (original_path(photo["sha256"], photo["ext"], app.state.store_root) if size == "original"
                    else thumbnail_path(photo["sha256"], int(size), app.state.store_root))
        except ValueError as exc:
            raise HTTPException(404, "Invalid stored media identity") from exc
        if size == "original" and photo["original_state"] != "present":
            raise HTTPException(410, {"message": "Original unavailable", "state": photo["original_state"], "restore_available": photo["original_state"] == "purged"})
        if not path.is_file():
            if size == "original":
                raise HTTPException(404, "Original file is missing")
            return pending_preview()
        if size == "original":
            # The bytes behind a content hash never change, but availability does (purge/restore), so
            # browsers may keep a copy yet must revalidate each use: a repeat view costs one round trip
            # instead of the whole original (and skips the HEIC transcode).
            etag = f'{"W/" if photo["ext"] == "heic" else ""}"original-{photo["sha256"]}"'
            cached = {tag.strip().removeprefix("W/") for tag in request.headers.get("if-none-match", "").split(",")}
            if etag.removeprefix("W/") in cached or "*" in cached:
                return Response(status_code=304, headers={**ORIGINAL_CACHE, "ETag": etag})
        if size == "original" and photo["ext"] == "heic":
            try:
                from PIL import Image, ImageOps
                import pillow_heif
                pillow_heif.register_heif_opener()
                with Image.open(path, formats=("HEIF", "JPEG", "PNG", "WEBP")) as image:
                    result = io.BytesIO()
                    ImageOps.exif_transpose(image).convert("RGB").save(result, format="JPEG", quality=92)
            except (ImportError, OSError, ValueError) as exc:
                raise HTTPException(503, "This HEIC original could not be decoded. Check the HEIC codec installation and file integrity.") from exc
            return Response(result.getvalue(), media_type="image/jpeg", headers={**ORIGINAL_CACHE, "ETag": etag})
        # Original URLs are stable across purge/restore; never mark originals immutable.
        headers = {**ORIGINAL_CACHE, "ETag": etag} if size == "original" else {"Cache-Control": "private, max-age=86400"}
        return FileResponse(path, media_type={"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(photo["ext"]) if size == "original" else "image/webp", headers=headers)

    @app.get(PREFIX, include_in_schema=False)
    def redirect():
        return RedirectResponse(PREFIX + "/", status_code=308)

    dist = Path(frontend) if frontend else FRONTEND
    build_cache = {}

    def frontend_build():
        index = dist / "index.html"
        try:
            stamp = index.stat().st_mtime_ns
        except OSError:
            return None
        if build_cache.get("stamp") != stamp:
            build_cache.update(stamp=stamp, build=hashlib.sha256(index.read_bytes()).hexdigest()[:12])
        return build_cache["build"]

    if (dist / "assets").is_dir():
        assets = HashedAssets(directory=dist / "assets")
        if slot:
            # An HTML response sent just before cutover can request its hashed JS just after it.
            assets.all_directories.extend(routing / name / "assets" for name in ("api", "api-green"))
        app.mount(PREFIX + "/assets", assets, name="frontend-assets")

    @app.get(PREFIX + "/", include_in_schema=False)
    @app.get(PREFIX + "/{path:path}", include_in_schema=False)
    def spa(path: str = ""):
        if path.startswith(("api/", "media/", "assets/")) or path in ("api", "media", "assets"):
            raise HTTPException(404, "Not found")
        index = dist / "index.html"
        if not index.is_file():
            return Response("Frontend is not built. Run npm ci && npm run build in api/frontend.", status_code=503, headers=NO_CACHE)
        return FileResponse(index, headers=NO_CACHE)

    return app


app = create_app()
