import contextlib
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .constants import SCHEMA_VERSION
from .store import data_root

TABLES = {
    "api": {"users", "junk_decision_log", "labels", "photo_label_reviews", "people", "cluster_person",
            "face_overrides", "face_labels", "face_label_rejections", "face_suggestion_reviews", "face_suggestion_undo",
            "face_correction_events", "face_check_events", "face_proposal_events", "face_blind_events",
            "face_blind_name_applications", "face_blind_redo_events", "face_batch_label_events", "photo_people",
            "albums", "album_photos", "settings", "duplicate_feedback", "duplicate_retries", "group_replay_answers",
            "suggestions", "suggestion_events"},
    "suggestion_agent": {"suggestion_events", "suggestion_work", "suggestion_dispatches"},
    "sync": {"auth_state", "source_items"},
    "worker": {"photo_labels", "photo_label_predictions", "dup_group_members", "faces", "face_clusters",
               "vec_photos", "vec_faces", "stage_runs", "stage_outcome_counts", "duplicate_evaluations",
               "face_named_predictions", "group_replay_suggestions", "group_replay_cursor"},
}
PHOTO_COLUMNS = {
    "sync": {"original_state", "purged_at"},
    "api": {"decision", "decided_at"},
    "worker": {"width", "height", "orientation", "taken_at_local", "taken_at_utc",
               "taken_at_source", "lat", "lon", "country", "region", "city",
               "camera_make", "camera_model", "phash", "sharpness", "junk_score",
               "junk_reason", "junk_tier", "junk_tiered_at", "thumbs_ready_at"},
}
SOURCE_COLUMNS = {
    "api": {"enabled", "path"},
    "sync": {"phase", "delta_token", "items_seen", "last_synced_at",
             "consecutive_failures", "last_error"},
    "worker": set(),
}
LABEL_TIME_TRIGGERS = {
    "label_time_face_insert", "label_time_face_move",
    "label_time_cluster_insert", "label_time_cluster_update", "label_time_cluster_delete",
    "label_time_override_insert", "label_time_override_update", "label_time_override_delete",
    "label_time_confirmation_insert", "label_time_confirmation_update", "label_time_person_named",
}
ACTIVITY_TRIGGERS = {
    "activity_ingest", "activity_photo", "activity_decision", "activity_category", "activity_face_insert", "activity_face_update",
    "activity_tag_insert", "activity_tag_delete", "activity_album_insert", "activity_album_delete",
}


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def face_feedback_enabled(db):
    return db.execute("SELECT 1 FROM settings WHERE key='feedback.face_v1' AND value='true'").fetchone() is not None


def connect(role: str, path: str | Path | None = None, *, check_version: bool = True,
            check_same_thread: bool = True, cache_size_kib: int | None = None) -> sqlite3.Connection:
    if role not in (*TABLES, "migrate"):
        raise ValueError("Unknown database role")
    # check_same_thread=False only for callers that never use the connection concurrently.
    db = sqlite3.connect(path or data_root() / "db" / "photos.sqlite", timeout=5, isolation_level=None,
                         check_same_thread=check_same_thread)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA busy_timeout=5000")
    db.execute("PRAGMA recursive_triggers=ON")
    db.execute("PRAGMA journal_mode=WAL")
    if cache_size_kib is not None:
        db.execute(f"PRAGMA cache_size={-cache_size_kib:d}")
    import sqlite_vec
    db.enable_load_extension(True)
    sqlite_vec.load(db)
    db.enable_load_extension(False)
    if check_version:
        version = db.execute("SELECT max(version) FROM schema_migrations").fetchone()[0]
        if version != SCHEMA_VERSION:
            db.close()
            raise RuntimeError(f"Schema mismatch: expected {SCHEMA_VERSION}, got {version}")
    if role != "migrate":
        # Older SQLite versions authorize sqlite-vec's schema declaration as a
        # sqlite_master write when a virtual table is first connected.
        for table in ("vec_photos", "vec_faces"):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                db.execute(f"SELECT * FROM {table} LIMIT 0").fetchall()

        def authorize(action, table, column, database, origin):
            if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                if role == "suggestion_agent" and action == sqlite3.SQLITE_DELETE:
                    return sqlite3.SQLITE_DENY
                if table == "face_label_times" and origin in LABEL_TIME_TRIGGERS:
                    return sqlite3.SQLITE_OK
                if table == "photo_face_confirmations" and role == "api":
                    if action == sqlite3.SQLITE_INSERT or (action == sqlite3.SQLITE_UPDATE and column == "superseded_at"
                            and origin in {"photo_face_label_updated", "photo_face_label_removed"}):
                        return sqlite3.SQLITE_OK
                if (table, column, action) == ("photos", "library_updated_at", sqlite3.SQLITE_UPDATE) and origin in ACTIVITY_TRIGGERS:
                    return sqlite3.SQLITE_OK
                if table == "service_status" and role != "suggestion_agent":
                    return sqlite3.SQLITE_OK
                if table in TABLES[role]:
                    return sqlite3.SQLITE_OK
                if role == "worker" and table.startswith(("vec_photos_", "vec_faces_")):
                    return sqlite3.SQLITE_OK
                if action == sqlite3.SQLITE_INSERT and (role, table) in (("sync", "photos"), ("api", "sources")):
                    return sqlite3.SQLITE_OK
                if action == sqlite3.SQLITE_UPDATE and column in (
                    PHOTO_COLUMNS.get(role, set()) if table == "photos" else SOURCE_COLUMNS.get(role, set()) if table == "sources" else set()
                ):
                    return sqlite3.SQLITE_OK
                return sqlite3.SQLITE_DENY
            if action in {
                sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_DROP_TABLE,
                sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_CREATE_INDEX,
                sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_CREATE_TRIGGER,
                sqlite3.SQLITE_DROP_TRIGGER, sqlite3.SQLITE_CREATE_VIEW,
                sqlite3.SQLITE_DROP_VIEW, sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH,
                sqlite3.SQLITE_CREATE_VTABLE, sqlite3.SQLITE_DROP_VTABLE,
            }:
                return sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_PRAGMA and column is not None:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        # Triggers enforce row-partitioned ownership and shared-table insert boundaries.
        db.create_function("photohost_role", 0, lambda: role)
        db.set_authorizer(authorize)
    else:
        db.create_function("photohost_role", 0, lambda: "migrate")
    return db


@contextlib.contextmanager
def transaction(db: sqlite3.Connection):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield db
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
