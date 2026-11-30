import gzip
import json
import re
from pathlib import Path

from api.access_metrics import aggregate, main, parse, read

SHA = "a" * 64
TIMED = ('[2026-11-20T13:00:0{s}+00:00] "GET {path} HTTP/1.1" 200 {size} rt=0.{ms} urt={urt} '
         'ust=200 lim={lim} off=- aft=-')
LEGACY = ('172.18.0.5 - - [20/Nov/2026:12:00:00 +0000] "GET /photos/api/search?q=secret+beach&limit=300 HTTP/1.1" '
          '200 150140 "-" "Mozilla/5.0"')


def docker_line(line, time="2026-11-20T12:00:00.5Z"):
    return json.dumps({"log": line + "\n", "stream": "stdout", "time": time}) + "\n"


def test_timing_lines_aggregate_route_latency_and_repeats(tmp_path):
    log = tmp_path / "web-json.log"
    lines = [
        TIMED.format(s=1, path="/photos/api/triage", size=607000, ms="120", urt="0.118", lim="-"),
        TIMED.format(s=2, path="/photos/api/triage", size=607000, ms="080", urt="0.079", lim="-"),
        TIMED.format(s=3, path=f"/photos/media/thumb/{SHA}/256", size=30000, ms="004", urt="0.003", lim="-"),
        TIMED.format(s=4, path="/photos/api/people/unknown", size=3000, ms="010", urt="0.009", lim="24"),
        TIMED.format(s=5, path="/photos/api/people/unknown", size=3000, ms="011", urt="0.010", lim="100"),
        "2026/11/20 13:00:06 [notice] 1#1: exit",
    ]
    log.write_text("".join(docker_line(line) for line in lines))
    result = aggregate(read([str(log)]))
    assert result["requests"] == result["timed_requests"] == 5
    triage = result["routes"]["GET /photos/api/triage"]
    assert triage["count"] == 2 and triage["repeat_get_5s"] == 1
    assert triage["request_s"]["max"] == 0.12 and triage["upstream_s"]["p50"] == 0.079
    assert "GET /photos/media/thumb/{sha}/{id}" in result["routes"]
    # Different pagination arguments are different requests, not repeats.
    assert result["routes"]["GET /photos/api/people/unknown"]["repeat_get_5s"] == 0


def test_legacy_combined_lines_count_without_timing_or_query_values(tmp_path, capsys):
    log = tmp_path / "web-json.log"
    log.write_text(docker_line(LEGACY))
    main([str(log), "--since", "2026-11-20T00:00:00"])
    out = capsys.readouterr().out
    result = json.loads(out)
    route = result["routes"]["GET /photos/api/search"]
    assert route["count"] == 1 and route["request_s"] is None and result["timed_requests"] == 0
    assert "secret" not in out and "172.18" not in out


def test_archived_gzip_logs_with_docker_timestamps_are_read(tmp_path):
    log = tmp_path / "20261120T000000_0123456789ab.log.gz"
    lines = [
        "2026-11-20T12:00:00.123456789Z " + LEGACY,
        "2026-11-20T13:00:01.000000001Z " + TIMED.format(s=1, path="/photos/api/triage", size=10, ms="120",
                                                        urt="0.118", lim="-"),
    ]
    log.write_bytes(gzip.compress(("\n".join(lines) + "\n").encode()))
    result = aggregate(read([str(log)]))
    assert result["requests"] == 2 and result["timed_requests"] == 1
    assert result["routes"]["GET /photos/api/search"]["count"] == 1


def test_upstream_retries_sum_and_missing_upstream_is_none():
    retried = parse(TIMED.format(s=1, path="/photos/api/health", size=15, ms="500", urt="0.200, 0.250", lim="-"))
    assert retried["urt"] == 0.45
    local = parse(TIMED.format(s=1, path="/photos", size=0, ms="000", urt="-", lim="-"))
    assert local["urt"] is None and local["route"] == "/photos"


def test_template_logs_do_not_claim_identical_requests():
    lines = [
        TIMED.format(s=1, path="/photos/api/triage", size=100, ms="100", urt="0.090", lim="-"),
        TIMED.format(s=2, path="/photos/api/triage", size=100, ms="200", urt="0.190", lim="-") + " scope=template",
        TIMED.format(s=3, path="/photos/api/triage", size=100, ms="100", urt="0.090", lim="-"),
    ]
    result = aggregate([parse(line) for line in lines])
    triage = result["routes"]["GET /photos/api/triage"]
    assert triage["count"] == 3 and result["timed_requests"] == 3
    assert triage["request_s"]["max"] == 0.2
    assert triage["repeat_get_5s"] is None


def test_relay_access_log_does_not_reference_unredacted_request_values():
    config = (Path(__file__).resolve().parents[2] / "deploy" / "tailscale" / "nginx.conf").read_text()
    assert config.count("$uri") == 1
    for variable in ("$request_uri", "$args", "$arg_", "$remote_addr", "$http_user_agent"):
        assert variable not in config
    assert "scope=template" in config


def test_client_timing_beacons_aggregate_separately_from_requests():
    lines = [
        "[2026-11-20T13:00:01+00:00] client-timing m=load v=2400 page=library f=0 path=ts",
        "[2026-11-20T13:00:02+00:00] client-timing m=load v=3100 page=library f=0 path=ts",
        "[2026-11-20T13:00:03+00:00] client-timing m=view v=350 page=people f=1 path=lan",
        "[2026-11-20T13:00:04+00:00] client-timing m=invalid v=9 page=library f=0 path=lan",
        "[2026-11-20T13:00:05+00:00] client-timing m=batch v=3200 page=face-check f=0 path=ts",
        "[2026-11-20T13:00:06+00:00] client-timing m=next-batch v=2300 page=face-check f=0 path=ts",
        "[2026-11-20T13:00:07+00:00] client-timing m=pair v=8200 page=duplicate-preview f=0 path=ts",
        "[2026-11-20T13:00:08+00:00] client-timing m=next-pair v=900 page=duplicate-conflicts f=0 path=lan",
        "[2026-11-20T13:00:09+00:00] client-timing m=resume-connect v=5100 page=library f=0 path=ts",
        "[2026-11-20T13:00:10+00:00] client-timing m=resume-headers v=120 page=library f=0 path=ts",
        TIMED.format(s=5, path="/photos/api/triage", size=100, ms="100", urt="0.090", lim="-"),
    ]
    result = aggregate([parse(line) for line in lines])
    assert result["requests"] == 1
    timing = result["client_timing"]
    assert timing["beacons"] == 10 and timing["invalid"] == 1
    assert timing["seconds"]["ts load library"]["n"] == 2 and timing["seconds"]["ts load library"]["max"] == 3.1
    assert timing["seconds"]["lan view people filtered"]["p50"] == 0.35
    assert timing["seconds"]["ts batch face-check"]["p50"] == 3.2
    assert timing["seconds"]["ts next-batch face-check"]["p50"] == 2.3
    assert timing["seconds"]["ts pair duplicate-preview"]["p50"] == 8.2
    assert timing["seconds"]["lan next-pair duplicate-conflicts"]["p50"] == 0.9
    assert timing["seconds"]["ts resume-connect library"]["p50"] == 5.1
    assert timing["seconds"]["ts resume-headers library"]["p50"] == 0.12


def test_client_timing_log_uses_only_validated_values():
    config = (Path(__file__).resolve().parents[2] / "deploy" / "nginx.conf").read_text()
    fmt = config.split("log_format photohost_client_timing", 1)[1].split(";", 1)[0]
    assert set(re.findall(r"\$\w+", fmt)) == {
        "$time_iso8601", "$photohost_ct_metric", "$photohost_ct_ms", "$photohost_ct_page",
        "$photohost_ct_filtered", "$photohost_ct_path"}
