import sqlite3
from pathlib import Path

import pytest

from contracts import connect, original_path, thumbnail_path, transaction, utcnow
from contracts.migrate import migrate, needs_migration


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "photos.sqlite"
    migrate(path)
    return path


def insert_photo(db):
    return db.execute(
        "INSERT INTO photos(owner_id,sha256,ext,bytes,ingested_at) VALUES (1,?,'jpg',100,?)",
        ("a" * 64, utcnow()),
    ).lastrowid


def test_migration_idempotency_and_connection_flags(database):
    migrate(database)
    db = connect("api", database)
    assert db.execute("SELECT count(*) FROM users").fetchone()[0] == 1
    assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_migration_refuses_database_newer_than_code(database):
    db = sqlite3.connect(database)
    db.execute("INSERT INTO schema_migrations VALUES (999, ?)", (utcnow(),))
    db.commit()
    db.close()
    with pytest.raises(RuntimeError, match=r"\[999\]"):
        migrate(database)
    with pytest.raises(RuntimeError, match=r"\[999\]"):
        needs_migration(database)


def test_overlap_preflight_requires_every_migration_without_applying_one(database):
    assert not needs_migration(database)
    with sqlite3.connect(database) as db:
        db.execute("DELETE FROM schema_migrations WHERE version=2")
    assert needs_migration(database)
    assert needs_migration(database)
    missing = database.with_name("absent.sqlite")
    assert needs_migration(missing) and not missing.exists()


def test_failure_family_upgrade_coalesces_only_failed_counts_without_losing_history(database):
    hour = "2026-01-02T03:00:00Z"
    later = "2026-01-02T04:00:00Z"
    a, b = "group:4:face-model:1:config-a:dependencies", "group:4:face-model:1:config-b:dependencies"
    fk = "IntegrityError:foreign_key"
    rows = [
        (hour, "group", a, "failed", fk, 2),
        (hour, "group", b, "failed", fk, 3),
        (hour, "group", "group:4", "failed", fk, 1),
        (hour, "group", b + ":continuation", "failed", "Interrupted", 4),
        (hour, "group", a, "failed", "Interrupted", 2),
        (later, "group", b, "failed", fk, 7),
        (hour, "group", "group:5:config", "failed", fk, 1),
        (hour, "group", a, "done", "", 8),
        (hour, "group", b, "done", "", 9),
        (hour, "group", b, "skipped", "", 2),
        (hour, "metadata", "metadata:1", "failed", "ValueError", 1),
        (hour, "embed", "legacy", "failed", "Interrupted", 1),
    ]
    with connect("migrate", database) as db:
        photo = insert_photo(db)
        db.execute("INSERT INTO stage_runs VALUES (?,'group',?,'done',1,NULL,NULL,?)", (photo, b, hour))
        db.executemany("INSERT INTO stage_outcome_counts VALUES (?,?,?,?,?,?)", rows)
        db.execute("DELETE FROM schema_migrations WHERE version=20")
    expected = [
        (hour, "group", "group:4", "failed", fk, 6),
        (hour, "group", "group:4", "failed", "Interrupted", 6),
        (later, "group", "group:4", "failed", fk, 7),
        (hour, "group", "group:5", "failed", fk, 1),
        *rows[7:],
    ]
    for _ in range(2):
        migrate(database)
        with connect("migrate", database) as db:
            actual = [tuple(r) for r in db.execute("SELECT * FROM stage_outcome_counts")]
            assert sorted(actual) == sorted(expected)
            assert sum(r[-1] for r in actual) == sum(r[-1] for r in rows)
            assert tuple(db.execute("SELECT version,status,attempts FROM stage_runs").fetchone()) == (b, "done", 1)


def test_face_label_upgrade_quarantines_inferences_and_keeps_explicit_overrides(database):
    db = connect("migrate", database)
    photo = insert_photo(db)
    now = utcnow()
    db.execute("INSERT INTO people(id,owner_id,name,created_at) VALUES (1,1,'Alex',?)", (now,))
    db.execute("INSERT INTO face_clusters VALUES (1,'model',?)", (now,))
    db.executemany("INSERT INTO faces VALUES (?,?,0,0,0.5,0.5,0.9,1,'model')",
                   [(1, photo), (2, photo)])
    db.execute("INSERT INTO face_overrides VALUES (2,1)")
    db.execute("DROP TRIGGER photo_face_label_updated")
    db.execute("DROP TRIGGER photo_face_label_removed")
    db.execute("DROP TABLE photo_face_confirmations")
    db.execute("DROP TABLE face_batch_label_events")
    db.execute("DELETE FROM schema_migrations WHERE version IN (3,28,29,33)")
    db.execute("ALTER TABLE face_labels DROP COLUMN verified")
    db.executemany("INSERT INTO face_labels VALUES (?,1,?)", [(1, now), (2, now)])
    db.close()
    migrate(database)
    db = connect("migrate", database)
    assert [tuple(row) for row in db.execute(
        "SELECT face_id,person_id,verified FROM face_labels ORDER BY face_id")] == [(1, 1, 0), (2, 1, 1)]
    assert not db.execute("SELECT 1 FROM face_batch_label_events").fetchone()
    assert not db.execute("SELECT 1 FROM photo_face_confirmations").fetchone()
    db.close()


def test_migration_upgrades_only_unedited_default_label_prompts(database):
    db = sqlite3.connect(database)
    db.execute("UPDATE labels SET prompts='[\"a photo of pets\"]' WHERE name='pets'")
    db.execute("UPDATE labels SET prompts='[\"my own prompt\"]' WHERE name='food'")
    db.execute("DELETE FROM labels WHERE name='kids'")
    db.commit()
    db.close()
    migrate(database)
    db = sqlite3.connect(database)
    prompts = dict(db.execute("SELECT name,prompts FROM labels"))
    assert "a photo of a dog" in prompts["pets"]
    assert prompts["food"] == '["my own prompt"]'
    assert "a photo of a baby" in prompts["kids"]


@pytest.mark.parametrize("role,sql", [
    ("api", "UPDATE photos SET original_state='purged'"),
    ("sync", "UPDATE photos SET decision='junk'"),
    ("worker", "UPDATE photos SET decision='keep'"),
    ("api", "DELETE FROM photos"),
    ("worker", "INSERT INTO settings VALUES ('attack','1','now')"),
    ("sync", "DROP TABLE photos"),
    ("api", "PRAGMA foreign_keys=OFF"),
])
def test_column_and_ddl_ownership(database, role, sql):
    db = connect(role, database)
    with pytest.raises(sqlite3.DatabaseError):
        db.execute(sql)


def test_shared_insert_and_heartbeat_guards(database):
    db = connect("sync", database)
    with pytest.raises(sqlite3.IntegrityError, match="foreign-owned"):
        db.execute(
            "INSERT INTO photos(owner_id,sha256,ext,bytes,ingested_at,decision) VALUES (1,?,'jpg',1,?,'keep')",
            ("b" * 64, utcnow()),
        )
    with pytest.raises(sqlite3.IntegrityError, match="foreign service"):
        db.execute("INSERT INTO service_status VALUES ('api',?,'running',NULL)", (utcnow(),))
    db.execute("INSERT INTO service_status VALUES ('sync',?,'running',NULL)", (utcnow(),))
    api = connect("api", database)
    with pytest.raises(sqlite3.IntegrityError):
        api.execute("DELETE FROM service_status WHERE service='sync'")
    with pytest.raises(sqlite3.IntegrityError, match="foreign-owned"):
        api.execute("INSERT INTO sources(owner_id,kind,drive_id,folder_item_id,path,added_at,phase) VALUES (1,'onedrive','d','f','/',?,'live')", (utcnow(),))


def test_generated_visibility_grace_and_restoration(database):
    sync = connect("sync", database)
    photo_id = insert_photo(sync)
    worker = connect("worker", database)
    worker.execute("UPDATE photos SET junk_tier='auto',junk_tiered_at='2000-01-01T00:00:00Z'")
    assert sync.execute("SELECT photo_id FROM v_purge_due").fetchone()[0] == photo_id
    sync.execute("UPDATE photos SET original_state='purged',purged_at=?", (utcnow(),))
    api = connect("api", database)
    api.execute("UPDATE photos SET decision='keep',decided_at=?", (utcnow(),))
    assert api.execute("SELECT visibility FROM photos").fetchone()[0] == "active"
    assert api.execute("SELECT photo_id FROM v_restore_due").fetchone()[0] == photo_id


def test_replace_cannot_destroy_foreign_owned_photo_state(database):
    sync = connect("sync", database)
    insert_photo(sync)
    api = connect("api", database)
    api.execute("UPDATE photos SET decision='keep'")
    with pytest.raises(sqlite3.DatabaseError):
        sync.execute(
            "INSERT OR REPLACE INTO photos(owner_id,sha256,ext,bytes,ingested_at) VALUES (1,?,'jpg',100,?)",
            ("a" * 64, utcnow()),
        )
    assert api.execute("SELECT decision FROM photos").fetchone()[0] == "keep"


def test_people_overrides_survive_clusters(database):
    db = connect("migrate", database)
    photo = insert_photo(db)
    db.execute("INSERT INTO face_clusters VALUES (1,'model',?)", (utcnow(),))
    db.execute("INSERT INTO faces VALUES (1,?,0,0,0.5,0.5,0.9,1,'model')", (photo,))
    assert db.execute("SELECT cluster_id FROM v_people").fetchone()[0] == 1
    db.execute("INSERT INTO people(id,owner_id,name,created_at) VALUES (1,1,'Alex',?)", (utcnow(),))
    db.execute("INSERT INTO cluster_person VALUES (1,1)")
    assert db.execute("SELECT person_id FROM v_face_person").fetchone()[0] == 1
    db.execute("INSERT INTO face_overrides VALUES (1,NULL)")
    assert db.execute("SELECT person_id FROM v_face_person").fetchone()[0] is None
    assert not db.execute("SELECT 1 FROM v_people WHERE cluster_id IS NOT NULL").fetchone()


def test_label_times_track_worker_assignments_but_not_unrelated_changes(database):
    seed = connect("migrate", database)
    photo = insert_photo(seed)
    seed.executemany("INSERT INTO face_clusters VALUES (?,'model',?)", [(1, utcnow()), (2, utcnow())])
    seed.execute("INSERT INTO people(id,owner_id,name,created_at) VALUES (1,1,'Alex',?)", (utcnow(),))
    seed.execute("INSERT INTO cluster_person VALUES (1,1)")
    worker = connect("worker", database)
    worker.execute("INSERT INTO faces VALUES (1,?,0,0,.5,.5,.9,2,'model')", (photo,))
    seed.execute("UPDATE face_label_times SET labeled_at='2000'")
    worker.execute("UPDATE faces SET cluster_id=1 WHERE id=1")
    assert seed.execute("SELECT labeled_at FROM face_label_times").fetchone()[0] > "2000"
    seed.execute("UPDATE face_label_times SET labeled_at='2000'")
    worker.execute("UPDATE faces SET cluster_id=1,det_score=.95 WHERE id=1")
    assert seed.execute("SELECT labeled_at FROM face_label_times").fetchone()[0] == "2000"
    api = connect("api", database)
    api.execute("INSERT INTO face_overrides VALUES (1,1)")
    seed.execute("UPDATE face_label_times SET labeled_at='2000'")
    worker.execute("UPDATE faces SET cluster_id=2 WHERE id=1")
    assert seed.execute("SELECT labeled_at FROM face_label_times").fetchone()[0] == "2000"
    api.execute("DELETE FROM face_overrides WHERE face_id=1")
    assert seed.execute("SELECT labeled_at FROM face_label_times").fetchone()[0] > "2000"
    assert seed.execute("SELECT count(*) FROM face_labels").fetchone()[0] == 0
    for role in ("api", "sync", "worker"):
        with connect(role, database) as db:
            with pytest.raises(sqlite3.DatabaseError, match="authorized"):
                db.execute("UPDATE face_label_times SET labeled_at='future'")


def test_library_update_time_tracks_real_edits_not_worker_retries(database):
    with connect("migrate", database) as seed, connect("sync", database) as sync, \
            connect("worker", database) as worker, connect("api", database) as api:
        pid = insert_photo(sync)
        seed.execute("INSERT INTO people VALUES (1,1,'Example',NULL,0,?)", (utcnow(),))
        seed.execute("INSERT INTO albums VALUES (1,1,'Example',NULL,?)", (utcnow(),))
        old = "2001-01-01T00:00:00.000Z"
        def stamp():
            return seed.execute("SELECT library_updated_at FROM photos WHERE id=?", (pid,)).fetchone()[0]
        for role, sql in [
            (worker, "UPDATE photos SET junk_tier='triage' WHERE id=?"),
            (api, "INSERT OR IGNORE INTO album_photos VALUES (1,?,0)"),
            (api, "DELETE FROM album_photos WHERE photo_id=?"),
            (api, "INSERT INTO photo_people VALUES (?,1,'2024-06-01T00:00:00Z')"),
            (api, "DELETE FROM photo_people WHERE photo_id=?"),
            (sync, "UPDATE photos SET original_state='purged' WHERE id=?"),
        ]:
            seed.execute("UPDATE photos SET library_updated_at=?", (old,))
            role.execute(sql, (pid,))
            assert stamp() > old
        seed.execute("UPDATE photos SET library_updated_at=?", (old,))
        worker.execute("UPDATE photos SET junk_tier='triage',junk_score=.6 WHERE id=?", (pid,))
        assert stamp() == old
        for role in (api, worker, sync):
            with pytest.raises(sqlite3.DatabaseError, match="authorized"):
                role.execute("UPDATE photos SET library_updated_at=?", (old,))


def test_library_activity_upgrade_uses_recorded_history_not_migration_time(database):
    with connect("migrate", database) as db:
        for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type='trigger' "
                                  "AND (name LIKE 'activity_%' OR name='guard_photo_insert_activity')").fetchall():
            db.execute(f'DROP TRIGGER "{name}"')
        db.execute("DROP INDEX ix_photos_added")
        db.execute("DROP INDEX ix_photos_updated")
        db.execute("ALTER TABLE photos DROP COLUMN library_updated_at")
        db.execute("DELETE FROM schema_migrations WHERE version=32")
        db.executemany("INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at) "
                       "VALUES (?,1,?,'jpg',100,'2000-01-01T00:00:00Z')", [(1, 'a'*64), (2, 'b'*64)])
        db.execute("INSERT INTO junk_decision_log(photo_id,decision,decided_at) "
                   "VALUES (2,'cleared','2003-01-01T00:00:00Z')")
    migrate(database)
    with connect("api", database) as db:
        assert [r[0] for r in db.execute("SELECT library_updated_at FROM photos ORDER BY id")] == [
            "2000-01-01T00:00:00.000Z", "2003-01-01T00:00:00.000Z"]


def test_label_time_upgrade_preserves_known_dates_and_leaves_unknown_history_undated(database):
    db = connect("migrate", database)
    for row in db.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'label_time_%'").fetchall():
        db.execute(f'DROP TRIGGER "{row[0]}"')
    db.execute("DROP TABLE face_label_times")
    db.execute("DELETE FROM schema_migrations WHERE version=12")
    photo = insert_photo(db)
    db.execute("INSERT INTO face_clusters VALUES (1,'model',?)", (utcnow(),))
    db.execute("INSERT INTO people(id,owner_id,name,created_at) VALUES (1,1,'Alex',?)", (utcnow(),))
    db.execute("INSERT INTO cluster_person VALUES (1,1)")
    db.executemany("INSERT INTO faces VALUES (?,?,0,0,.5,.5,.9,1,'model')", [(i, photo) for i in (1, 2, 3)])
    db.execute("INSERT INTO face_labels VALUES (1,1,'2024-01-02T03:04:05Z',1)")
    db.execute("""INSERT INTO face_named_predictions VALUES
        (NULL,2,1,1,'model','matcher',.8,.4,.6,.05,'2024-02-01T00:00:00Z')""")
    db.close()
    migrate(database)
    with connect("migrate", database) as db:
        assert [tuple(r) for r in db.execute("SELECT * FROM face_label_times ORDER BY face_id")] == [
            (1, "2024-01-02T03:04:05.000Z"), (2, "2024-02-01T00:00:00.000Z")]


def test_vec_extension_and_worker_atomic_writes(database):
    import sqlite_vec
    sync = connect("sync", database)
    photo = insert_photo(sync)
    worker = connect("worker", database)
    values = [0.0] * 768
    values[0] = 1.0
    with transaction(worker):
        worker.execute("INSERT INTO vec_photos(photo_id,embedding) VALUES (?,?)",
                       (photo, sqlite_vec.serialize_float32(values)))
        worker.execute("INSERT INTO stage_runs VALUES (?,'embed','v1','done',1,NULL,NULL,?)",
                       (photo, utcnow()))
    assert worker.execute("SELECT count(*) FROM vec_photos").fetchone()[0] == 1
    with pytest.raises(RuntimeError):
        with transaction(worker):
            worker.execute("UPDATE photos SET width=42")
            raise RuntimeError("stage failed")
    assert worker.execute("SELECT width FROM photos").fetchone()[0] is None


@pytest.mark.parametrize("role", ["api", "sync", "worker"])
def test_fresh_connections_read_vector_tables_without_relaxing_ownership(database, role):
    db = connect(role, database)
    for table in ("vec_photos", "vec_faces"):
        assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    if role != "worker":
        with pytest.raises(sqlite3.DatabaseError):
            db.execute("INSERT INTO vec_photos(photo_id,embedding) VALUES (1,x'00')")


def test_content_store_paths_cannot_escape(tmp_path):
    assert original_path("a" * 64, "jpg", tmp_path) == tmp_path / "originals" / "aa" / "aa" / ("a" * 64 + ".jpg")
    assert thumbnail_path("b" * 64, 256, tmp_path).is_relative_to(tmp_path)
    for bad in ("../escape", "A" * 64, "0" * 63):
        with pytest.raises(ValueError):
            original_path(bad, "jpg", tmp_path)
    with pytest.raises(ValueError):
        original_path("a" * 64, "../jpg", tmp_path)


def test_face_check_upgrade_preserves_correction_history_and_append_only_guards(database):
    db = connect("migrate", database)
    photo = insert_photo(db)
    db.execute("INSERT INTO faces VALUES (1,?,0,0,0.5,0.5,0.9,NULL,'model')", (photo,))
    # Rewind to schema 10: correction sources were picker/unspecified only.
    db.executescript("""
        DROP TABLE face_check_events;
        DROP TABLE face_correction_events;
        CREATE TABLE face_correction_events (
          id INTEGER PRIMARY KEY, face_id INTEGER NOT NULL REFERENCES faces(id),
          source TEXT NOT NULL CHECK(source IN ('picker_v1','unspecified')),
          prior_person_id INTEGER, new_person_id INTEGER,
          prior_basis TEXT NOT NULL CHECK(prior_basis IN ('verified_label','override','cluster_mapping','unassigned')),
          prediction_id INTEGER REFERENCES face_named_predictions(id), reviewed_at TEXT NOT NULL) STRICT;
        CREATE TRIGGER face_correction_events_no_update BEFORE UPDATE ON face_correction_events
        BEGIN SELECT RAISE(ABORT,'face corrections are append-only'); END;
        CREATE TRIGGER face_correction_events_no_delete BEFORE DELETE ON face_correction_events
        BEGIN SELECT RAISE(ABORT,'face corrections are append-only'); END;
        INSERT INTO face_correction_events VALUES (7,1,'picker_v1',3,NULL,'cluster_mapping',NULL,'then');
        DELETE FROM schema_migrations WHERE version=11;
    """)
    db.close()
    migrate(database)
    db = connect("api", database)
    assert [tuple(r) for r in db.execute("SELECT * FROM face_correction_events")] == [
        (7, 1, "picker_v1", 3, None, "cluster_mapping", None, "then")]
    db.execute("INSERT INTO face_correction_events VALUES (NULL,1,'face_check_v1',NULL,NULL,'unassigned',NULL,'now')")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute("DELETE FROM face_correction_events WHERE id=7")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute("UPDATE face_correction_events SET source='unspecified'")
    # Exposure, skip and dismissal are distinct events with surface-specific shapes.
    db.execute("INSERT INTO face_check_events(study,owner_id,event,surface,created_at) VALUES ('face_check_v1',1,'dismissed','banner','now')")
    for event, surface, face in [("dismissed", "page", 1), ("response", "page", 1), ("skipped", "banner", None)]:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO face_check_events(study,owner_id,event,surface,face_id,sample_rank,created_at) "
                       "VALUES ('face_check_v1',1,?,?,?,'r','now')", (event, surface, face))
    db.close()


def test_feedback_strata_upgrade_keeps_existing_events_unlabelled(database):
    db = connect("migrate", database)
    db.executescript("""
        ALTER TABLE face_check_events DROP COLUMN rival_cosine;
        ALTER TABLE face_check_events DROP COLUMN rival_person_id;
        DELETE FROM schema_migrations WHERE version=27;
        DROP TRIGGER face_check_events_priority;
        ALTER TABLE face_check_events DROP COLUMN priority;
        DELETE FROM schema_migrations WHERE version=18;
        DROP TRIGGER face_check_events_arm;
        ALTER TABLE face_check_events DROP COLUMN arm;
        ALTER TABLE face_check_events DROP COLUMN margin;
        ALTER TABLE face_check_events DROP COLUMN selector;
        ALTER TABLE duplicate_feedback DROP COLUMN candidate_decision;
        ALTER TABLE duplicate_feedback DROP COLUMN keeper_decision;
        DELETE FROM schema_migrations WHERE version=13;
        INSERT INTO face_check_events(study,owner_id,event,surface,created_at)
          VALUES ('face_check_v1',1,'dismissed','banner','then');
    """)
    db.close()
    migrate(database)
    with connect("migrate", database) as db:
        # Rows from before the arms existed stay NULL rather than being guessed as uniform.
        assert tuple(db.execute("SELECT event,arm,margin,selector,rival_person_id,rival_cosine FROM face_check_events").fetchone()) == (
            "dismissed", None, None, None, None, None)
        assert db.execute("SELECT priority FROM face_check_events").fetchone()[0] == 0
        assert {"candidate_decision", "keeper_decision"} <= {
            r[1] for r in db.execute("PRAGMA table_info(duplicate_feedback)")}
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("UPDATE face_check_events SET arm='uniform'")