"""Transient, loopback-only browser fixture. Never used by production startup."""

import json
import re
import shutil
import struct
import tempfile
import time
from pathlib import Path

import httpx
import uvicorn
from PIL import Image, ImageDraw

from api.app import create_app
from contracts import connect, original_path, thumbnail_path, utcnow
from contracts.constants import DUPLICATE_SHADOW_VERSION
from contracts.migrate import migrate


def with_production_csp(app):
    """Send the deployed proxy's Content-Security-Policy so browser tests fail on anything it would block."""
    config = (Path(__file__).resolve().parents[2] / "deploy" / "nginx.conf").read_text()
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
    app = with_production_csp(create_app(db_path=database, store_root=root, sync_transport=transport,
                                         text_encoder=lambda text: [1.0] + [0.0] * 767))
    try:
        uvicorn.run(app, host="127.0.0.1", port=18080, log_level="warning")
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
