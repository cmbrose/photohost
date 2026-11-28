"""A slow database request must not stall unrelated requests served by the same process."""

import asyncio
import contextlib
import inspect
import socket
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
import uvicorn
from fastapi.routing import APIRoute

from api.app import API, DB, RequestSlots, create_app, database, unqueued_database
from contracts import connect, utcnow
from contracts.migrate import migrate

# Runs until interrupted; used as a stand-in for a pathological query plan.
RUNAWAY = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) SELECT count(*) FROM c"
PROMPT = 1.0


@pytest.fixture
def served(tmp_path):
    database_path = tmp_path / "photos.sqlite"
    migrate(database_path)
    db = connect("migrate", database_path)
    db.execute("INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at,thumbs_ready_at) "
               "VALUES (1,1,?,'jpg',100,'2024-05-01T00:00:00Z',?)", ("1" * 64, utcnow()))
    db.close()
    app = create_app(db_path=database_path, store_root=tmp_path, text_encoder=lambda q: [1.0] + [0.0] * 767)
    app.state.heartbeat_seconds = 0.1
    started, outcomes = threading.Semaphore(0), []

    # Test-only fault injection: a route whose single query never finishes on its own.
    @app.get(API + "/test-runaway")
    def runaway(db: DB):
        started.release()
        try:
            db.execute(RUNAWAY).fetchone()
        except sqlite3.OperationalError as exc:
            outcomes.append(str(exc))
            raise
    app.router.routes.insert(0, app.router.routes.pop())  # ahead of the SPA catch-all
    with serve(app) as base:
        yield app, base, started, outcomes


@contextlib.contextmanager
def serve(app):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline and thread.is_alive(), "server did not start"
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(10)


def timed(client, path):
    began = time.monotonic()
    response = client.get(path)
    return response, time.monotonic() - began


def wait_started(started, count):
    for _ in range(count):
        assert started.acquire(timeout=5), "runaway query did not start"
    time.sleep(0.2)  # let the queries get going inside SQLite


def test_runaway_read_leaves_health_and_cheap_requests_prompt(served):
    app, base, started, outcomes = served
    app.state.query_budget = 3
    with httpx.Client(base_url=base, timeout=30) as client, ThreadPoolExecutor() as pool:
        slow = pool.submit(timed, client, API + "/test-runaway")
        wait_started(started, 1)
        for path in (API + "/health", API + "/ready", API + "/timeline", API + "/photos"):
            response, seconds = timed(client, path)
            assert response.status_code == 200 and seconds < PROMPT, (path, seconds)
        stopped, seconds = slow.result()
        assert stopped.status_code == 503 and "Stopped after 3 s" in stopped.json()["detail"]
        assert 2.5 < seconds < 10 and outcomes == ["interrupted"]
        assert client.get(API + "/timeline").json()["months"] == [{"month": "2024-05", "count": 1}]


def test_saturated_slots_refuse_promptly_and_recover(served):
    app, base, started, outcomes = served
    app.state.query_budget = 3
    app.state.db_slots = RequestSlots(2, 0.3)
    with httpx.Client(base_url=base, timeout=30) as client, ThreadPoolExecutor() as pool:
        slow = [pool.submit(timed, client, API + "/test-runaway") for _ in range(2)]
        wait_started(started, 2)
        refused, seconds = timed(client, API + "/timeline")
        assert refused.status_code == 503 and seconds < PROMPT
        assert refused.headers["retry-after"] == "2" and "busy" in refused.json()["detail"]
        health, seconds = timed(client, API + "/health")
        assert health.status_code == 200 and seconds < PROMPT
        # A queued request is admitted as soon as a slot frees within its wait.
        app.state.db_slots.wait_seconds = 10
        queued = pool.submit(timed, client, API + "/timeline")
        assert [future.result()[0].status_code for future in slow] == [503, 503]
        assert queued.result()[0].status_code == 200
        assert outcomes == ["interrupted", "interrupted"]
        burst = [pool.submit(timed, client, API + "/photos") for _ in range(6)]
        assert [future.result()[0].status_code for future in burst] == [200] * 6


def test_client_disconnect_interrupts_the_read_and_frees_its_slot(served):
    app, base, started, outcomes = served
    app.state.db_slots = RequestSlots(1, 5)
    port = int(base.rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", port)) as raw:
        raw.sendall(f"GET {API}/test-runaway HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
        wait_started(started, 1)
    with httpx.Client(base_url=base, timeout=30) as client:
        response, seconds = timed(client, API + "/timeline")
    assert response.status_code == 200 and seconds < 2, seconds
    assert outcomes == ["interrupted"]


def test_heartbeat_waiting_on_a_writer_does_not_stall_requests(served):
    app, base = served[:2]
    writer = connect("migrate", app.state.db_path)
    writer.execute("BEGIN IMMEDIATE")  # each heartbeat now waits out its 5 s busy timeout
    try:
        with httpx.Client(base_url=base, timeout=30) as client:
            for _ in range(10):
                for path in (API + "/health", API + "/timeline"):
                    response, seconds = timed(client, path)
                    assert response.status_code == 200 and seconds < PROMPT, (path, seconds)
                time.sleep(0.1)
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_database_routes_never_run_on_the_event_loop():
    def uses_database(dependant):
        return any(sub.call in (database, unqueued_database) or uses_database(sub) for sub in dependant.dependencies)

    def coroutines(dependant):
        found = [dependant.call] if inspect.iscoroutinefunction(dependant.call) and uses_database(dependant) else []
        return found + [call for sub in dependant.dependencies for call in coroutines(sub)]

    routes = [route for route in create_app().routes if isinstance(route, APIRoute) and uses_database(route.dependant)]
    assert len(routes) > 50
    assert [call.__name__ for route in routes for call in coroutines(route.dependant)] == []


def test_slot_wait_is_bounded_and_released_on_cancel():
    async def scenario():
        slots = RequestSlots(1, 0.1)
        async with slots.hold():
            waiter = asyncio.create_task(slots.hold().__aenter__())
            await asyncio.sleep(0)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
        async with slots.hold():
            pass
    asyncio.run(scenario())
