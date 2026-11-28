import hashlib
import io
from pathlib import Path

from PIL import Image, ImageDraw

from contracts import connect, original_path, thumbnail_path, transaction, utcnow
from contracts.migrate import migrate


def image_bytes(color="#49776c", size=(640, 480)) -> bytes:
    image = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(image)
    draw.rectangle((50, 80, 250, 300), fill="#e6c482")
    draw.ellipse((300, 120, 450, 270), fill="#bfd5d0")
    stream = io.BytesIO()
    image.save(stream, format="JPEG")
    return stream.getvalue()


def seed_library(root: Path) -> list[int]:
    """Create a small processed library for manual/HTTP smoke tests only."""
    root = Path(root)
    path = root / "db" / "photos.sqlite"
    migrate(path)
    db = connect("migrate", path)
    ids = []
    for index, color in enumerate(("#49776c", "#b9764d", "#527891")):
        content = image_bytes(color)
        digest = hashlib.sha256(content).hexdigest()
        original = original_path(digest, "jpg", root)
        original.parent.mkdir(parents=True, exist_ok=True)
        original.write_bytes(content)
        for size in (256, 1600):
            image = Image.open(io.BytesIO(content))
            image.thumbnail((size, size))
            thumbnail = thumbnail_path(digest, size, root)
            thumbnail.parent.mkdir(parents=True, exist_ok=True)
            image.save(thumbnail, format="WEBP")
        with transaction(db):
            db.execute(
                """INSERT OR IGNORE INTO photos(owner_id,sha256,ext,bytes,ingested_at,
                   width,height,taken_at_local,taken_at_source,junk_tier,junk_score,
                   junk_reason,junk_tiered_at,thumbs_ready_at)
                   VALUES (1,?,'jpg',?,?,640,480,?,'filename',?,?,?,?,?)""",
                (digest, len(content), utcnow(), f"2026-0{index + 7}-14T12:00:00Z",
                 "triage" if index == 2 else "none", 0.6 if index == 2 else 0.1,
                 "dark" if index == 2 else None, utcnow(), utcnow()),
            )
            photo = db.execute("SELECT id FROM photos WHERE sha256=?", (digest,)).fetchone()[0]
            db.execute("INSERT OR REPLACE INTO photo_labels VALUES (?,1,0.8)", (photo,))
            ids.append(photo)
    db.close()
    return ids
