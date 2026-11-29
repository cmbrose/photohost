"""Transient, loopback-only browser fixture. Never used by production startup."""

import asyncio
import json
import re
import shutil
import struct
import tempfile
import threading
import time
from pathlib import Path

import httpx
import uvicorn
from PIL import Image, ImageDraw

from api.app import create_app
from contracts import connect, original_path, thumbnail_path, utcnow
from contracts.constants import DUPLICATE_SHADOW_VERSION
from contracts.migrate import migrate

ROOT = Path(__file__).resolve().parents[2]
APP_PORT = 18080
# Maintenance-page tests use this port instead: the same app behind a switchable listener.
GATE_PORT = 18083
MAINTENANCE_FILES = ROOT / "deploy" / "maintenance" / "public"
CONTENT_TYPES = {".html": "text/html", ".css": "text/css", ".js": "application/javascript", ".json": "application/json"}


def with_production_csp(app):
    """Send the deployed proxy's Content-Security-Policy so browser tests fail on anything it would block."""
    config = (ROOT / "deploy" / "nginx.conf").read_text()
    policy = re.search(r'add_header Content-Security-Policy "([^"]+)"', config).group(1).encode()

    async def wrapped(scope, receive, send):
        # Like the proxy, answer client timing beacons without reaching the API.
        if scope["type"] == "http" and scope["path"] == "/photos/api/client-timing":
            await send({"type": "http.response.start", "status": 204,
                        "headers": [(b"content-security-policy", policy)]})
            await send({"type": "http.response.body", "body": b""})
            return

        async def send_with_policy(message):
            if message["type"] == "http.response.start":
                message["headers"] = [*message.get("headers", []), (b"content-security-policy", policy)]
            await send(message)
        await app(scope, receive, send_with_policy if scope["type"] == "http" else send)
    return wrapped


class Gate:
    """Loopback listener in front of the app.

    Closed, it refuses connections, as when the whole environment is stopped. Stalled, it accepts them and never
    answers, as an unreachable host behind a still-listening forwarder does.
    """

    def __init__(self, port, target):
        self.port, self.target = port, target
        self.server = None
        self.accepting = False
        self.stalled = False
        self.pipes = set()
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.set_open(True)

    def set_open(self, is_open, stalled=False):
        asyncio.run_coroutine_threadsafe(self._switch(is_open, stalled), self.loop).result(10)

    async def _switch(self, is_open, stalled):
        changed = stalled != self.stalled
        self.stalled = stalled
        await (self._open() if is_open else self._close())
        if changed:
            # Connections made under the old behaviour (including keep-alive ones) must not carry over.
            for writer in list(self.pipes):
                writer.close()

    async def _open(self):
        if self.server is None:
            self.accepting = True
            self.server = await asyncio.start_server(self._pipe, "127.0.0.1", self.port, reuse_address=True)

    async def _close(self):
        self.accepting = False
        server, self.server = self.server, None
        if server is not None:
            server.close()
        # Keep-alive connections must not outlive the listener.
        for writer in list(self.pipes):
            writer.close()

    async def _pipe(self, reader, writer):
        # A connection accepted just before the close, or still connecting upstream, must not escape it.
        if not self.accepting:
            writer.close()
            return
        if self.stalled:
            self.pipes.add(writer)
            try:
                while await reader.read(65536):
                    pass
            except OSError:
                pass
            finally:
                writer.close()
                self.pipes.discard(writer)
            return
        self.pipes.add(writer)
        try:
            upstream_reader, upstream_writer = await asyncio.open_connection("127.0.0.1", self.target)
        except OSError:
            writer.close()
            self.pipes.discard(writer)
            return
        ends = {writer, upstream_writer}
        self.pipes |= ends
        if not self.accepting:
            for end in ends:
                end.close()

        async def pump(source, sink):
            try:
                while data := await source.read(65536):
                    sink.write(data)
                    await sink.drain()
            except OSError:
                pass
            finally:
                sink.close()
        await asyncio.gather(pump(reader, upstream_writer), pump(upstream_reader, writer))
        self.pipes -= ends


def ingress_rules():
    """The 503 routing, headers and static files of deploy/nginx.conf, read from the file so this emulation cannot drift."""
    config = (ROOT / "deploy" / "nginx.conf").read_text()

    def block(opening):
        return re.search(re.escape(opening) + r" \{(.*?)\n    \}", config, re.S).group(1)

    def headers(text):
        return [(name.lower().encode(), value.encode()) for name, value in re.findall(r'add_header (\S+) "([^"]*)" always;', text)]
    routing = re.search(r'map "\$request_method\|\$uri\|\$http_accept" \$photohost_unavailable_target \{(.*?)\n\}', config, re.S).group(1)
    return {
        "default": re.search(r"^\s*default (@\w+);", routing, re.M).group(1),
        "routes": [(re.compile(pattern[1:]), target) for pattern, target in re.findall(r'^\s*"(~[^"]+)" (@\w+);', routing, re.M)],
        "page": headers(block("location @photohost_unavailable_page")),
        "json": headers(block("location @photohost_unavailable_json")),
        "json_body": re.search(r"return 503 '([^']+)';", block("location @photohost_unavailable_json")).group(1).encode(),
        "static": headers(block("location /photos/_unavailable/")),
    }


def with_outage_switch(app, gate):
    """On the gate's port only, answer like the ingress does around an outage.

    POST /__test__/outage on the normal port sets {"mode": "up" | "unavailable" | "stopped" | "stalled", "build": str | null,
    "notice": object | null}. Stopped closes the listener; stalled keeps it open but never answers; unavailable
    answers 503 as nginx does with the API down.
    """
    rules = ingress_rules()
    state = {"mode": "up", "build": None, "notice": None}

    async def respond(send, status, headers, body, method, content_type):
        await send({"type": "http.response.start", "status": status,
                    "headers": [*headers, (b"content-type", content_type.encode()), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": b"" if method == "HEAD" else body})

    async def control(receive, send):
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        state.update(json.loads(body))
        gate.set_open(state["mode"] != "stopped", state["mode"] == "stalled")
        await respond(send, 200, [(b"cache-control", b"no-store")], json.dumps(state).encode(), "POST", "application/json")

    async def static(path, method, send):
        name = path.removeprefix("/photos/_unavailable/") or "index.html"
        if name == "notice.json" and state["notice"] is not None:
            body = json.dumps(state["notice"]).encode()
        elif "/" not in name and (MAINTENANCE_FILES / name).is_file():
            body = (MAINTENANCE_FILES / name).read_bytes()
        else:
            return await respond(send, 404, [], b"not found", method, "text/plain")
        await respond(send, 200, rules["static"], body, method, CONTENT_TYPES.get(Path(name).suffix, "text/plain"))

    async def unavailable(path, method, accept, send):
        target = rules["default"]
        for pattern, routed in rules["routes"]:
            if pattern.search(f"{method}|{path}|{accept}"):
                target = routed
                break
        if target == "@photohost_unavailable_page":
            await respond(send, 503, rules["page"], (MAINTENANCE_FILES / "index.html").read_bytes(), method, "text/html")
        else:
            await respond(send, 503, rules["json"], rules["json_body"], method, "application/json")

    async def wrapped(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)
        path, method = scope["path"], scope["method"]
        if path == "/__test__/outage" and method == "POST":
            return await control(receive, send)
        headers = {name: value for name, value in scope["headers"]}
        if not headers.get(b"host", b"").endswith(f":{GATE_PORT}".encode()):
            return await app(scope, receive, send)
        if path == "/photos":
            return await respond(send, 308, [(b"location", b"/photos/")], b"", method, "text/html")
        if path.startswith("/photos/_unavailable/"):
            return await static(path, method, send)
        if state["mode"] == "unavailable" and path.startswith("/photos/") and path != "/photos/api/client-timing":
            return await unavailable(path, method, headers.get(b"accept", b"").decode(), send)

        async def send_with_build(message):
            if message["type"] == "http.response.start" and state["build"] is not None:
                kept = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"x-photohost-build"]
                message["headers"] = [*kept, (b"x-photohost-build", state["build"].encode())]
            await send(message)
        await app(scope, receive, send_with_build)
    return wrapped


def main():
    # Playwright kills this server without running finally blocks, so reap stale roots from earlier runs.
    for stale in Path(tempfile.gettempdir()).glob("browser-data-*"):
        if time.time() - stale.stat().st_mtime > 3600:
            shutil.rmtree(stale, ignore_errors=True)
    root = Path(tempfile.mkdtemp(prefix="browser-data-"))
    database = root / "photos.sqlite"
    migrate(database)
    db = connect("migrate", database)
    for pid in range(1, 241):
        digest = f"{pid:064x}"
        db.execute("INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at,width,height,junk_tier,thumbs_ready_at) "
                   "VALUES (?,1,?,'jpg',1000,?,640,480,'none',?)",
                   (pid, digest, f"2024-{12 - (pid - 1) // 20:02d}-{1 + (pid - 1) % 20:02d}T12:00:00Z", utcnow()))
        thumb = thumbnail_path(digest, 256, root)
        thumb.parent.mkdir(parents=True, exist_ok=True)
        image = Image.new("RGB", (256, 200), (70 + pid % 100, 100 + pid % 75, 80 + pid % 125))
        ImageDraw.Draw(image).text((20, 20), f"Browser test fixture {pid}", fill="white")
        image.save(thumb)
        if pid == 1:
            preview = thumbnail_path(digest, 1600, root)
            preview.parent.mkdir(parents=True, exist_ok=True)
            image.save(preview)
        db.execute("INSERT INTO vec_photos VALUES (?,?)", (pid, struct.pack("<768f", 1.0, *([0.0] * 767))))
    db.execute("INSERT INTO face_clusters VALUES (1,'test',?)", (utcnow(),))
    db.execute("INSERT INTO faces VALUES (1,1,.25,.25,.5,.5,.99,1,'test')")
    locations = [
        ("United States", "Illinois", "Springfield", 1),
        ("United States", "Illinois", "Chicago", 2),
        ("United States", "Illinois", "Springfield", 3),
        ("United States", "Illinois", None, 4),
        ("United States", "Illinois", "", 5),
        ("United States", "Missouri", "Springfield", 6),
        ("Canada", "Illinois", "Toronto", 7),
        ("United States", None, "Paris", 8),
        ("United States", "", "Paris", 9),
        (None, "Texas", "Austin", 10),
        ("", "Texas", "Austin", 11),
    ]
    db.executemany("UPDATE photos SET country=?,region=?,city=? WHERE id=?", locations)
    db.execute("INSERT INTO dup_group_members VALUES (200,200,1)")
    for pid in range(200, 214):
        original = original_path(f"{pid:064x}", "jpg", root)
        original.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (1200, 900), (110, 150, 100)).save(original)
        if pid == 200:
            continue
        db.execute("INSERT INTO dup_group_members VALUES (?,200,0)", (pid,))
        pair = db.execute("SELECT inputs FROM v_duplicate_pairs WHERE photo_id=?", (pid,)).fetchone()
        db.execute(
            """INSERT INTO duplicate_evaluations(photo_id,keeper_id,version,inputs,outcome,evidence,evaluated_at)
               VALUES (?,200,?,?,'propose',?,?)""",
            (pid, DUPLICATE_SHADOW_VERSION, pair["inputs"],
             json.dumps({"match_class": "identical_pixels", "reason": "Identical oriented decoded RGB pixels.",
                         "checks": {"decoded_pixels_equal": True}}), utcnow()))
    db.execute("UPDATE photos SET decision='keep' WHERE id=213")
    db.close()
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=(
        {"user_code": "TEST-CODE", "verification_uri": "https://microsoft.com/devicelogin", "expires_in": 900, "message": "Test-only sign in"}
        if request.url.path.endswith("device-code") else
        {"folders": [{"id": "test-pictures", "name": "Pictures", "drive_id": "test-drive", "path": "/Pictures"}]}
    )))
    # lan.test stands for the plain-HTTP LAN address, which is not a secure context.
    core = create_app(db_path=database, store_root=root, sync_transport=transport,
                      text_encoder=lambda text: [1.0] + [0.0] * 767,
                      allowed_hosts=["localhost", "127.0.0.1", "::1", "lan.test"])
    app = with_outage_switch(with_production_csp(core), Gate(GATE_PORT, APP_PORT))
    try:
        uvicorn.run(app, host="127.0.0.1", port=APP_PORT, log_level="warning")
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
