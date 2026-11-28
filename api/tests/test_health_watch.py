import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("fcntl")
from deploy import health_watch as health


OK = [{"ok": True}]
BAD = [{"ok": False, "error": "timeout"}]


def test_failures_recover_and_cooldown_survive_monitor_restart(tmp_path):
    watch = health.Watch(tmp_path, 0)
    watch.sample(100, BAD, "build")
    watch.sample(120, OK, "build")
    watch.sample(140, BAD, "build")
    watch.sample(160, BAD, "build")
    assert not health.pending(tmp_path)
    watch.sample(180, BAD, "build")
    incident = health.pending(tmp_path)[0]
    assert incident["first_failure_at"] == 140
    assert incident["activation_request"] == {
        "created_at": 180, "delivery": "not_attempted", "execution": "not_observed",
    }
    watch = health.Watch(tmp_path, 200)
    watch.sample(200, BAD, "build")
    assert len(health.pending(tmp_path)) == 1
    watch.sample(220, OK, "build")
    assert watch.read_incident(incident["id"])["recovered_at"] == 220
    for now in (240, 260, 280):
        watch.sample(now, BAD, "build")
    second = watch.state["active"]
    assert second != incident["id"]
    assert watch.read_incident(second)["activation_request"] is None
    watch.sample(1080, BAD, "build")
    assert len(health.pending(tmp_path)) == 2


def test_incidents_that_recover_during_cooldown_are_routed_once_it_ends(tmp_path):
    watch = health.Watch(tmp_path, 0)
    opened = []
    for start in (100, 200, 300):
        for offset in (0, 20, 40):
            watch.sample(start + offset, BAD, "build")
        opened.append(watch.state["active"])
        watch.sample(start + 60, OK, "build")
    first, second, third = opened
    assert [incident["id"] for incident in health.pending(tmp_path)] == [first]
    health.claim_incident(tmp_path, first)
    watch = health.Watch(tmp_path, 900)
    watch.sample(1000, OK, "build")
    assert health.pending(tmp_path) == []
    watch.sample(1040, OK, "build")
    [recurrence] = health.pending(tmp_path)
    assert recurrence["id"] == third
    assert recurrence["recovered_at"] == 360
    assert recurrence["activation_request"] == {
        "created_at": 1040, "delivery": "not_attempted", "execution": "not_observed",
        "deferred_after_cooldown": True, "cooldown_incidents": [second],
    }
    watch.sample(2000, OK, "build")
    assert [incident["id"] for incident in health.pending(tmp_path)] == [third]


def test_active_incident_request_lists_cooldown_recurrences(tmp_path):
    watch = health.Watch(tmp_path, 0)
    opened = []
    for start in (100, 200):
        for offset in (0, 20, 40):
            watch.sample(start + offset, BAD, "build")
        opened.append(watch.state["active"])
        watch.sample(start + 60, OK, "build")
    for now in (1000, 1020, 1040):
        watch.sample(now, BAD, "build")
    request = watch.read_incident(watch.state["active"])["activation_request"]
    assert request["created_at"] == 1040
    assert request["cooldown_incidents"] == [opened[1]]
    assert "deferred_after_cooldown" not in request
    assert watch.state["unrequested"] == []


def test_probe_timeout_names_stalled_route_or_startup(monkeypatch):
    def timeout_after(output):
        def run(*args, **kwargs):
            raise subprocess.TimeoutExpired(args[0], health.DEADLINE, output=output)
        return run

    first = json.dumps({"route": "/photos", "ok": True, "seconds": 0.01})
    monkeypatch.setattr(health.subprocess, "run",
                        timeout_after(f'{{"stage": "started"}}\n{first}\n'.encode()))
    results = health.bounded_probe("http://127.0.0.1")
    assert results[0]["ok"] and results[0]["route"] == "/photos"
    assert results[1]["route"] == "/photos/api/health"
    assert results[1]["stage"] == "route" and not results[1]["ok"]
    monkeypatch.setattr(health.subprocess, "run", timeout_after(None))
    [failure] = health.bounded_probe("http://127.0.0.1")
    assert failure["stage"] == "startup" and "route" not in failure


def test_start_and_deploy_grace_are_bounded(tmp_path):
    watch = health.Watch(tmp_path, 0)
    assert watch.suppressed(0, "a", False)
    assert not watch.suppressed(90, "a", False)
    assert watch.suppressed(100, "b", False)
    assert not watch.suppressed(190, "b", False)
    assert watch.suppressed(200, "b", True)
    assert not watch.suppressed(500, "b", True)
    watch.sample(100, BAD, "b")
    watch.sample(120, BAD, "b", suppressed=True)
    watch.sample(140, BAD, "b")
    watch.sample(160, BAD, "b")
    assert watch.state["active"] is None
    watch.sample(180, BAD, "b")
    assert watch.state["active"]


def test_retention_and_consumer_claim(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "RETAIN", 2)
    monkeypatch.setattr(health, "COOLDOWN", 0)
    monkeypatch.setattr(health, "FAILURES", 1)
    watch = health.Watch(tmp_path, 0)
    for now in (100, 200, 300):
        watch.sample(now, BAD, "build")
        identifier = watch.state["active"]
        (tmp_path / f"claim-{identifier}.json").write_text('{"execution":"not_observed"}')
        watch.sample(now + 1, OK, "build")
    assert len(list(tmp_path.glob("incident-*.json"))) == 2
    assert len(list(tmp_path.glob("claim-*.json"))) == 2
    assert health.pending(tmp_path) == []
    assert json.loads((tmp_path / "state.json").read_text())["active"] is None


def test_claim_is_durable_private_and_not_execution(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "FAILURES", 1)
    previous = os.umask(0o077)
    try:
        directory = tmp_path / "private"
        watch = health.Watch(directory, 0)
        watch.sample(100, BAD, "build")
        identifier = watch.state["active"]
        health.claim_incident(directory, identifier)
        assert health.pending(directory) == []
        with pytest.raises(ValueError, match="already claimed"):
            health.claim_incident(directory, identifier)
        receipt = directory / f"claim-{identifier}.json"
        assert json.loads(receipt.read_text())["execution"] == "not_observed"
        assert receipt.stat().st_mode & 0o777 == 0o600
        assert directory.stat().st_mode & 0o777 == 0o700
    finally:
        os.umask(previous)


def test_consumer_cli_records_request_acceptance_not_execution(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(health, "FAILURES", 1)
    watch = health.Watch(tmp_path, 0)
    watch.sample(100, BAD, "build")
    identifier = watch.state["active"]
    capsys.readouterr()
    monkeypatch.setattr(health, "Path", lambda path: tmp_path)
    monkeypatch.setattr(health.os, "umask", lambda mask: 0o077)

    def command(*args):
        monkeypatch.setattr(sys, "argv", ["health_watch.py", *args])
        health.main()
        return capsys.readouterr().out

    assert json.loads(command("--pending"))[0]["id"] == identifier
    command("--claim", identifier)
    command("--record-request", identifier, "--request-state", "accepted")
    assert json.loads(command("--pending")) == []
    receipt = json.loads((tmp_path / f"claim-{identifier}.json").read_text())
    assert receipt["request_state"] == "accepted"
    assert receipt["execution"] == "not_observed"
    with pytest.raises(ValueError, match="already claimed"):
        command("--claim", identifier)
    with pytest.raises(SystemExit):
        command("--claim", "../outside")


def test_probe_real_http_and_wall_clock_timeout(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        mode = "ok"

        def do_GET(self):
            if self.mode == "stall":
                time.sleep(2)
                return
            failed_read = self.mode == "read-failure" and self.path.endswith("/ready")
            body = (b"<html>PhotoHost</html>" if self.path == "/photos" else
                    b'{"status":"ok"}' if self.mode in ("ok", "read-failure")
                    and not failed_read else b'{"status":"bad"}')
            self.send_response(503 if self.mode == "503" else 200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        assert all(result["ok"] for result in health.bounded_probe(base))
        Handler.mode = "read-failure"
        results = health.bounded_probe(base)
        assert results[0]["ok"] and results[1]["ok"] and not results[2]["ok"]
        Handler.mode = "bad"
        assert not health.bounded_probe(base)[1]["ok"]
        Handler.mode = "503"
        assert not any(result["ok"] for result in health.bounded_probe(base))
        Handler.mode = "stall"
        monkeypatch.setattr(health, "DEADLINE", 0.3)
        started = time.monotonic()
        results = health.bounded_probe(base)
        assert time.monotonic() - started < 1.5
        assert not results[-1]["ok"]
        assert results[-1]["error"] == "HTTP batch exceeded 0.3s deadline"
        assert results[-1]["stage"] in ("startup", "route")
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_deploy_lock_is_observed_without_blocking(tmp_path):
    import fcntl

    path = tmp_path / "lock"
    with path.open("w") as lock:
        assert not health.deploying(path)
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert health.deploying(path)
        fcntl.flock(lock, fcntl.LOCK_UN)
        assert not health.deploying(path)


def test_internal_probe_errors_are_not_success(monkeypatch):
    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, args[0], stderr="probe crashed")

    monkeypatch.setattr(health.subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        health.bounded_probe("http://127.0.0.1")
