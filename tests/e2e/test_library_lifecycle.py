import hashlib
import subprocess
import sys

import httpx
import numpy as np
from fastapi.testclient import TestClient
from PIL import Image

from api.app import create_app
from contracts import connect, original_path, thumbnail_path
from contracts.constants import IMAGE_DIM
from contracts.migrate import migrate
from fixtures.library import image_bytes
from sync.graph import GraphSource
from sync.service import SyncService
from worker.governor import Governor
from worker.pipeline import Worker


class Token:
    def token(self, *, refresh=False):
        return "offline-fixture-token"


class Models:
    def embed(self, image):
        return np.ones(IMAGE_DIM, dtype=np.float32)

    def faces(self, image):
        return []

    def classify(self, embedding, labels):
        return {label["id"]: 0.1 for label in labels}

    def release(self):
        pass


def test_source_to_browse_purge_and_verified_restore(tmp_path):
    root = tmp_path / "store"
    db_path = root / "db" / "photos.sqlite"
    migrate(db_path)
    content = image_bytes()
    digest = hashlib.sha256(content).hexdigest()
    downloads = []

    def graph_handler(request):
        assert request.method == "GET"
        if request.url.path.endswith("/content"):
            downloads.append(request.url.path)
            return httpx.Response(200, content=content)
        if request.url.path.endswith("/delta"):
            return httpx.Response(200, json={
                "value": [
                    {"id": item_id, "name": "20260914_120000.jpg", "cTag": "v1",
                     "size": len(content), "file": {"mimeType": "image/jpeg"},
                     "photo": {"takenDateTime": "2026-09-14T12:00:00Z"}}
                    for item_id in ("item-a", "item-b")
                ],
                "@odata.deltaLink": "https://graph.microsoft.com/v1.0/checkpoint",
            })
        assert request.url.path.endswith("/checkpoint")
        return httpx.Response(200, json={
            "value": [], "@odata.deltaLink": str(request.url),
        })

    app = create_app(
        db_path=db_path, store_root=root,
        text_encoder=lambda text: [1 / np.sqrt(IMAGE_DIM)] * IMAGE_DIM,
    )
    with httpx.Client(transport=httpx.MockTransport(graph_handler)) as transport, TestClient(app) as client:
        added = client.post("/photos/api/sources", json={
            "drive_id": "drive", "folder_item_id": "folder", "path": "/Camera Roll",
        })
        assert added.status_code == 201, added.text
        sync = SyncService(GraphSource(Token(), client=transport), root=root, db_path=db_path)
        assert sync.run_once()
        assert len(downloads) == 2
        assert sync.run_once()
        assert len(downloads) == 2
        reader = connect("api", db_path)
        assert reader.execute("SELECT count(*) FROM source_items").fetchone()[0] == 2
        assert reader.execute("SELECT count(*) FROM photos").fetchone()[0] == 1
        reader.close()

        worker_db = connect("worker", db_path)
        worker = Worker(
            worker_db, root, models=Models(),
            governor=Governor(load_probe=lambda gpu=False: (0, 0), sleep=lambda delay: None),
        )
        assert worker.cycle() == {"done": 8, "failed": 0, "skipped": 0}
        assert worker.cycle() == {"done": 0, "failed": 0, "skipped": 0}
        worker_db.close()
        with Image.open(thumbnail_path(digest, 256, root)) as thumbnail:
            assert thumbnail.format == "WEBP"
            assert thumbnail.size == (256, 192)

        listing = client.get("/photos/api/photos").json()
        assert listing["total"] == 1
        photo = listing["items"][0]
        photo_id = photo["id"]
        assert photo["width"] == 640
        assert photo["height"] == 480
        assert photo["taken_at_source"] == "onedrive"
        assert client.get(photo["thumbnail_url"]).headers["content-type"] == "image/webp"
        assert client.get(photo["original_url"]).content == content
        assert len(client.get(f"/photos/api/photos/{photo_id}").json()["source_items"]) == 2
        search = client.get("/photos/api/search", params={"q": "synthetic scene"})
        assert search.status_code == 200, search.text
        assert search.json()["items"][0]["id"] == photo_id

        decision = client.post("/photos/api/decisions", json={"photo_ids": [photo_id], "decision": "junk"})
        assert decision.status_code == 200
        assert client.get("/photos/api/photos").json()["total"] == 0
        clock = connect("migrate", db_path)
        clock.execute("UPDATE photos SET decided_at='2000-01-01T00:00:00Z' WHERE id=?", (photo_id,))
        clock.close()
        assert sync.run_once()
        assert not original_path(digest, "jpg", root).exists()
        assert thumbnail_path(digest, 256, root).exists()
        unavailable = client.get(photo["original_url"])
        assert unavailable.status_code == 410
        assert "no-store" in unavailable.headers["cache-control"]
        assert client.post(f"/photos/api/photos/{photo_id}/restore").status_code == 200
        assert sync.run_once()
        assert len(downloads) == 3
        assert original_path(digest, "jpg", root).read_bytes() == content
        assert client.get("/photos/api/photos").json()["total"] == 1
        assert client.get(photo["original_url"]).content == content

    result = subprocess.run(
        [sys.executable, "-m", "worker", "--once", "--root", str(root)],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
