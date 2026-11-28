import json
import logging
import sqlite3
from types import SimpleNamespace

import numpy as np
import pytest

from contracts import transaction
from worker import __main__ as cli
from worker import pipeline
from worker.grouping import MAX_FACE_BATCH
from worker.models import FACE_VERSION
from worker.pipeline import Worker


def test_group_backlogs_have_bounded_commits_and_converge_when_stages_current(store):
    _, seed, db, worker, add, clock = store
    photo_id, _ = add()
    for stage in ("metadata", "phash", "embed", "faces", "group"):
        assert worker.run_stage(photo_id, stage) == "done"
    assert not worker.eligible(photo_id, "group")
    image_vector = worker.models.embed(None).tobytes()
    face_vector = np.zeros(512, dtype="<f4")
    face_vector[0] = 1
    photo = db.execute("SELECT * FROM photos WHERE id=?", (photo_id,)).fetchone()
    with transaction(seed):
        for i in range(129):
            other = seed.execute(
                """INSERT INTO photos(owner_id,sha256,ext,bytes,ingested_at,
                   taken_at_local,phash,width,height,sharpness)
                   VALUES (1,?,'jpg',1,?,?,?,?,?,?)""",
                (f"{i:064x}", clock(), photo["taken_at_local"], photo["phash"], 96, 64, 0)).lastrowid
            seed.execute("INSERT INTO vec_photos(photo_id,embedding) VALUES (?,?)", (other, image_vector))
            seed.execute(
                "INSERT INTO stage_runs(photo_id,stage,version,status,updated_at) VALUES (?,'classify',?,'done',?)",
                (other, worker.versions["classify"], clock()))
        for i in range(260):
            face = seed.execute(
                """INSERT INTO faces(photo_id,x,y,w,h,det_score,model_version)
                   VALUES (?,.1,.1,.2,.2,.99,?)""", (photo_id, FACE_VERSION)).lastrowid
            seed.execute("INSERT INTO vec_faces(face_id,embedding) VALUES (?,?)", (face, face_vector.tobytes()))

    # All stored group rows are current, but the cached face backlog must still be found.
    assert db.execute("SELECT version FROM stage_runs WHERE stage='group'").fetchone()[0] == worker.versions["group"]
    assert worker.eligible(photo_id, "group")
    counts = []
    for _ in range(4):
        if not worker.eligible(photo_id, "group"):
            break
        before = db.total_changes
        assert worker.run_stage(photo_id, "group") == "done"
        assert db.total_changes - before <= 500
        counts.append(db.execute("SELECT count(*) FROM faces WHERE cluster_id IS NOT NULL").fetchone()[0])
    assert counts == [MAX_FACE_BATCH, 2 * MAX_FACE_BATCH, 260]
    assert not worker.eligible(photo_id, "group")
    assert db.execute("SELECT count(*) FROM dup_group_members").fetchone()[0] == 130
    assert db.execute("SELECT count(DISTINCT group_id) FROM dup_group_members").fetchone()[0] == 1
    assert db.execute("SELECT sum(suggested_keeper) FROM dup_group_members").fetchone()[0] == 1


def test_heartbeat_only_database_failure_is_logged(monkeypatch, caplog):
    calls = []
    def fail(statement, *parameters):
        raise sqlite3.OperationalError("heartbeat-only disk error")
    db = SimpleNamespace(execute=fail, close=lambda: calls.append("closed"))
    monkeypatch.setattr(cli, "connect", lambda *args: db)
    waits = iter((False, True))
    stop = SimpleNamespace(wait=lambda seconds: next(waits))
    with caplog.at_level(logging.ERROR):
        cli.pulse(stop, "unused.sqlite")
    assert "Worker heartbeat update failed" in caplog.text
    assert "heartbeat-only disk error" in caplog.text
    assert calls == ["closed"]


def test_heartbeat_retries_status_write_after_writer_releases(store, monkeypatch, caplog):
    _, seed, db, worker, _, clock = store
    worker.heartbeat("paused", {"previous": True})
    before = tuple(db.execute("SELECT * FROM service_status WHERE service='worker'").fetchone())
    sleeps = []

    def release(delay):
        sleeps.append(delay)
        assert not db.in_transaction
        assert tuple(db.execute("SELECT * FROM service_status WHERE service='worker'").fetchone()) == before
        seed.execute("ROLLBACK")
        clock.value = "2026-01-02T03:05:05Z"

    monkeypatch.setattr(pipeline.time, "sleep", release)
    seed.execute("BEGIN IMMEDIATE")
    try:
        with caplog.at_level(logging.INFO):
            assert worker.heartbeat("running", {"done": 2}) is True
    finally:
        if seed.in_transaction:
            seed.execute("ROLLBACK")
    assert sleeps == [.1]
    assert tuple(db.execute("SELECT heartbeat_at,state,detail FROM service_status WHERE service='worker'").fetchone()) == (
        clock(), "running", json.dumps({"done": 2}))
    assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert not db.in_transaction
    assert "Worker heartbeat contention (attempt 1/3, sqlite_code=5)" in caplog.text
    assert "Worker heartbeat recovered after 2 attempts" in caplog.text


@pytest.mark.parametrize("once", [False, True])
def test_cli_final_heartbeat_contention_preserves_stage_and_recovers(store, monkeypatch, caplog, once):
    root, seed, db, worker, add, clock = store
    photo, _ = add()
    sleeps, outcomes, stops, prior_status = [], [], [], []
    monkeypatch.setattr(pipeline.time, "sleep", sleeps.append)
    monkeypatch.setattr(cli, "low_priority", lambda: None)
    monkeypatch.setattr(cli.signal, "signal", lambda *args: None)

    def heartbeat_thread(**kwargs):
        stops.append(kwargs["args"][0])
        return SimpleNamespace(start=lambda: None, join=lambda **kwargs: None)

    monkeypatch.setattr(cli.threading, "Thread", heartbeat_thread)

    def shadow(*args, **kwargs):
        if not prior_status:
            prior_status.append(tuple(db.execute("SELECT * FROM service_status WHERE service='worker'").fetchone()))
            seed.execute("BEGIN IMMEDIATE")
        return 0

    monkeypatch.setattr(pipeline, "shadow_batch", shadow)

    def make_worker(**kwargs):
        current = Worker(**kwargs, models=worker.models, governor=worker.governor, clock=clock)
        cycle = current.cycle

        def run_cycle():
            outcome = cycle()
            outcomes.append(outcome)
            assert not current.db.in_transaction
            if len(outcomes) == 1:
                assert tuple(db.execute("SELECT * FROM service_status WHERE service='worker'").fetchone()) == prior_status[0]
                seed.execute("ROLLBACK")
                clock.value = "2026-01-02T03:06:05Z"
            else:
                stops[0].set()
            return outcome

        monkeypatch.setattr(current, "cycle", run_cycle)
        return current

    monkeypatch.setattr(cli, "Worker", make_worker)
    args = ["--root", str(root), "--batch-size", "1"]
    try:
        if once:
            with pytest.raises(sqlite3.OperationalError) as error:
                cli.main([*args, "--once"])
            assert error.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
            assert outcomes == []
            assert tuple(db.execute("SELECT * FROM service_status WHERE service='worker'").fetchone()) == prior_status[0]
        else:
            assert cli.main(args) == 0
            assert outcomes == [{"done": 1, "failed": 0, "skipped": 0}] * 2
            status = db.execute("SELECT * FROM service_status WHERE service='worker'").fetchone()
            assert status["heartbeat_at"] == clock()
            assert status["state"] == "running"
            assert json.loads(status["detail"]) == outcomes[-1]
    finally:
        if seed.in_transaction:
            seed.execute("ROLLBACK")
    assert sleeps == [.1, .2]
    assert "Worker heartbeat contention exhausted 3 attempts" in caplog.text
    assert ("failing required status update" if once else "deferring status update") in caplog.text
    assert db.execute("SELECT width FROM photos WHERE id=?", (photo,)).fetchone()[0] == 96
    assert tuple(db.execute(
        "SELECT status,attempts FROM stage_runs WHERE photo_id=? AND stage='metadata'", (photo,)).fetchone()) == ("done", 1)
    assert db.execute(
        "SELECT sum(count) FROM stage_outcome_counts WHERE stage='metadata' AND outcome='done'").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM stage_runs WHERE status='failed'").fetchone()[0] == 0


@pytest.mark.parametrize("tolerate", [False, True])
def test_heartbeat_non_contention_errors_are_not_retried_or_suppressed(store, monkeypatch, tolerate):
    _, seed, db, worker, _, _ = store
    worker.tolerate_heartbeat_contention = tolerate
    sleeps = []
    monkeypatch.setattr(pipeline.time, "sleep", sleeps.append)
    with pytest.raises(sqlite3.IntegrityError):
        worker.heartbeat(state=None)
    assert not db.in_transaction
    seed.execute("DROP TABLE service_status")
    with pytest.raises(sqlite3.OperationalError, match="no such table") as error:
        worker.heartbeat()
    assert error.value.sqlite_errorcode == sqlite3.SQLITE_ERROR
    assert not db.in_transaction

    def fail_clock():
        raise sqlite3.OperationalError("database is locked")

    # Text alone must not classify unrelated or synthetic errors as contention.
    monkeypatch.setattr(worker, "clock", fail_clock)
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        worker.heartbeat()
    assert not db.in_transaction
    assert sleeps == []


@pytest.mark.parametrize("shadow_failure", [False, True])
def test_cli_once_keeps_failure_outcomes_and_stage_rollback(store, monkeypatch, capsys, shadow_failure):
    root, _, db, worker, add, clock = store
    photo, _ = add()
    commits = []
    monkeypatch.setattr(cli, "low_priority", lambda: None)
    monkeypatch.setattr(cli.signal, "signal", lambda *args: None)
    monkeypatch.setattr(cli, "pulse", lambda *args: None)
    monkeypatch.setattr(pipeline, "shadow_batch", lambda *args, **kwargs: int(shadow_failure))

    def make_worker(**kwargs):
        current = Worker(**kwargs, models=worker.models, governor=worker.governor, clock=clock)
        if not shadow_failure:
            def compute(stage, photo, path):
                def commit(connection):
                    commits.append(stage)
                    connection.execute("UPDATE photos SET width=123 WHERE id=?", (photo["id"],))
                    raise RuntimeError("deliberate commit failure")
                return commit
            monkeypatch.setattr(current, "compute", compute)
        return current

    monkeypatch.setattr(cli, "Worker", make_worker)
    assert cli.main(["--once", "--root", str(root), "--batch-size", "1"]) == 1
    outcome = json.loads(capsys.readouterr().out)
    if shadow_failure:
        assert outcome == {"done": 1, "failed": 0, "skipped": 0, "shadow_errors": 1}
    else:
        assert outcome == {"done": 0, "failed": 1, "skipped": 0}
        assert commits == ["metadata"]
        assert db.execute("SELECT width FROM photos WHERE id=?", (photo,)).fetchone()[0] is None
        assert tuple(db.execute(
            "SELECT status,attempts FROM stage_runs WHERE photo_id=? AND stage='metadata'", (photo,)).fetchone()) == ("failed", 1)
