"""Optional real-nginx check against an isolated loopback clone, never the live app."""

import gzip
import os
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

from api.access_metrics import aggregate, read


@pytest.mark.skipif(not os.environ.get("PHOTOHOST_TEST_RELAY_URL"),
                    reason="requires isolated nginx relay and web")
def test_relay_preserves_json_compression_and_identity():
    url = os.environ["PHOTOHOST_TEST_RELAY_URL"]
    parsed = urlsplit(url)
    assert parsed.scheme == "http" and parsed.hostname == "127.0.0.1"
    assert parsed.port and parsed.port >= 1024, "Never target the live listener"
    bodies = {}
    with httpx.Client(timeout=20, trust_env=False) as client:
        for encoding in ("gzip", "identity"):
            with client.stream("GET", url + "/photos/api/triage",
                               headers={"Accept-Encoding": encoding, "Host": "localhost"}) as response:
                assert response.status_code == 200
                assert "application/json" in response.headers["Content-Type"]
                body = b"".join(response.iter_raw())
                if encoding == "gzip":
                    assert response.headers.get("Content-Encoding") == "gzip"
                    assert "accept-encoding" in response.headers.get("Vary", "").lower()
                    body = gzip.decompress(body)
                else:
                    assert not response.headers.get("Content-Encoding")
                bodies[encoding] = body
    assert len(bodies["identity"]) > 1024, "Fixture must exceed gzip_min_length"
    assert bodies["gzip"] == bodies["identity"]


@pytest.mark.skipif(not (os.environ.get("PHOTOHOST_TEST_RELAY_URL") and os.environ.get("PHOTOHOST_TEST_RELAY_LOG")),
                    reason="requires isolated nginx relay with readable template access log")
def test_relay_separates_queue_timing_without_logging_request_content():
    url = os.environ["PHOTOHOST_TEST_RELAY_URL"]
    parsed = urlsplit(url)
    assert parsed.scheme == "http" and parsed.hostname == "127.0.0.1"
    assert parsed.port and parsed.port >= 1024, "Never target the live listener"
    log = Path(os.environ["PHOTOHOST_TEST_RELAY_LOG"])
    before = aggregate(read([log]))["routes"].get("POST /photos/api/face-check/queue", {}).get("count", 0)
    with httpx.Client(timeout=20, trust_env=False) as client:
        for _ in range(2):
            client.post(url + "/photos/api/face-check/queue?synthetic_query=not-for-the-log",
                        json={"limit": 1}, headers={"Host": "localhost", "X-Synthetic-Header": "not-for-the-log"})
        client.get(url + "/photos/api/synthetic-private-path?synthetic_query=not-for-the-log",
                   headers={"Host": "localhost"})
    result = aggregate(read([log]))
    queue = result["routes"]["POST /photos/api/face-check/queue"]
    assert queue["count"] == before + 2
    assert queue["request_s"]["n"] == queue["count"]
    assert queue["upstream_s"]["n"] == queue["count"]
    assert queue["repeat_get_5s"] is None
    assert "GET /photos/api/{other}" in result["routes"]
    text = log.read_text()
    assert "not-for-the-log" not in text and "synthetic-private-path" not in text
