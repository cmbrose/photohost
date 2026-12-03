import json
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import httpx

from contracts import connect, original_path, transaction, utcnow
from contracts.store import StorageUnavailable, data_root, require_originals_marker

from .auth import AuthenticationRequired
from .graph import DeltaExpired
from .storage import MAX_ORIGINAL_BYTES, BandwidthLimiter, Store

log = logging.getLogger(__name__)
MASS_MISSING_MIN = 100
EXTENSIONS = {"jpg": "jpg", "jpeg": "jpg", "heic": "heic", "heif": "heic",
              "png": "png", "webp": "webp"}


def image_extension(item):
    return EXTENSIONS.get(item.get("name", "").rsplit(".", 1)[-1].lower())


def too_large(item):
    size = item.get("size")
    return isinstance(size, int) and size > MAX_ORIGINAL_BYTES


def full_speed_now(window, now):
    if not window:
        return False
    try:
        if isinstance(window, str):
            start, end = window.split("-", 1)
        elif isinstance(window, dict):
            start, end = window["start"], window["end"]
        else:
            start, end = window
        start, end = int(start), int(end)
        if not (0 <= start <= 23 and 0 <= end <= 23):
            return False
        if start == end:
            return True
        return start <= now.hour < end if start < end else now.hour >= start or now.hour < end
    except (ValueError, KeyError, TypeError):
        return False


PURGE_PHOTO_SQL = """UPDATE photos SET original_state='purged',purged_at=?
    WHERE id=? AND id IN (SELECT photo_id FROM v_purge_due WHERE photo_id=?)"""


class SyncService:
    def __init__(self, source, *, root=None, db_path=None, auth=None, clock=utcnow,
                 local_clock=datetime.now):
        self.root = Path(root) if root is not None else data_root()
        self.db_path = db_path or self.root / "db" / "photos.sqlite"
        self.source, self.auth, self.clock = source, auth, clock
        self.local_clock = local_clock
        self.store = Store(self.root)
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.settings = {}
        self.recovered = False

    def heartbeat(self, db, state="running", **detail):
        with transaction(db):
            db.execute(
                """INSERT INTO service_status VALUES('sync',?,?,?)
                ON CONFLICT(service) DO UPDATE SET heartbeat_at=excluded.heartbeat_at,
                state=excluded.state,detail=excluded.detail""",
                (self.clock(), state, json.dumps(detail)),
            )

    def _settings(self, db):
        self.settings = {r["key"]: json.loads(r["value"])
                         for r in db.execute("SELECT key,value FROM settings")}
        full_speed = full_speed_now(self.settings.get("limits.full_speed_hours"), self.local_clock())
        self.store.limiter = BandwidthLimiter(
            0 if full_speed else self.settings.get("limits.download_mbps", 20))

    def recover(self, db):
        self.store.cleanup_staging()
        # Purge commits before unlink: complete interrupted deletions on startup.
        for photo in db.execute("SELECT * FROM photos WHERE original_state <> 'present'").fetchall():
            self._unlink_if_unused(db, photo)
        missing = [photo["id"] for photo in db.execute("SELECT * FROM photos WHERE original_state = 'present'").fetchall()
                   if not original_path(photo["sha256"], photo["ext"], self.root).exists()]
        present = db.execute("SELECT count(*) FROM photos WHERE original_state = 'present'").fetchone()[0]
        # A mass of missing files means the storage is detached or damaged, not that people deleted them.
        if (len(missing) > MASS_MISSING_MIN and len(missing) * 20 > present
                and os.environ.get("PHOTOHOST_ALLOW_MASS_PURGE") != "1"):
            message = (f"{len(missing)} of {present} present originals are missing; refusing to mark them purged. "
                       "Check that the originals storage is mounted, or set PHOTOHOST_ALLOW_MASS_PURGE=1 once to accept the loss.")
            log.error(message)
            raise StorageUnavailable(message)
        for photo_id in missing:
            with transaction(db):
                db.execute("UPDATE photos SET original_state='purged',purged_at=? WHERE id=?",
                           (self.clock(), photo_id))
        # A crash after install but before the insert may leave an unreferenced blob.
        for path in (self.root / "originals").glob("*/*/*.*"):
            digest, ext = path.stem, path.suffix[1:]
            if len(digest) != 64 or ext not in EXTENSIONS.values():
                continue
            if not db.execute("SELECT 1 FROM photos WHERE sha256=? AND ext=? LIMIT 1",
                              (digest, ext)).fetchone():
                path.unlink(missing_ok=True)
        self.recovered = True

    def _unlink_if_unused(self, db, photo):
        used = db.execute(
            "SELECT 1 FROM photos WHERE sha256=? AND ext=? AND original_state='present' LIMIT 1",
            (photo["sha256"], photo["ext"]),
        ).fetchone()
        if not used:
            original_path(photo["sha256"], photo["ext"], self.root).unlink(missing_ok=True)

    def _existing(self, db, item):
        return db.execute("SELECT * FROM source_items WHERE drive_item_id=?", (item["id"],)).fetchone()

    def _needs_download(self, db, item):
        if ("deleted" in item or "folder" in item or "video" in item
                or item.get("file", {}).get("mimeType", "").startswith("video/")
                or not image_extension(item) or too_large(item) or item.get("size") == 0):
            return False
        previous = self._existing(db, item)
        if previous is None or previous["photo_id"] is None:
            return True
        # cTag changes only when bytes change; eTag also changes for renames.
        tag = item.get("cTag")
        if tag is not None:
            return tag != previous["ctag"]
        return item.get("eTag") != previous["etag"] or previous["remote_deleted"]

    def _record(self, db, source, item, downloaded=None):
        previous = self._existing(db, item)
        if "deleted" in item:
            with transaction(db):
                db.execute(
                    """INSERT INTO source_items(source_id,drive_item_id,path,name,remote_deleted,first_seen_at)
                    VALUES(?,?,?,'',1,?) ON CONFLICT(drive_item_id) DO UPDATE SET remote_deleted=1""",
                    (source["id"], item["id"], source["path"], self.clock()),
                )
            return
        ext = image_extension(item)
        reason = ("folder" if "folder" in item else
                  "video" if "video" in item or item.get("file", {}).get("mimeType", "").startswith("video/")
                  else "unsupported_type" if ext is None else "too_large" if too_large(item)
                  else "empty_file" if item.get("size") == 0 else None)
        if reason == "empty_file":
            log.warning("Source %s skipping empty OneDrive file %s", source["id"], item["id"])
        photo_id = previous["photo_id"] if previous else None
        is_live = previous["is_live"] if previous else None
        if downloaded:
            temporary, digest, size = downloaded
            known = db.execute("SELECT * FROM photos WHERE owner_id=? AND sha256=?",
                               (source["owner_id"], digest)).fetchone()
            if known and known["original_state"] != "present":
                temporary.unlink(missing_ok=True)
            else:
                self.store.install(temporary, digest, known["ext"] if known else ext)
            is_live = int(ext == "heic" and size < item.get("size", size))
            with transaction(db):
                if known:
                    photo_id = known["id"]
                else:
                    photo_id = db.execute(
                        """INSERT INTO photos(owner_id,sha256,ext,bytes,ingested_at)
                        VALUES(?,?,?,?,?)""",
                        (source["owner_id"], digest, ext, size, self.clock()),
                    ).lastrowid
        ref = item.get("parentReference", {})
        path = ref.get("path", source["path"]).split(":", 1)[-1].rstrip("/") + "/" + item.get("name", "")
        with transaction(db):
            db.execute(
                """INSERT INTO source_items(source_id,drive_item_id,path,name,etag,ctag,
                reported_size,remote_created_at,remote_modified_at,remote_taken_at,is_live,
                remote_deleted,skipped_reason,photo_id,first_seen_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,0,?,?,?)
                ON CONFLICT(drive_item_id) DO UPDATE SET
                path=excluded.path,name=excluded.name,etag=excluded.etag,ctag=excluded.ctag,
                reported_size=excluded.reported_size,remote_created_at=excluded.remote_created_at,
                remote_modified_at=excluded.remote_modified_at,remote_taken_at=excluded.remote_taken_at,
                is_live=excluded.is_live,remote_deleted=0,skipped_reason=excluded.skipped_reason,
                photo_id=excluded.photo_id""",
                (source["id"], item["id"], path, item.get("name", ""), item.get("eTag"),
                 item.get("cTag"), item.get("size"), item.get("createdDateTime"),
                 item.get("lastModifiedDateTime"), item.get("photo", {}).get("takenDateTime"),
                 is_live, reason, photo_id, self.clock()),
            )

    def sync_source(self, db, source):
        token = source["delta_token"]
        phase = "live" if token and source["phase"] != "backfilling" else "backfilling"
        with transaction(db):
            db.execute("UPDATE sources SET phase=? WHERE id=?", (phase, source["id"]))
        reset = False
        while not self.stop.is_set():
            if not db.execute("SELECT enabled FROM sources WHERE id=?", (source["id"],)).fetchone()[0]:
                with transaction(db):
                    db.execute("UPDATE sources SET phase='stopped' WHERE id=?", (source["id"],))
                return
            try:
                items, checkpoint, done = self.source.changes_since(source, token)
            except DeltaExpired:
                if reset:
                    raise
                reset, token, phase = True, None, "backfilling"
                with transaction(db):
                    db.execute("UPDATE sources SET delta_token=NULL,phase='backfilling' WHERE id=?",
                               (source["id"],))
                continue
            concurrency = max(1, min(16, int(self.settings.get("limits.download_concurrency", 2))))
            # Bounded batches avoid queuing a whole backfill or holding all downloads on disk.
            for offset in range(0, len(items), concurrency):
                batch = items[offset:offset + concurrency]
                futures = {}
                with ThreadPoolExecutor(max_workers=concurrency) as executor:
                    for index, item in enumerate(batch):
                        if self._needs_download(db, item):
                            futures[index] = executor.submit(
                                self.store.download, self.source, source["drive_id"], item["id"])
                    try:
                        for index, item in enumerate(batch):
                            self._record(db, source, item,
                                         futures[index].result() if index in futures else None)
                    finally:
                        # A failed item leaves the page checkpoint untouched; replay is idempotent.
                        for future in futures.values():
                            if not future.done():
                                try:
                                    future.result()
                                except Exception:
                                    pass
                            if not future.cancelled() and future.done() and future.exception() is None:
                                future.result()[0].unlink(missing_ok=True)
                self.heartbeat(db, "throttled" if self.store.limiter.rate else "running",
                               source_id=source["id"], phase=phase,
                               download_mbps=self.store.limiter.rate * 8 / 1_000_000)
            with transaction(db):
                db.execute(
                    """UPDATE sources SET delta_token=?,phase=?,items_seen=items_seen+?,
                    last_synced_at=?,consecutive_failures=0,last_error=NULL WHERE id=?""",
                    (checkpoint, "live" if done else phase, len(items), self.clock(), source["id"]),
                )
            token = checkpoint
            if done:
                return

    def purge(self, db):
        # Retry failed unlinks without requiring a process restart.
        for photo in db.execute("SELECT * FROM photos WHERE original_state <> 'present'").fetchall():
            self._unlink_if_unused(db, photo)
        for row in db.execute("SELECT photo_id FROM v_purge_due").fetchall():
            photo = db.execute("SELECT * FROM photos WHERE id=?", (row[0],)).fetchone()
            with transaction(db):
                changed = db.execute(PURGE_PHOTO_SQL, (self.clock(), row[0], row[0])).rowcount
            if changed:
                self._unlink_if_unused(db, photo)

    def _restore_photo(self, db, photo):
        photo_id = photo["id"]
        candidates = db.execute(
            """SELECT i.drive_item_id,s.drive_id FROM source_items i
            JOIN sources s ON s.id=i.source_id WHERE i.photo_id=? AND i.remote_deleted=0""",
            (photo_id,),
        ).fetchall()
        retry = False
        for candidate in candidates:
            temporary = None
            try:
                temporary, digest, _ = self.store.download(
                    self.source, candidate["drive_id"], candidate["drive_item_id"])
                if digest != photo["sha256"]:
                    log.warning("Restore verification failed for photo %s: remote content changed", photo_id)
                    continue
                self.store.install(temporary, digest, photo["ext"])
                with transaction(db):
                    db.execute("UPDATE photos SET original_state='present',purged_at=NULL WHERE id=?",
                               (photo_id,))
                return "restored"
            except httpx.HTTPStatusError as error:
                if error.response.status_code not in (404, 410):
                    retry = True
                    log.warning("Restore of photo %s deferred after HTTP %s",
                                photo_id, error.response.status_code)
                else:
                    log.warning("Restore copy for photo %s is no longer available (HTTP %s)",
                                photo_id, error.response.status_code)
            except (httpx.TransportError, OSError):
                retry = True
                log.warning("Restore of photo %s deferred after a network or local storage failure",
                            photo_id)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        if retry:
            return "failed_restores"
        with transaction(db):
            db.execute("UPDATE photos SET original_state='unrecoverable' WHERE id=?", (photo_id,))
        log.warning("Photo %s is unrecoverable: no unchanged remote copy is available", photo_id)
        return "unrecoverable"

    def restore(self, db):
        result = {"restored": 0, "failed_restores": 0, "unrecoverable": 0}
        for row in db.execute("SELECT photo_id FROM v_restore_due").fetchall():
            photo = db.execute("SELECT * FROM photos WHERE id=?", (row[0],)).fetchone()
            result[self._restore_photo(db, photo)] += 1
        return result

    def rehydrate_originals(self):
        """Operator-only restore with all other writers stopped; never run delta, recovery or purge."""
        require_originals_marker(self.root)
        db = connect("sync", self.db_path)
        result = {"restored": 0, "failed_restores": 0, "unrecoverable": 0,
                  "already_present": 0, "remaining": 0}
        try:
            self._settings(db)
            if self.auth:
                self.auth.token(refresh=True)
            for photo in db.execute(
                    "SELECT * FROM photos WHERE original_state='present' ORDER BY id").fetchall():
                if self.stop.is_set():
                    break
                path = original_path(photo["sha256"], photo["ext"], self.root)
                if path.is_file() and not path.is_symlink() and path.stat().st_size == photo["bytes"]:
                    result["already_present"] += 1
                    continue
                if path.exists() or path.is_symlink():
                    log.error("Rehydration refuses an unexpected local file for photo %s", photo["id"])
                    result["failed_restores"] += 1
                    continue
                require_originals_marker(self.root)
                result[self._restore_photo(db, photo)] += 1
            for photo in db.execute(
                    "SELECT sha256,ext,bytes FROM photos WHERE original_state='present'").fetchall():
                path = original_path(photo["sha256"], photo["ext"], self.root)
                if not path.is_file() or path.is_symlink() or path.stat().st_size != photo["bytes"]:
                    result["remaining"] += 1
            result["unrecoverable_total"] = db.execute(
                "SELECT count(*) FROM photos WHERE original_state='unrecoverable'").fetchone()[0]
            log.info("Original rehydration: %s", json.dumps(result, sort_keys=True))
            return result
        finally:
            db.close()

    def run_once(self):
        db = connect("sync", self.db_path)
        failures = 0
        try:
            self._settings(db)
            self.heartbeat(db)
            try:
                # Checked every cycle: the volume can disappear while the container keeps running.
                require_originals_marker(self.root)
            except StorageUnavailable as error:
                log.error("%s", error)
                raise
            if not self.recovered:
                self.recover(db)
            with transaction(db):
                db.execute("UPDATE sources SET phase='stopped' WHERE enabled=0 AND phase IS NOT 'stopped'")
            self.purge(db)
            if self.auth:
                self.auth.token(refresh=True)
            for source in db.execute("SELECT * FROM sources WHERE enabled=1 ORDER BY id").fetchall():
                try:
                    self.sync_source(db, source)
                except AuthenticationRequired:
                    raise
                except Exception as error:
                    failures += 1
                    # Exception strings from HTTP clients can contain signed download URLs.
                    log.error("Source %s failed (%s)", source["id"], type(error).__name__)
                    with transaction(db):
                        db.execute(
                            """UPDATE sources SET consecutive_failures=consecutive_failures+1,
                            last_error=? WHERE id=?""",
                            ("OneDrive sync failed; see sync service logs", source["id"]),
                        )
            restores = self.restore(db)
            failed = failures or restores["failed_restores"]
            self.heartbeat(db, "error" if failed else "running",
                           failed_sources=failures, **restores)
            return not failed
        except AuthenticationRequired:
            self.heartbeat(db, "paused", reason="OneDrive sign-in required")
            return False
        except Exception:
            self.heartbeat(db, "error", reason="Sync cycle failed; see service logs")
            raise
        finally:
            db.close()

    def request_sync(self):
        self.wake.set()

    def run(self):
        while not self.stop.is_set():
            # Cleared before the cycle so a request made during it triggers another cycle.
            self.wake.clear()
            try:
                self.run_once()
            except Exception as error:
                log.error("Sync cycle failed (%s); retrying next poll", type(error).__name__)
            interval = max(1, float(self.settings.get("sync.poll_minutes", 10)) * 60)
            # Stay observably alive while waiting for the next poll.
            remaining = interval
            while remaining > 0 and not self.stop.is_set():
                delay = min(30, remaining)
                if self.wake.wait(delay) or self.stop.is_set():
                    break
                db = connect("sync", self.db_path)
                try:
                    previous = db.execute("SELECT state,detail FROM service_status WHERE service='sync'").fetchone()
                    self.heartbeat(db, previous["state"], **json.loads(previous["detail"] or "{}"))
                finally:
                    db.close()
                remaining -= delay
