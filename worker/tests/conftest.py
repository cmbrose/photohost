import hashlib
import io
import shutil
import uuid
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

from contracts import connect, original_path, transaction
from contracts.migrate import migrate
from worker.pipeline import Worker


class Clock:
    value = "2026-01-02T03:04:05Z"

    def __call__(self):
        return self.value


class NoThrottle:
    def allowed(self, *args):
        return True

    def rest(self, *args):
        pass


class StubModels:
    def embed(self, image):
        result = np.zeros(768, dtype="<f4")
        result[0] = 1
        return result

    def faces(self, image):
        return []

    def classify(self, embedding, labels):
        return {label["id"]: .99 if label["name"] == "screenshots" else .1 for label in labels}

    def release(self):
        pass


@pytest.fixture
def store():
    root = Path(__file__).parent / ".runs" / uuid.uuid4().hex
    root.mkdir(parents=True)
    path = root / "db" / "photos.sqlite"
    migrate(path)
    seed = connect("migrate", path)
    db = connect("worker", path)
    clock = Clock()
    worker = Worker(db=db, root=root, models=StubModels(), governor=NoThrottle(), clock=clock)
    worker.refresh()
    def add_photo(size=(96, 64), owner=1, name="IMG_20260101_120000.jpg", exif=None, color="red", ext="jpg"):
        image = Image.new("RGB", size, color)
        ImageDraw.Draw(image).rectangle((size[0] // 4, size[1] // 4, size[0] // 2, size[1] // 2), fill="blue")
        output = io.BytesIO()
        if ext == "heic":
            from pillow_heif import register_heif_opener
            register_heif_opener()
        image.save(output, format="HEIF" if ext == "heic" else "JPEG", **({"exif": exif} if exif else {}))
        content = output.getvalue()
        sha = hashlib.sha256(content).hexdigest()
        target = original_path(sha, ext, root)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        with transaction(seed):
            seed.execute("INSERT OR IGNORE INTO users VALUES (?,'test',?)", (owner, clock()))
            photo = seed.execute(
                "INSERT INTO photos(owner_id,sha256,ext,bytes,ingested_at) VALUES (?,?,?,?,?)",
                (owner, sha, ext, len(content), clock())).lastrowid
            source = seed.execute(
                "INSERT INTO sources(owner_id,kind,drive_id,folder_item_id,path,added_at) VALUES (?,'onedrive',?,?,?,?)",
                (owner, str(photo), str(photo), "/", clock())).lastrowid
            seed.execute(
                "INSERT INTO source_items(source_id,drive_item_id,path,name,photo_id,first_seen_at) VALUES (?,?,?,?,?,?)",
                (source, str(photo), "/" + name, name, photo, clock()))
        return photo, target
    yield root, seed, db, worker, add_photo, clock
    db.close()
    seed.close()
    shutil.rmtree(root)
    try:
        root.parent.rmdir()
    except OSError:
        pass
