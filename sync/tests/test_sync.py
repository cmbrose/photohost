import hashlib
import json
import os
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from contracts import StorageUnavailable, connect, original_path, transaction, utcnow
from contracts.migrate import migrate
from sync.app import create_app
from sync.auth import Auth, AuthenticationRequired
from sync.graph import GraphSource
from sync.service import PURGE_PHOTO_SQL, SyncService, full_speed_now
from sync.storage import BandwidthLimiter

BASE = "https://graph.microsoft.com/v1.0"
CONTENT = b"fixture-image-bytes"


class Token:
    def __init__(self):
        self.refreshes = []

    def token(self, *, refresh=False):
        self.refreshes.append(refresh)
        return "test-access-token"


def image(item_id="one", name="one.jpg", tag="v1", **extra):
    return {"id": item_id, "name": name, "cTag": tag, "eTag": tag,
            "size": len(CONTENT), "file": {"mimeType": "image/jpeg"}, **extra}


@pytest.fixture
def library(tmp_path):
    root = tmp_path / "library"
    path = root / "db" / "photos.sqlite"
    migrate(path)
    db = connect("migrate", path)
    with transaction(db):
        db.execute(
            """INSERT INTO sources(owner_id,kind,drive_id,folder_item_id,path,added_at)
            VALUES(1,'onedrive','drive','folder','/Pictures',?)""", (utcnow(),))
        db.execute("UPDATE settings SET value='0' WHERE key='limits.download_mbps'")
    yield root, path, db
    db.close()


def service_for(library, handler, **kwargs):
    root, path, _ = library
    graph = GraphSource(Token(), client=httpx.Client(transport=httpx.MockTransport(handler)),
                        sleep=lambda _: None, retries=1)
    return SyncService(graph, root=root, db_path=path, **kwargs)


def test_paged_backfill_overlap_dedupe_incremental_and_remote_tombstone(library):
    _, _, db = library
    requests, downloads = [], []
    deleted = False

    def handler(request):
        requests.append(request)
        assert request.method == "GET"
        if request.url.path.endswith("/content"):
            downloads.append(request.url.path)
            return httpx.Response(200, content=CONTENT)
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json={
                "value": [image("two", "two.png")], "@odata.deltaLink": BASE + "/live"})
        if request.url.path.endswith("/live"):
            return httpx.Response(200, json={
                "value": [{"id": "one", "deleted": {}}] if deleted else [],
                "@odata.deltaLink": BASE + "/live"})
        if "/child/" in request.url.path:
            return httpx.Response(200, json={
                "value": [image()], "@odata.deltaLink": BASE + "/child-live"})
        if request.url.path.endswith("/child-live"):
            return httpx.Response(200, json={"value": [], "@odata.deltaLink": BASE + "/child-live"})
        return httpx.Response(200, json={
            "value": [image()], "@odata.nextLink": BASE + "/page?page=2"})

    service = service_for(library, handler)
    assert service.run_once()
    photo = db.execute("SELECT * FROM photos").fetchone()
    assert db.execute("SELECT count(*) FROM photos").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM source_items").fetchone()[0] == 2
    assert original_path(photo["sha256"], photo["ext"], service.root).read_bytes() == CONTENT
    assert photo["width"] is None and photo["decision"] is None
    source = db.execute("SELECT * FROM sources").fetchone()
    assert source["phase"] == "live" and source["items_seen"] == 2
    assert len(downloads) == 2
    with transaction(db):
        db.execute(
            """INSERT INTO sources(owner_id,kind,drive_id,folder_item_id,path,added_at)
            VALUES(1,'onedrive','drive','child','/Pictures/Child',?)""", (utcnow(),))
    assert service.run_once()
    assert len(downloads) == 2
    deleted = True
    assert service.run_once()
    assert db.execute("SELECT remote_deleted FROM source_items WHERE drive_item_id='one'").fetchone()[0] == 1
    assert db.execute("SELECT original_state FROM photos").fetchone()[0] == "present"
    assert db.execute("SELECT service FROM service_status").fetchone()[0] == "sync"


def test_oversized_items_are_skipped_and_oversized_streams_aborted(library, monkeypatch):
    _, _, db = library
    import sync.service
    import sync.storage
    monkeypatch.setattr(sync.storage, "MAX_ORIGINAL_BYTES", len(CONTENT))
    monkeypatch.setattr(sync.service, "MAX_ORIGINAL_BYTES", len(CONTENT))
    downloads = []

    def handler(request):
        if request.url.path.endswith("/content"):
            downloads.append(request.url.path)
            return httpx.Response(200, content=CONTENT + b"x")
        return httpx.Response(200, json={"value": [image("huge", size=len(CONTENT) + 1), image()],
                                         "@odata.deltaLink": BASE + "/live"})

    service = service_for(library, handler)
    assert not service.run_once()
    assert downloads == ["/v1.0/drives/drive/items/one/content"]
    assert db.execute("SELECT count(*) FROM photos").fetchone()[0] == 0
    assert not list(service.store.staging.iterdir())
    assert db.execute("SELECT skipped_reason FROM source_items WHERE drive_item_id='huge'").fetchone()[0] == "too_large"


def test_empty_file_does_not_block_backfill_and_downloads_when_filled(library, caplog):
    _, _, db = library
    filled = False
    downloads = []

    def handler(request):
        if request.url.path.endswith("/content"):
            downloads.append(request.url.path)
            return httpx.Response(200, content=CONTENT)
        if request.url.path.endswith("/next"):
            return httpx.Response(200, json={
                "value": [image("later")], "@odata.deltaLink": BASE + "/live"})
        if request.url.path.endswith("/live"):
            return httpx.Response(200, json={
                "value": [image("empty", tag="v2")] if filled else [],
                "@odata.deltaLink": BASE + "/live"})
        return httpx.Response(200, json={
            "value": [image("empty", size=0), image("valid")],
            "@odata.nextLink": BASE + "/next"})

    service = service_for(library, handler)
    assert service.run_once()
    empty = db.execute("SELECT * FROM source_items WHERE drive_item_id='empty'").fetchone()
    assert empty["skipped_reason"] == "empty_file" and empty["photo_id"] is None
    assert "skipping empty OneDrive file" in caplog.text
    assert len(downloads) == 2 and not any("/empty/" in url for url in downloads)
    source = db.execute("SELECT * FROM sources").fetchone()
    assert source["delta_token"] == BASE + "/live" and source["phase"] == "live"
    assert source["last_error"] is None and source["consecutive_failures"] == 0
    assert not list(service.store.staging.iterdir())
    filled = True
    assert service.run_once()
    empty = db.execute("SELECT * FROM source_items WHERE drive_item_id='empty'").fetchone()
    assert empty["skipped_reason"] is None and empty["photo_id"] is not None
    assert len(downloads) == 3 and "/empty/" in downloads[-1]


@pytest.mark.parametrize("reported_size", [None, len(CONTENT)])
def test_unexpected_empty_download_keeps_checkpoint_for_retry(library, reported_size):
    _, _, db = library
    fail = True

    def handler(request):
        if request.url.path.endswith("/content"):
            return httpx.Response(200, content=b"" if fail else CONTENT)
        return httpx.Response(200, json={
            "value": [image(size=reported_size)], "@odata.deltaLink": BASE + "/live"})

    service = service_for(library, handler)
    assert not service.run_once()
    source = db.execute("SELECT * FROM sources").fetchone()
    assert source["delta_token"] is None and source["consecutive_failures"] == 1
    assert db.execute("SELECT count(*) FROM source_items").fetchone()[0] == 0
    assert not list(service.store.staging.iterdir())
    fail = False
    assert service.run_once()
    assert db.execute("SELECT count(*) FROM photos").fetchone()[0] == 1


def test_page_failure_keeps_checkpoint_and_restart_replays_idempotently(library):
    _, _, db = library
    fail = True

    def handler(request):
        if request.url.path.endswith("/content"):
            if "/two/" in request.url.path and fail:
                return httpx.Response(503)
            return httpx.Response(200, content=CONTENT)
        if request.url.path.endswith("/next"):
            return httpx.Response(200, json={
                "value": [image("two")], "@odata.deltaLink": BASE + "/live"})
        return httpx.Response(200, json={"value": [image()], "@odata.nextLink": BASE + "/next"})

    service = service_for(library, handler)
    assert not service.run_once()
    source = db.execute("SELECT * FROM sources").fetchone()
    assert source["delta_token"] == BASE + "/next"
    assert source["consecutive_failures"] == 1
    assert len(list(service.store.staging.glob("*"))) == 0
    fail = False
    assert service_for(library, handler).run_once()
    assert db.execute("SELECT count(*) FROM photos").fetchone()[0] == 1
    assert db.execute("SELECT phase FROM sources").fetchone()[0] == "live"


def test_rejected_delta_restarts_backfill_and_skips_videos_and_marks_live(library):
    _, _, db = library
    with transaction(db):
        db.execute("UPDATE sources SET delta_token=?,phase='live'", (BASE + "/expired",))

    def handler(request):
        if request.url.path.endswith("/expired"):
            return httpx.Response(410)
        if request.url.path.endswith("/content"):
            assert "/heif/" in request.url.path
            return httpx.Response(200, content=CONTENT)
        return httpx.Response(200, json={
            "value": [image("heif", "live.HEIF", size=1000),
                      image("video", "clip.jpg", video={}),
                      {"id": "unsupported", "name": "photo.gif"},
                      {"id": "folder", "name": "Subfolder", "folder": {}},
                      {"id": "already-gone", "deleted": {}}],
            "@odata.deltaLink": BASE + "/live"})

    assert service_for(library, handler).run_once()
    items = {r["drive_item_id"]: r for r in db.execute("SELECT * FROM source_items")}
    assert items["heif"]["is_live"] == 1
    assert items["video"]["skipped_reason"] == "video"
    assert items["unsupported"]["skipped_reason"] == "unsupported_type"
    assert items["folder"]["skipped_reason"] == "folder"
    assert items["already-gone"]["remote_deleted"] == 1
    assert db.execute("SELECT ext FROM photos").fetchone()[0] == "heic"


def test_purge_unchanged_item_stays_purged_restore_verified_and_changed_unrecoverable(library):
    _, _, db = library
    body = CONTENT
    downloads = []

    def handler(request):
        if request.url.path.endswith("/content"):
            downloads.append(1)
            return httpx.Response(200, content=body)
        return httpx.Response(200, json={"value": [image()], "@odata.deltaLink": BASE + "/live"})

    service = service_for(library, handler)
    assert service.run_once()
    photo = db.execute("SELECT * FROM photos").fetchone()
    path = original_path(photo["sha256"], photo["ext"], service.root)
    with transaction(db):
        db.execute("UPDATE photos SET decision='junk',decided_at='2000-01-01T00:00:00Z'")
    assert service.run_once()
    assert not path.exists()
    assert db.execute("SELECT original_state FROM photos").fetchone()[0] == "purged"
    assert len(downloads) == 1
    with transaction(db):
        db.execute("UPDATE photos SET decision='keep'")
    assert service.run_once()
    assert path.read_bytes() == CONTENT
    assert db.execute("SELECT purged_at FROM photos").fetchone()[0] is None
    with transaction(db):
        db.execute("UPDATE photos SET decision='junk'")
    assert service.run_once()
    body = b"different-content"
    with transaction(db):
        db.execute("UPDATE photos SET decision='keep'")
    assert service.run_once()
    assert db.execute("SELECT original_state FROM photos").fetchone()[0] == "unrecoverable"
    assert not path.exists()
    assert not list(service.store.staging.glob("*"))


def test_restore_tries_other_copy_and_preserves_retryable_failure(library):
    _, _, db = library
    phase = "ingest"

    def handler(request):
        if request.url.path.endswith("/content"):
            if phase == "retry":
                return httpx.Response(503)
            if phase == "restore" and "/one/" in request.url.path:
                return httpx.Response(404)
            return httpx.Response(200, content=CONTENT)
        return httpx.Response(200, json={
            "value": [image(), image("two")], "@odata.deltaLink": BASE + "/live"})

    service = service_for(library, handler)
    assert service.run_once()
    with transaction(db):
        db.execute("UPDATE photos SET decision='junk',decided_at='2000-01-01T00:00:00Z'")
    assert service.run_once()
    with transaction(db):
        db.execute("UPDATE photos SET decision='keep'")
    phase = "retry"
    assert not service.run_once()
    assert db.execute("SELECT original_state FROM photos").fetchone()[0] == "purged"
    phase = "restore"
    assert service.run_once()
    assert db.execute("SELECT original_state FROM photos").fetchone()[0] == "present"


@pytest.mark.parametrize("failure", ["http", "transport", "storage"])
def test_retryable_restore_failure_is_visible_safe_and_recovers(library, caplog, monkeypatch, failure):
    _, _, db = library
    phase = "ingest"
    secret_url = "https://cdn.example/photo?capability=private-signed-value"

    def handler(request):
        if request.url.host == "cdn.example":
            if phase == "retry":
                if failure == "transport":
                    raise httpx.ConnectError(f"failure reaching {secret_url}", request=request)
                return httpx.Response(503)
            return httpx.Response(200, content=CONTENT)
        if request.url.path.endswith("/content"):
            return httpx.Response(302, headers={"Location": secret_url})
        return httpx.Response(200, json={"value": [image()], "@odata.deltaLink": BASE + "/live"})

    service = service_for(library, handler)
    assert service.run_once()
    with transaction(db):
        db.execute("UPDATE photos SET decision='junk',decided_at='2000-01-01T00:00:00Z'")
    assert service.run_once()
    with transaction(db):
        db.execute("UPDATE photos SET decision='keep'")
    phase = "retry"
    download = service.store.download
    if failure == "storage":
        def failed_download(*args):
            raise OSError(f"write failed for {secret_url}")
        monkeypatch.setattr(service.store, "download", failed_download)
    assert not service.run_once()
    state = db.execute("SELECT state,detail FROM service_status WHERE service='sync'").fetchone()
    assert state["state"] == "error"
    assert json.loads(state["detail"])["failed_restores"] == 1
    assert db.execute("SELECT original_state FROM photos").fetchone()[0] == "purged"
    assert "Restore of photo" in caplog.text
    assert "private-signed-value" not in caplog.text and "test-access-token" not in caplog.text
    phase = "recovered"
    monkeypatch.setattr(service.store, "download", download)
    assert service.run_once()
    state = db.execute("SELECT state,detail FROM service_status WHERE service='sync'").fetchone()
    assert state["state"] == "running" and json.loads(state["detail"])["failed_restores"] == 0
    assert db.execute("SELECT original_state FROM photos").fetchone()[0] == "present"


def test_recovery_completes_interrupted_unlink_and_redownloads_missing_present_file(library):
    root, path, db = library

    def handler(request):
        if request.url.path.endswith("/content"):
            return httpx.Response(200, content=CONTENT)
        return httpx.Response(200, json={"value": [image()], "@odata.deltaLink": BASE + "/live"})

    service = service_for(library, handler)
    assert service.run_once()
    photo = db.execute("SELECT * FROM photos").fetchone()
    target = original_path(photo["sha256"], photo["ext"], root)
    with transaction(db):
        db.execute("UPDATE photos SET original_state='purged',decision='junk'")
    abandoned = service.store.staging / "interrupted.part"
    abandoned.write_bytes(b"partial")
    assert service_for(library, handler).run_once()
    assert not target.exists() and not abandoned.exists()
    with transaction(db):
        db.execute("UPDATE photos SET original_state='present',decision='keep'")
    assert service_for(library, handler).run_once()
    assert target.read_bytes() == CONTENT


def migration_library(library, count=3):
    _, _, db = library
    content = {}
    with transaction(db):
        db.execute("UPDATE sources SET delta_token='saved-delta',phase='live',items_seen=900")
        for index in range(count):
            body = CONTENT + str(index).encode()
            digest = hashlib.sha256(body).hexdigest()
            photo = db.execute(
                """INSERT INTO photos(owner_id,sha256,ext,bytes,ingested_at,decision,decided_at)
                VALUES(1,?,'jpg',?,'2026-01-01T00:00:00Z',?,'2026-01-02T00:00:00Z')""",
                (digest, len(body), "junk" if index == 0 else "keep"),
            ).lastrowid
            item = f"saved-{index}"
            content[item] = body
            db.execute(
                """INSERT INTO source_items(source_id,drive_item_id,path,name,photo_id,first_seen_at)
                VALUES(1,?,'/Pictures','fixture.jpg',?,'2026-01-01T00:00:00Z')""", (item, photo))
        db.execute("INSERT INTO people(id,owner_id,name,created_at) VALUES(81,1,'Fixture person','2026-01-01')")
        db.execute("""INSERT INTO faces(id,photo_id,x,y,w,h,det_score,model_version)
                   VALUES(93,1,0.1,0.1,0.5,0.5,0.99,'preserved-model')""")
        db.execute("INSERT INTO vec_faces(face_id,embedding) VALUES(93,?)",
                   (struct.pack("512f", 1.0, *([0.0] * 511)),))
        db.execute("INSERT INTO face_labels VALUES(93,81,'2026-01-02',1)")
        db.execute("INSERT INTO face_overrides VALUES(93,81)")
        db.execute("INSERT INTO albums VALUES(12,1,'Saved album',1,'2026-01-02')")
        db.execute("INSERT INTO album_photos VALUES(12,1,1)")
    return content


def migration_decisions(db):
    return {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table}")]
            for table in ("sources", "source_items", "faces", "vec_faces", "people", "face_labels",
                          "face_overrides", "albums", "album_photos", "settings")}


def test_rehydration_of_empty_store_preserves_ids_faces_decisions_and_delta(library):
    _, _, db = library
    content = migration_library(library, 120)
    with transaction(db):
        db.execute("UPDATE photos SET original_state='purged',purged_at='2026-01-03' WHERE id=120")
    before = migration_decisions(db)
    photos = [tuple(row) for row in db.execute("SELECT * FROM photos")]
    requested = []

    def handler(request):
        assert request.method == "GET" and request.url.path.endswith("/content")
        item = request.url.path.split("/")[-2]
        requested.append(item)
        return httpx.Response(200, content=content[item])

    service = service_for(library, handler)
    result = service.rehydrate_originals()
    assert result == {"restored": 119, "failed_restores": 0, "unrecoverable": 0,
                      "already_present": 0, "remaining": 0, "unrecoverable_total": 0}
    assert "saved-119" not in requested
    assert migration_decisions(db) == before
    assert [tuple(row) for row in db.execute("SELECT * FROM photos")] == photos
    assert service.rehydrate_originals()["already_present"] == 119
    assert len(requested) == 119


def test_rehydration_interruption_and_transient_failure_resume_without_repeating_bytes(library):
    _, _, db = library
    content = migration_library(library)
    before = migration_decisions(db)
    phase = "interrupt"
    requested = []

    def handler(request):
        assert request.url.path.endswith("/content")
        item = request.url.path.split("/")[-2]
        requested.append(item)
        if phase == "interrupt":
            service.stop.set()
        if phase == "retry":
            return httpx.Response(503)
        return httpx.Response(200, content=content[item])

    service = service_for(library, handler)
    assert service.rehydrate_originals()["remaining"] == 2
    service.stop.clear()
    phase = "retry"
    result = service.rehydrate_originals()
    assert result["failed_restores"] == result["remaining"] == 2
    assert result["unrecoverable"] == 0
    phase = "complete"
    assert service.rehydrate_originals()["restored"] == 2
    assert requested.count("saved-0") == 1
    assert migration_decisions(db) == before


@pytest.mark.parametrize("outcome", ["deleted", "changed"])
def test_rehydration_reports_unavailable_bytes_without_changing_face_decisions(library, outcome):
    _, _, db = library
    migration_library(library, 1)
    before = migration_decisions(db)

    def handler(request):
        assert request.url.path.endswith("/content")
        return httpx.Response(404) if outcome == "deleted" else httpx.Response(200, content=b"changed")

    service = service_for(library, handler)
    result = service.rehydrate_originals()
    assert result["unrecoverable"] == result["unrecoverable_total"] == 1
    assert result["remaining"] == 0
    assert db.execute("SELECT id,original_state,decision FROM photos").fetchone()[:] == (1, "unrecoverable", "junk")
    assert migration_decisions(db) == before


def test_rehydration_never_overwrites_an_unexpected_existing_original(library):
    root, _, db = library
    migration_library(library, 1)
    photo = db.execute("SELECT * FROM photos").fetchone()
    target = original_path(photo["sha256"], photo["ext"], root)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"unexpected retained bytes")
    def forbidden(request):
        pytest.fail("A conflicting local original must not be overwritten by a download")
    result = service_for(library, forbidden).rehydrate_originals()
    assert result["failed_restores"] == result["remaining"] == 1
    assert target.read_bytes() == b"unexpected retained bytes"
    assert db.execute("SELECT original_state FROM photos").fetchone()[0] == "present"


def test_disabled_source_stops_and_resumes_existing_delta(library):
    _, _, db = library
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"value": [], "@odata.deltaLink": BASE + "/live"})

    service = service_for(library, handler)
    assert service.run_once()
    with transaction(db):
        db.execute("UPDATE sources SET enabled=0")
    assert service.run_once()
    assert db.execute("SELECT phase FROM sources").fetchone()[0] == "stopped"
    assert len(seen) == 1
    with transaction(db):
        db.execute("UPDATE sources SET enabled=1")
    assert service.run_once()
    assert seen[-1] == BASE + "/live"


def test_rename_does_not_download_but_changed_content_creates_new_photo(library):
    _, _, db = library
    change = image()
    content = CONTENT
    downloads = []

    def handler(request):
        if request.url.path.endswith("/content"):
            downloads.append(1)
            return httpx.Response(200, content=content)
        return httpx.Response(200, json={"value": [change], "@odata.deltaLink": BASE + "/live"})

    service = service_for(library, handler)
    assert service.run_once()
    change = image(name="renamed.jpg", eTag="renamed")
    assert service.run_once()
    assert len(downloads) == 1
    assert db.execute("SELECT name FROM source_items").fetchone()[0] == "renamed.jpg"
    change = image(tag="v2")
    content = b"new-image-content"
    assert service.run_once()
    assert len(downloads) == 2
    assert db.execute("SELECT count(*) FROM photos").fetchone()[0] == 2


def test_purge_commits_before_unlink_and_retries_failed_unlink(library, monkeypatch):
    _, _, db = library

    def handler(request):
        if request.url.path.endswith("/content"):
            return httpx.Response(200, content=CONTENT)
        return httpx.Response(200, json={"value": [image()], "@odata.deltaLink": BASE + "/live"})

    service = service_for(library, handler)
    assert service.run_once()
    photo = db.execute("SELECT * FROM photos").fetchone()
    target = original_path(photo["sha256"], photo["ext"], service.root)
    with transaction(db):
        db.execute("UPDATE photos SET decision='junk',decided_at='2000-01-01T00:00:00Z'")
    unlink = Path.unlink
    failed = []

    def fail_once(path, *args, **kwargs):
        if path == target:
            assert db.execute("SELECT original_state FROM photos").fetchone()[0] == "purged"
            if not failed:
                failed.append(1)
                raise OSError("simulated transient unlink error")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_once)
    with pytest.raises(OSError):
        service.run_once()
    assert target.exists()
    assert service.run_once()
    assert not target.exists()


def test_purge_rechecks_each_photo_and_uses_primary_key(library, monkeypatch):
    _, _, db = library
    with transaction(db):
        for photo_id in (1, 2):
            db.execute(
                """INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at,decision,decided_at)
                   VALUES (?,1,?,'jpg',1,'2020-01-01T00:00:00Z','junk','2020-01-01T00:00:00Z')""",
                (photo_id, f"{photo_id:064x}"),
            )
    service = service_for(library, lambda request: httpx.Response(200))
    unlinked = []

    def unlink_after_changed_decision(connection, photo):
        unlinked.append(photo["id"])
        connection.execute("UPDATE photos SET decision='keep' WHERE id=?", (3 - photo["id"],))

    monkeypatch.setattr(service, "_unlink_if_unused", unlink_after_changed_decision)
    plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + PURGE_PHOTO_SQL, (utcnow(), 1, 1))]
    assert sum("SEARCH photos USING INTEGER PRIMARY KEY" in step for step in plan) >= 2, plan
    service.purge(db)
    assert len(unlinked) == 1
    assert [tuple(row) for row in db.execute("SELECT id,original_state FROM photos ORDER BY id")] == [
        (photo_id, "purged" if photo_id == unlinked[0] else "present") for photo_id in (1, 2)]


def test_recovery_removes_only_unreferenced_originals(library):
    root, _, db = library
    digest = hashlib.sha256(b"orphaned-image").hexdigest()
    orphan = original_path(digest, "jpg", root)
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"orphaned-image")
    thumbnail = root / "derived" / "thumbs" / "unowned.webp"
    thumbnail.parent.mkdir(parents=True)
    thumbnail.write_bytes(b"worker-owned")

    def handler(request):
        return httpx.Response(200, json={"value": [], "@odata.deltaLink": BASE + "/live"})

    assert service_for(library, handler).run_once()
    assert not orphan.exists() and thumbnail.exists()


def add_present(db, root, numbers, *, files=True):
    with transaction(db):
        for number in numbers:
            digest = f"{number:064x}"
            db.execute("INSERT INTO photos(owner_id,sha256,ext,bytes,ingested_at) VALUES(1,?,'jpg',1,?)",
                       (digest, utcnow()))
            if files:
                path = original_path(digest, "jpg", root)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x")


def states(db):
    return {r[0]: r[1] for r in db.execute("SELECT original_state, count(*) FROM photos GROUP BY 1")}


def test_a_mass_of_missing_originals_is_a_detached_store_not_a_purge(library, monkeypatch):
    root, _, db = library
    add_present(db, root, range(1, 2101))
    # A few missing files are ordinary deletions and are still recorded.
    for number in range(1, 102):
        original_path(f"{number:064x}", "jpg", root).unlink()
    service = service_for(library, lambda request: httpx.Response(200))
    service.recover(db)
    assert states(db) == {"present": 1999, "purged": 101}
    # Many missing files are refused: nothing is marked purged and recovery is retried every cycle.
    for number in range(102, 302):
        original_path(f"{number:064x}", "jpg", root).unlink()
    with pytest.raises(StorageUnavailable, match="200 of 1999"):
        service.recover(db)
    assert states(db) == {"present": 1999, "purged": 101}
    service.recovered = False
    monkeypatch.setenv("PHOTOHOST_ALLOW_MASS_PURGE", "1")
    service.recover(db)
    assert states(db) == {"present": 1799, "purged": 301}


def test_an_entirely_empty_store_with_a_populated_library_is_refused(library):
    root, _, db = library
    add_present(db, root, range(1, 151), files=False)
    service = service_for(library, lambda request: httpx.Response(200))
    with pytest.raises(StorageUnavailable):
        service.recover(db)
    assert states(db) == {"present": 150}
    with pytest.raises(StorageUnavailable):
        service.run_once()
    assert not service.recovered and states(db) == {"present": 150}


def test_the_originals_marker_is_required_at_start_and_checked_every_cycle(library, monkeypatch):
    root, _, db = library
    handler = lambda request: httpx.Response(200, json={"value": [], "@odata.deltaLink": BASE + "/live"})
    monkeypatch.setenv("PHOTOHOST_REQUIRE_ORIGINALS_MARKER", "1")
    with pytest.raises(StorageUnavailable, match="not mounted"):
        service_for(library, handler)
    marker = root / "originals" / ".photohost-originals"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("{}")
    service = service_for(library, handler)
    assert service.run_once()
    marker.unlink()
    with pytest.raises(StorageUnavailable):
        service.run_once()
    assert json.loads(db.execute("SELECT detail FROM service_status WHERE service='sync'").fetchone()[0])["reason"]
    assert db.execute("SELECT state FROM service_status WHERE service='sync'").fetchone()[0] == "error"


def test_cli_once_without_credentials_is_paused_and_nonzero(library):
    root, _, db = library
    env = dict(os.environ, PHOTOHOST_ROOT=str(root))
    env.pop("PHOTOHOST_CLIENT_ID", None)
    result = subprocess.run([sys.executable, "-m", "sync", "--once"],
                            env=env, capture_output=True, text=True)
    assert result.returncode == 1
    assert db.execute("SELECT state FROM service_status WHERE service='sync'").fetchone()[0] == "paused"


def test_graph_retry_after_pagination_and_cdn_does_not_receive_token():
    sleeps, requests = [], []
    throttled = True

    def handler(request):
        nonlocal throttled
        requests.append(request)
        if request.url.host == "cdn.example":
            assert "authorization" not in request.headers
            return httpx.Response(200, content=CONTENT)
        assert request.headers["authorization"] == "Bearer test-access-token"
        if throttled:
            throttled = False
            return httpx.Response(429, headers={"Retry-After": "7"})
        if request.url.path.endswith("/content"):
            return httpx.Response(302, headers={"Location": "https://cdn.example/photo"})
        if request.url.path.endswith("/next"):
            return httpx.Response(200, json={"value": [{"id": "file", "name": "not-a-folder"}]})
        return httpx.Response(200, json={"value": [
            {"id": "folder", "name": "Pictures", "folder": {},
             "parentReference": {"driveId": "drive", "path": "/drive/root:"}}],
            "@odata.nextLink": BASE + "/next"})

    graph = GraphSource(Token(), client=httpx.Client(transport=httpx.MockTransport(handler),
                                                    headers={"Authorization": "client-default-secret"}),
                        sleep=sleeps.append)
    assert graph.list_folders() == [
        {"id": "folder", "name": "Pictures", "drive_id": "drive", "path": "/Pictures"}]
    with closing(graph.fetch("drive", "one")) as response:
        assert response.read() == CONTENT
    assert sleeps == [7]
    assert all(r.method == "GET" for r in requests)
    with pytest.raises(ValueError, match="origin"):
        graph.changes_since({"drive_id": "drive", "folder_item_id": "folder"},
                            "https://attacker.example/token")


def test_sync_connection_rejects_foreign_photo_columns_and_identity_replacement(library):
    _, path, db = library

    def handler(request):
        if request.url.path.endswith("/content"):
            return httpx.Response(200, content=CONTENT)
        return httpx.Response(200, json={"value": [image()], "@odata.deltaLink": BASE + "/live"})

    assert service_for(library, handler).run_once()
    photo = db.execute("SELECT * FROM photos").fetchone()
    connection = connect("sync", path)
    try:
        for column, value in [("width", 100), ("decision", "keep")]:
            with pytest.raises(sqlite3.DatabaseError), transaction(connection):
                connection.execute(
                    f"""INSERT INTO photos(owner_id,sha256,ext,bytes,ingested_at,{column})
                    VALUES(1,?,'jpg',1,?,?)""", ("f" * 64, utcnow(), value))
        with pytest.raises(sqlite3.DatabaseError), transaction(connection):
            connection.execute("DELETE FROM photos WHERE id=?", (photo["id"],))
        with pytest.raises(sqlite3.DatabaseError), transaction(connection):
            connection.execute(
                """INSERT OR REPLACE INTO photos(id,owner_id,sha256,ext,bytes,ingested_at)
                VALUES(?,?,?,?,?,?)""",
                tuple(photo[key] for key in ("id", "owner_id", "sha256", "ext", "bytes", "ingested_at")))
        with pytest.raises(sqlite3.DatabaseError), transaction(connection):
            connection.execute("DELETE FROM sources")
        with pytest.raises(sqlite3.DatabaseError), transaction(connection):
            connection.execute(
                """INSERT OR REPLACE INTO sources(id,owner_id,kind,drive_id,folder_item_id,path,added_at)
                VALUES(1,1,'onedrive','drive','folder','/Pictures',?)""", (utcnow(),))
    finally:
        connection.close()
    assert db.execute("SELECT count(*) FROM photos").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM sources").fetchone()[0] == 1


def test_crash_after_install_before_photo_commit_replays_page_without_loss(library, monkeypatch):
    _, _, db = library

    def handler(request):
        if request.url.path.endswith("/content"):
            return httpx.Response(200, content=CONTENT)
        return httpx.Response(200, json={"value": [image()], "@odata.deltaLink": BASE + "/live"})

    service = service_for(library, handler)
    install = service.store.install

    def interrupted_install(*args, **kwargs):
        install(*args, **kwargs)
        raise SystemExit("simulated crash after durable rename")

    monkeypatch.setattr(service.store, "install", interrupted_install)
    with pytest.raises(SystemExit):
        service.run_once()
    assert db.execute("SELECT delta_token FROM sources").fetchone()[0] is None
    assert db.execute("SELECT count(*) FROM photos").fetchone()[0] == 0
    assert service_for(library, handler).run_once()
    photo = db.execute("SELECT * FROM photos").fetchone()
    assert original_path(photo["sha256"], photo["ext"], service.root).read_bytes() == CONTENT


def test_download_concurrency_is_bounded_and_network_is_outside_transactions(library):
    _, _, db = library
    active = maximum = 0
    lock = threading.Lock()

    def handler(request):
        nonlocal active, maximum
        if request.url.path.endswith("/content"):
            with lock:
                active += 1
                maximum = max(maximum, active)
            # A second writer succeeds while the HTTP request is outstanding.
            connection = connect("sync", library[1])
            with transaction(connection):
                connection.execute("UPDATE sources SET last_error=NULL")
            connection.close()
            time.sleep(0.02)
            with lock:
                active -= 1
            return httpx.Response(200, content=CONTENT)
        return httpx.Response(200, json={"value": [image(str(i)) for i in range(5)],
                                        "@odata.deltaLink": BASE + "/live"})

    assert service_for(library, handler).run_once()
    assert maximum == 2
    assert db.execute("SELECT count(*) FROM source_items").fetchone()[0] == 5


def test_aggregate_bandwidth_limit_is_injectable():
    now = [0.0]
    sleeps = []

    def sleep(delay):
        sleeps.append(delay)
        now[0] += delay

    limiter = BandwidthLimiter(8, sleep=sleep, clock=lambda: now[0])
    limiter.consume(500_000)
    limiter.consume(1_000_000)
    assert sleeps == [0.5, 1.0]


@pytest.mark.parametrize(("window", "hour", "expected"), [
    ("22-06", 23, True), ({"start": 22, "end": 6}, 5, True),
    ([22, 6], 6, False), ("09-17", 9, True), ("09-17", 17, False),
    ([0, 0], 12, True), ("invalid", 12, False), (None, 12, False),
])
def test_full_speed_hour_boundaries(window, hour, expected):
    assert full_speed_now(window, datetime(2026, 1, 1, hour)) is expected


def test_settings_are_reloaded_and_full_speed_lifts_bandwidth_cap(library):
    _, _, db = library

    def handler(request):
        return httpx.Response(200, json={"value": [], "@odata.deltaLink": BASE + "/live"})

    service = service_for(library, handler, local_clock=lambda: datetime(2026, 1, 1, 23))
    with transaction(db):
        db.execute("UPDATE settings SET value='12' WHERE key='limits.download_mbps'")
    assert service.run_once()
    assert service.store.limiter.rate == 1_500_000
    with transaction(db):
        db.execute("""UPDATE settings SET value='"22-06"' WHERE key='limits.full_speed_hours'""")
    assert service.run_once()
    assert service.store.limiter.rate == 0


def test_graph_refreshes_401_and_honors_http_date_retry_after():
    auth, sleeps, calls = Token(), [], []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(401)
        if len(calls) == 2:
            return httpx.Response(429, headers={"Retry-After": "Thu, 01 Jan 2026 00:00:04 GMT"})
        return httpx.Response(200, json={"value": [], "@odata.deltaLink": BASE + "/live"})

    source = GraphSource(auth, client=httpx.Client(transport=httpx.MockTransport(handler)),
                         now=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc), sleep=sleeps.append)
    assert source.changes_since({"drive_id": "drive", "folder_item_id": "folder"})[2]
    assert True in auth.refreshes and sleeps == [4.0]


class Cache:
    has_state_changed = True

    def serialize(self):
        self.has_state_changed = False
        return '{"secret":"fake-refresh-token"}'


OWNER = {"username": "owner@example.test", "home_account_id": "owner-uid.consumers", "local_account_id": "owner-oid"}
STRANGER = {"username": "evil@example.test", "home_account_id": "evil-uid.consumers", "local_account_id": "evil-oid"}


class FakeMsal:
    def __init__(self):
        self.result = {"access_token": "access-token"}
        self.accounts = [dict(OWNER)]
        self.refreshes = []
        self.used = []
        self.signer = OWNER
        self.release = threading.Event()

    def get_accounts(self):
        return self.accounts

    def remove_account(self, account):
        self.accounts.remove(account)

    def acquire_token_silent_with_error(self, scopes, account, force_refresh):
        assert scopes == ["Files.Read.All"]
        self.refreshes.append(force_refresh)
        self.used.append(account["home_account_id"])
        return self.result

    def initiate_device_flow(self, scopes):
        return {"user_code": "ABCD", "verification_uri": "https://microsoft.com/devicelogin",
                "expires_in": 900, "message": "Sign in", "device_code": "private"}

    def acquire_token_by_device_flow(self, flow):
        self.release.wait(3)
        self.accounts = self.accounts + [dict(self.signer)]
        return {"access_token": "token", "id_token_claims": {
            "preferred_username": self.signer["username"], "oid": self.signer["local_account_id"]}}


def test_auth_refresh_cache_and_reauthentication(library):
    root, path, db = library
    app = FakeMsal()
    auth = Auth(root, path, app=app, cache=Cache())
    assert auth.token(refresh=True) == "access-token"
    assert app.refreshes == [True]
    assert json.loads(auth.cache_path.read_text())["secret"] == "fake-refresh-token"
    assert not auth.cache_path.with_suffix(".pending").exists()
    assert db.execute("SELECT state FROM auth_state").fetchone()[0] == "signed_in"
    app.result = {"error": "invalid_grant", "error_description": "sensitive-private-detail"}
    with pytest.raises(AuthenticationRequired):
        auth.token(refresh=True)
    state = db.execute("SELECT * FROM auth_state").fetchone()
    assert state["state"] == "needs_reauth" and "sensitive" not in state["last_error"]


def test_device_flow_is_nonblocking_private_and_pending_survives_poll(library):
    root, path, db = library
    app = FakeMsal()
    app.accounts = []
    auth = Auth(root, path, app=app, cache=Cache())
    public = auth.begin()
    try:
        assert public["user_code"] == "ABCD" and "device_code" not in public
        assert auth.begin() == public
        with pytest.raises(AuthenticationRequired):
            auth.token()
        assert db.execute("SELECT state FROM auth_state").fetchone()[0] == "pending"
    finally:
        app.release.set()
        auth.thread.join(3)
    assert db.execute("SELECT state FROM auth_state").fetchone()[0] == "signed_in"


def test_sign_in_only_cli_does_not_start_sync_or_change_saved_photo_decisions(library, monkeypatch, capsys):
    import sync.__main__ as cli
    root, path, db = library
    migration_library(library, 1)
    before = migration_decisions(db)
    app = FakeMsal()
    app.release.set()
    auth = Auth(root, path, app=app, cache=Cache())
    monkeypatch.setattr(cli, "data_root", lambda: root)
    monkeypatch.setattr(cli, "connect", lambda role: connect(role, path))
    monkeypatch.setattr(cli, "Auth", lambda _: auth)
    def forbidden(*args, **kwargs):
        pytest.fail("Sign-in-only must not construct an importer or HTTP server")
    monkeypatch.setattr(cli, "GraphSource", forbidden)
    monkeypatch.setattr(cli, "SyncService", forbidden)
    monkeypatch.setattr(cli, "create_app", forbidden)
    assert cli.main(["--sign-in"]) == 0
    messages = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert messages[-1] == {"signed_in": True}
    assert "device_code" not in messages[0] and "access_token" not in messages[0]
    assert migration_decisions(db) == before
    assert db.execute("SELECT state FROM auth_state").fetchone()[0] == "signed_in"


def test_first_account_is_pinned_and_other_accounts_are_refused(library):
    root, path, db = library
    app = FakeMsal()
    auth = Auth(root, path, app=app, cache=Cache())
    assert auth.token() == "access-token"
    assert auth.account_path.read_text() == OWNER["home_account_id"]
    # A second account in the cache is never used, even if listed first.
    app.accounts.insert(0, dict(STRANGER))
    auth.token()
    assert app.used == [OWNER["home_account_id"]] * 2
    # Signing in as a different account is rejected and removed from the cache.
    app.accounts, app.signer = [dict(OWNER)], STRANGER
    app.release.set()
    auth.begin()
    auth.thread.join(3)
    state = db.execute("SELECT * FROM auth_state").fetchone()
    assert state["state"] == "needs_reauth" and "different" in state["last_error"]
    assert app.accounts == [OWNER] and auth.token() == "access-token"
    # Deleting the token cache is the reset path.
    auth.cache_path.unlink()
    app.accounts = []
    auth.begin()
    auth.thread.join(3)
    assert auth.account_path.read_text() == STRANGER["home_account_id"]
    assert db.execute("SELECT state FROM auth_state").fetchone()[0] == "signed_in"


def test_auth_client_id_changes_apply_without_restart(library, monkeypatch):
    root, path, db = library
    import msal
    configured = []

    def application(client_id, **kwargs):
        configured.append(client_id)
        return FakeMsal()

    monkeypatch.setattr(msal, "PublicClientApplication", application)
    monkeypatch.setenv("PHOTOHOST_CLIENT_ID", "environment-id")
    auth = Auth(root, path)
    assert auth.token() == "access-token"
    with transaction(db):
        db.execute("INSERT INTO settings VALUES('onedrive.client_id',?,?)",
                   (json.dumps("settings-id"), utcnow()))
    assert auth.token() == "access-token"
    assert configured == ["environment-id"]
    monkeypatch.delenv("PHOTOHOST_CLIENT_ID")
    assert auth.token() == "access-token"
    assert configured == ["environment-id", "settings-id"]


def test_http_interface_and_cli_help(library):
    root, path, db = library
    auth = Auth(root, path, app=FakeMsal())
    auth.app.release.set()

    def handler(request):
        return httpx.Response(200, json={"value": [
            {"id": "folder", "name": "Photos", "folder": {}, "parentReference": {"driveId": "drive"}}]})

    source = GraphSource(Token(), client=httpx.Client(transport=httpx.MockTransport(handler)))
    with TestClient(create_app(auth, source)) as client:
        assert client.get("/internal/folders?parent=root&drive_id=drive").json()["folders"][0]["id"] == "folder"
        assert client.post("/internal/auth/device-code").json()["user_code"] == "ABCD"
    auth.thread.join(3)
    with TestClient(create_app()) as client:
        assert client.get("/internal/folders").status_code == 503
        assert client.post("/internal/sync").status_code == 503
    result = subprocess.run([sys.executable, "-m", "sync", "--help"], capture_output=True, text=True)
    assert result.returncode == 0 and "--once" in result.stdout


def test_shared_folders_shortcuts_and_links_resolve_to_the_sharers_drive():
    requests = []
    shortcut = {"id": "mine!9", "name": "Family", "remoteItem": {
        "id": "theirs!5", "folder": {}, "parentReference": {"driveId": "theirs"}}}

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path.endswith("/me/drive/root/children"):
            return httpx.Response(200, json={"value": [shortcut, {
                "id": "mine!1", "name": "Pictures", "folder": {},
                "parentReference": {"driveId": "mine", "path": "/drive/root:"}}]})
        if path.endswith("/me/drive/sharedWithMe"):
            return httpx.Response(200, json={"value": [shortcut, {
                "id": "mine!7", "name": "doc.txt", "remoteItem": {"id": "theirs!8", "file": {}}}]})
        if path.endswith("/drives/theirs/items/theirs!5/children"):
            return httpx.Response(200, json={"value": [{
                "id": "theirs!6", "name": "2024", "folder": {},
                "parentReference": {"driveId": "theirs", "path": "/drive/root:/Owner/Family"}}]})
        if "/shares/" in path:
            if path.endswith("/shares/u!aHR0cHM6Ly8xZHJ2Lm1zL2YvZmlsZQ/driveItem"):
                return httpx.Response(200, json={"id": "theirs!8", "name": "doc.txt", "file": {},
                                                 "parentReference": {"driveId": "theirs"}})
            if path.endswith("/shares/u!aHR0cHM6Ly8xZHJ2Lm1zL2YvZ29uZQ/driveItem"):
                return httpx.Response(403)
            return httpx.Response(200, json={"id": "theirs!5", "name": "Family", "folder": {},
                                             "parentReference": {"driveId": "theirs"}})
        return httpx.Response(404)

    graph = GraphSource(Token(), client=httpx.Client(transport=httpx.MockTransport(handler)))
    family = {"id": "theirs!5", "name": "Family", "drive_id": "theirs",
              "path": "/Shared with me/Family", "shared": True}
    assert graph.list_folders() == [
        {"id": "theirs!5", "name": "Family", "drive_id": "theirs", "path": "/Family", "shared": True},
        {"id": "mine!1", "name": "Pictures", "drive_id": "mine", "path": "/Pictures"}]
    assert graph.shared_folders() == [family]
    assert graph.list_folders("theirs!5", "theirs", "/Shared with me/Family") == [
        {"id": "theirs!6", "name": "2024", "drive_id": "theirs", "path": "/Shared with me/Family/2024"}]
    assert graph.resolve_share("https://1drv.ms/f/share") == family
    with pytest.raises(ValueError, match="https"):
        graph.resolve_share("http://1drv.ms/f/share")
    with pytest.raises(ValueError, match="folder"):
        graph.resolve_share("https://1drv.ms/f/file")
    assert all(r.method == "GET" for r in requests)

    with TestClient(create_app(Auth(Path("."), app=FakeMsal()), graph)) as client:
        assert client.get("/internal/folders?shared=true").json() == {"folders": [family]}
        assert client.get("/internal/shared-folder",
                          params={"url": "https://1drv.ms/f/share"}).json() == {"folder": family}
        assert client.get("/internal/shared-folder", params={"url": "ftp://x"}).status_code == 422
        assert client.get("/internal/shared-folder",
                          params={"url": "https://1drv.ms/f/gone"}).status_code == 404


def test_shared_listing_combines_all_pages_and_preserves_same_named_folders():
    requests = []

    def shared(drive, item_id, user=None, **extra):
        remote = {"id": item_id, "name": "Photos", "folder": {},
                  "parentReference": {"driveId": drive}}
        if user:
            remote["shared"] = {"sharedBy": {"user": {"displayName": user}}}
        return {"id": "shortcut-" + item_id, "name": "Photos", "remoteItem": remote, **extra}

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path.endswith("/sharedWithMe"):
            assert request.url.params["allowexternal"] == "true"
            return httpx.Response(200, json={
                "value": [shared("alice", "1", "Alice", folder={})],
                "@odata.nextLink": BASE + "/shared-page-2"})
        if path.endswith("/shared-page-2"):
            return httpx.Response(200, json={"value": [
                shared("bob", "1", "Bob"), shared("alice", "2", "Alice")]})
        if path.endswith("/root/children"):
            return httpx.Response(200, json={
                "value": [shared("alice", "1"),
                          {"id": "mine", "name": "Photos", "folder": {}}],
                "@odata.nextLink": BASE + "/shortcuts-page-2"})
        if path.endswith("/shortcuts-page-2"):
            return httpx.Response(200, json={"value": [
                shared("carol", "1"), shared("unknown", "1")]})
        if path.endswith("/drives/carol/items/1"):
            return httpx.Response(200, json={
                "shared": {"owner": {"user": {"email": "carol@example.test"}}}})
        if path.endswith("/drives/unknown/items/1"):
            return httpx.Response(403)
        return httpx.Response(404)

    graph = GraphSource(Token(), client=httpx.Client(transport=httpx.MockTransport(handler)))
    folders = graph.shared_folders()
    assert [(f["drive_id"], f["id"], f.get("shared_from")) for f in folders] == [
        ("alice", "1", "Alice"), ("bob", "1", "Bob"), ("alice", "2", "Alice"),
        ("carol", "1", "carol@example.test"), ("unknown", "1", None)]
    assert all(f["name"] == "Photos" and f["path"] == "/Shared with me/Photos" for f in folders)
    assert all(r.method == "GET" for r in requests)


def test_shared_owner_lookup_does_not_hide_service_failures():
    def handler(request):
        if request.url.path.endswith("/sharedWithMe"):
            return httpx.Response(200, json={"value": []})
        if request.url.path.endswith("/root/children"):
            return httpx.Response(200, json={"value": [{
                "id": "shortcut", "remoteItem": {"id": "folder", "folder": {},
                                               "parentReference": {"driveId": "owner"}}}]})
        return httpx.Response(503)

    graph = GraphSource(Token(), client=httpx.Client(transport=httpx.MockTransport(handler)), retries=0)
    with pytest.raises(httpx.HTTPStatusError):
        graph.shared_folders()


def test_sync_now_wakes_the_poll_wait(library):
    root, path, db = library
    service = SyncService(None, root=root, db_path=path)
    cycles = threading.Semaphore(0)

    def run_once():
        service.settings = {"sync.poll_minutes": 60}
        cycles.release()
        return True

    service.run_once = run_once
    with TestClient(create_app(service=service)) as client:
        assert cycles.acquire(timeout=3)
        assert client.post("/internal/sync").status_code == 202
        assert cycles.acquire(timeout=3)
