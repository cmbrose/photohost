"""Aggregate web-proxy access logs into low-cardinality route metrics.

Reads Docker json-file logs, plain nginx lines, or the gzip archives written by
``deploy/archive-logs.sh`` from the ``web`` service and
prints JSON with per-route counts, statuses, bytes, request/upstream latency
percentiles and repeated identical GETs. Paths are reduced to templates; IPs,
query values, hashes and IDs are never emitted.

    python -m api.access_metrics --since 2026-11-20T00:00:00+00:00 <web-json.log>...
"""
import argparse
import collections
import gzip
import json
import re
import sys
from datetime import datetime, timezone

# deploy/nginx.conf `photohost_timing`
TIMING = re.compile(
    r'^\[(?P<time>[^\]]+)\] "(?P<method>\S+) (?P<path>\S+) [^"]*" (?P<status>\d{3}) (?P<bytes>\d+) '
    r'rt=(?P<rt>[\d.]+) urt=(?P<urt>.+?) ust=.*? lim=(?P<lim>\S*) off=(?P<off>\S*) aft=(?P<aft>\S*)'
    r'(?: scope=(?P<scope>template))?$')
# Legacy nginx `combined` (no timing).
COMBINED = re.compile(r'^\S+ \S+ \S+ \[(?P<time>[^\]]+)\] "(?P<method>\S+) (?P<path>\S+) [^"]*" (?P<status>\d{3}) (?P<bytes>\d+) ')
# deploy/nginx.conf `photohost_client_timing` (validated enums and whole milliseconds only).
CLIENT_TIMING = re.compile(
    r'^\[(?P<time>[^\]]+)\] client-timing m=(?P<metric>\S+) v=(?P<ms>\S+) page=(?P<page>\S+) '
    r'f=(?P<filtered>\S+) path=(?P<path>\S+)$')
# `docker logs --timestamps` prefix, as written by deploy/archive-logs.sh.
DOCKER_TIMESTAMP = re.compile(r"^(?P<time>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z) ")
REPEAT_WINDOW_S = 5


def route(path):
    path = path.split("?", 1)[0]
    if path.startswith("/photos/assets/"):
        return "/photos/assets/{file}"
    path = re.sub(r"/[0-9a-f]{64}(?=/|$)", "/{sha}", path)
    return re.sub(r"/\d+(?=/|$)", "/{id}", path)


def parse(line, logged_at=None):
    """Return a request dict, or None for non-request lines."""
    m = CLIENT_TIMING.match(line)
    if m:
        valid = "invalid" not in m.group("metric", "ms", "page", "filtered")
        key = f'{m["path"]} {m["metric"]} {m["page"]}{" filtered" if m["filtered"] == "1" else ""}'
        return {"time": datetime.fromisoformat(m["time"]),
                "client": (key, int(m["ms"]) / 1000) if valid else None}
    m = TIMING.match(line)
    if m:
        urt = [float(v) for v in re.findall(r"[\d.]+", m["urt"]) if v != "."]
        exact = None if m["scope"] == "template" else (m["path"], m["lim"], m["off"], m["aft"])
        return {"time": datetime.fromisoformat(m["time"]), "method": m["method"], "route": route(m["path"]),
                "status": int(m["status"]), "bytes": int(m["bytes"]), "rt": float(m["rt"]),
                "urt": sum(urt) if urt else None, "exact": exact}
    m = COMBINED.match(line)
    if m:
        return {"time": logged_at or datetime.strptime(m["time"], "%d/%b/%Y:%H:%M:%S %z"), "method": m["method"], "route": route(m["path"]), "status": int(m["status"]),
                "bytes": int(m["bytes"]), "rt": None, "urt": None, "exact": (m["path"],)}
    return None


def read(paths):
    for path in paths:
        opener = gzip.open if str(path).endswith(".gz") else open
        with opener(path, "rt", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                logged_at = None
                line = raw
                if raw.startswith("{"):
                    try:
                        record = json.loads(raw)
                    except ValueError:
                        continue
                    line = record.get("log", "")
                    if record.get("time"):
                        logged_at = datetime.fromisoformat(record["time"][:26].rstrip("Z") + "+00:00")
                elif stamp := DOCKER_TIMESTAMP.match(raw):
                    line = raw[stamp.end():]
                    logged_at = datetime.fromisoformat(stamp["time"][:26].rstrip("Z") + "+00:00")
                request = parse(line.rstrip("\n"), logged_at)
                if request:
                    yield request


def percentile(values, p):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(p / 100 * (len(ordered) - 1)))] if ordered else None


def distribution(values):
    if not values:
        return None
    return {"n": len(values), "p50": percentile(values, 50), "p90": percentile(values, 90),
            "p95": percentile(values, 95), "max": max(values), "sum": round(sum(values), 3)}


def aggregate(requests, since=None, until=None):
    routes = collections.defaultdict(lambda: {"count": 0, "status": collections.Counter(), "bytes": [],
                                              "rt": [], "urt": [], "repeat_get_5s": 0})
    last_seen = {}
    client = collections.defaultdict(list)
    client_invalid = 0
    first = last = None
    total = timed = 0
    for r in sorted((r for r in requests if r["time"]), key=lambda r: r["time"]):
        if (since and r["time"] < since) or (until and r["time"] >= until):
            continue
        if "client" in r:
            if r["client"]:
                client[r["client"][0]].append(r["client"][1])
            else:
                client_invalid += 1
            continue
        first = first or r["time"]
        last = r["time"]
        total += 1
        key = f'{r["method"]} {r["route"]}'
        item = routes[key]
        item["count"] += 1
        item["status"][str(r["status"])] += 1
        item["bytes"].append(r["bytes"])
        if r["rt"] is not None:
            timed += 1
            item["rt"].append(r["rt"])
        if r["urt"] is not None:
            item["urt"].append(r["urt"])
        if r["exact"] is None:
            item["repeat_get_5s"] = None
        elif item["repeat_get_5s"] is not None:
            exact = (r["method"],) + r["exact"]
            previous = last_seen.get(exact)
            if r["method"] == "GET" and previous and (r["time"] - previous).total_seconds() <= REPEAT_WINDOW_S:
                item["repeat_get_5s"] += 1
            last_seen[exact] = r["time"]
    return {
        "window": {"first": first.isoformat() if first else None, "last": last.isoformat() if last else None},
        "requests": total, "timed_requests": timed,
        "routes": {key: {"count": v["count"], "status": dict(v["status"]), "bytes": distribution(v["bytes"]),
                         "request_s": distribution(v["rt"]), "upstream_s": distribution(v["urt"]),
                         "repeat_get_5s": v["repeat_get_5s"]}
                   for key, v in sorted(routes.items(), key=lambda kv: -kv[1]["count"])},
        # Beacons are not counted in `requests`. Keys are "<path> <metric> <page>[ filtered]".
        "client_timing": {"beacons": sum(map(len, client.values())) + client_invalid, "invalid": client_invalid,
                          "seconds": {key: distribution(values) for key, values in sorted(client.items())}},
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("logs", nargs="+")
    parser.add_argument("--since", type=datetime.fromisoformat)
    parser.add_argument("--until", type=datetime.fromisoformat)
    args = parser.parse_args(argv)
    for bound in ("since", "until"):
        value = getattr(args, bound)
        if value and value.tzinfo is None:
            setattr(args, bound, value.replace(tzinfo=timezone.utc))
    json.dump(aggregate(read(args.logs), args.since, args.until), sys.stdout, indent=1)
    print()


if __name__ == "__main__":
    main()
