"""Independent, local-only HTTP watchdog. Never restarts or diagnoses the app."""

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

INTERVAL = 20
DEADLINE = 5
FAILURES = 3
GRACE = 90
MAX_DEPLOY_SUPPRESSION = 300
COOLDOWN = 900
RETAIN = 100
ROUTES = ("/photos", "/photos/api/health", "/photos/api/ready")


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, sort_keys=True) + "\n")
    temporary.replace(path)


def probe(base, emit=lambda result: None):
    results = []
    opener = build_opener(ProxyHandler({}))
    for route in ROUTES:
        started = time.monotonic()
        try:
            request = Request(base + route, headers={"Host": "localhost"})
            with opener.open(request, timeout=DEADLINE) as response:
                body = response.read(4097)
                if response.status != 200:
                    raise ValueError(f"HTTP {response.status}")
                if route.startswith("/photos/api/"):
                    if len(body) > 4096 or json.loads(body) != {"status": "ok"}:
                        raise ValueError("invalid health response")
                elif b"<html" not in body.lower():
                    raise ValueError("missing HTML app shell")
                result = {"route": route, "ok": True,
                          "build": response.headers.get("X-PhotoHost-Build", "")[:128],
                          "seconds": round(time.monotonic() - started, 3)}
        except (HTTPError, URLError, TimeoutError, OSError, ValueError) as error:
            result = {"route": route, "ok": False,
                      "error": type(error).__name__ + ": " + str(error)[:200],
                      "seconds": round(time.monotonic() - started, 3)}
        results.append(result)
        emit(result)
    return results


def probe_lines(output):
    if isinstance(output, bytes):
        output = output.decode(errors="replace")
    lines = [json.loads(line) for line in (output or "").splitlines() if line.strip()]
    started = any(line.get("stage") == "started" for line in lines)
    return started, [line for line in lines if "route" in line]


def bounded_probe(base):
    # Socket timeouts alone do not bound a response that continually trickles bytes.
    started_at = time.monotonic()
    try:
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--probe", base],
            capture_output=True, text=True, timeout=DEADLINE, check=True,
        )
        return probe_lines(result.stdout)[1]
    except subprocess.TimeoutExpired as timeout:
        # Keep completed routes so a timeout names the stalled route, or shows that the
        # probe process never finished starting (watchdog-side CPU starvation).
        started, results = probe_lines(timeout.stdout)
        failure = {"ok": False, "error": f"HTTP batch exceeded {DEADLINE}s deadline",
                   "stage": "route" if started else "startup",
                   "seconds": round(time.monotonic() - started_at, 3)}
        if started and len(results) < len(ROUTES):
            failure["route"] = ROUTES[len(results)]
        return results + [failure]


def throttled_usec():
    """CPU time this container's cgroup spent throttled; None without cgroup v2 stats."""
    try:
        for line in Path("/sys/fs/cgroup/cpu.stat").read_text().splitlines():
            key, value = line.split()
            if key == "throttled_usec":
                return int(value)
    except (OSError, ValueError):
        pass
    return None


def attention_request(now, deferred=False, cooldown_incidents=()):
    record = {"created_at": now, "delivery": "not_attempted", "execution": "not_observed"}
    if deferred:
        record["deferred_after_cooldown"] = True
    if cooldown_incidents:
        record["cooldown_incidents"] = list(cooldown_incidents)
    return record


class Watch:
    def __init__(self, directory, now):
        self.directory = directory
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = directory / "state.json"
        self.state = json.loads(self.path.read_text()) if self.path.exists() else {
            "active": None, "last_request_at": None, "failed_samples": [],
        }
        self.grace_until = now + GRACE
        self.deploy_started = None
        self.commit = None

    def suppressed(self, now, commit, deploying):
        if self.commit is not None and commit != self.commit:
            self.grace_until = now + GRACE
        self.commit = commit
        if deploying:
            if self.deploy_started is None:
                self.deploy_started = now
        else:
            self.deploy_started = None
        return (now < self.grace_until or
                (self.deploy_started is not None and
                 now - self.deploy_started < MAX_DEPLOY_SUPPRESSION))

    def sample(self, now, results, commit, suppressed=False, throttled_ms=None):
        healthy = all(result["ok"] for result in results) and bool(results)
        self.state["last_sample"] = {"at": now, "results": results, "commit": commit,
                                     "suppressed": suppressed}
        if throttled_ms is not None:
            self.state["last_sample"]["watchdog_cpu_throttled_ms"] = throttled_ms
        active = self.state["active"]
        if healthy:
            self.state["failed_samples"] = []
            if active:
                incident = self.read_incident(active)
                incident["recovered_at"] = now
                self.save_incident(incident)
                if incident["activation_request"] is None:
                    # Recovered inside the request cooldown; route it once the cooldown ends.
                    unrequested = self.state.setdefault("unrequested", [])
                    unrequested.append(active)
                    del unrequested[:-RETAIN]
                self.state["active"] = None
                print(f"health recovered incident={active}", flush=True)
        elif not suppressed:
            failures = self.state["failed_samples"]
            failures.append(self.state["last_sample"])
            self.state["failed_samples"] = failures[-FAILURES:]
            if not active and len(failures) >= FAILURES:
                active = uuid.uuid4().hex
                incident = {
                    "id": active, "opened_at": now, "first_failure_at": failures[0]["at"],
                    "commit": commit, "failed_samples": failures[-FAILURES:],
                    "recovered_at": None, "activation_request": None,
                }
                self.save_incident(incident)
                self.state["active"] = active
                print(f"health incident opened id={active}", flush=True)
        else:
            self.state["failed_samples"] = []
        active = self.state["active"]
        previous = self.state["last_request_at"]
        cooled = previous is None or now - previous >= COOLDOWN
        unrequested = [identifier for identifier in self.state.get("unrequested", [])
                       if self.incident_path(identifier).exists()]
        target = None
        if (cooled and active and not healthy and not suppressed
                and self.read_incident(active)["activation_request"] is None):
            target, deferred, earlier = active, False, unrequested
        elif cooled and unrequested:
            target, deferred, earlier = unrequested[-1], True, unrequested[:-1]
        if target:
            incident = self.read_incident(target)
            incident["activation_request"] = attention_request(now, deferred, earlier)
            self.save_incident(incident)
            self.state["last_request_at"] = now
            self.state["unrequested"] = []
            print(f"agent attention requested locally incident={target}; not delivered",
                  flush=True)
        write_json(self.path, self.state)
        # Bounded private evidence, never delete the current incident.
        records = sorted(self.directory.glob("incident-*.json"),
                         key=lambda path: path.stat().st_mtime, reverse=True)
        for path in records[RETAIN:]:
            if path != self.incident_path(self.state["active"]):
                claim = self.directory / path.name.replace("incident-", "claim-")
                claim.unlink(missing_ok=True)
                path.unlink()

    def incident_path(self, identifier):
        return self.directory / f"incident-{identifier}.json"

    def read_incident(self, identifier):
        return json.loads(self.incident_path(identifier).read_text())

    def save_incident(self, incident):
        write_json(self.incident_path(incident["id"]), incident)


def deploying(lock_path):
    with lock_path.open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def pending(directory):
    records = []
    for path in sorted(directory.glob("incident-*.json")):
        incident = json.loads(path.read_text())
        if incident["activation_request"] and not (directory / f"claim-{incident['id']}.json").exists():
            records.append(incident)
    return records


def claim_incident(directory, identifier):
    if identifier not in [incident["id"] for incident in pending(directory)]:
        raise ValueError("incident is not pending (missing request or already claimed)")
    with (directory / f"claim-{identifier}.json").open("x") as receipt:
        json.dump({"incident": identifier, "claimed_at": time.time(),
                   "execution": "not_observed"}, receipt)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--probe")
    parser.add_argument("--pending", action="store_true")
    parser.add_argument("--claim")
    parser.add_argument("--record-request")
    parser.add_argument("--request-state", choices=("accepted", "failed"))
    args = parser.parse_args()
    os.umask(0o077)
    if args.probe:
        print(json.dumps({"stage": "started"}), flush=True)
        probe(args.probe, emit=lambda result: print(json.dumps(result), flush=True))
        return
    directory = Path("/srv/photohost/incidents")
    for identifier in (args.claim, args.record_request):
        if identifier and not re.fullmatch("[0-9a-f]{32}", identifier):
            parser.error("invalid incident ID")
    if args.pending:
        if not directory.is_dir():
            parser.error("monitoring is not initialized: incident directory is missing")
        print(json.dumps(pending(directory)))
        return
    if args.claim:
        claim_incident(directory, args.claim)
        print("Claimed locally; delivery/execution/diagnosis not implied.")
        return
    if args.record_request:
        if not args.request_state:
            parser.error("--record-request requires --request-state")
        path = directory / f"claim-{args.record_request}.json"
        receipt = json.loads(path.read_text())
        receipt["request_state"] = args.request_state
        receipt["request_recorded_at"] = time.time()
        write_json(path, receipt)
        return
    watch = Watch(directory, time.time())
    # A second monitor must not race the persisted state or emit duplicate requests.
    with (directory / "watch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        base = f"http://127.0.0.1:{int(os.environ.get('PHOTOHOST_PORT', '80'))}"
        while True:
            started = time.monotonic()
            now = time.time()
            commit = Path("/run/photohost-status/deployed-commit").read_text().splitlines()[0]
            suppressed = watch.suppressed(now, commit, deploying(Path("/run/deploy.lock")))
            before = throttled_usec()
            results = bounded_probe(base)
            after = throttled_usec()
            throttled = None if None in (before, after) else round((after - before) / 1000)
            watch.sample(time.time(), results, commit, suppressed, throttled)
            time.sleep(max(0, INTERVAL - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
