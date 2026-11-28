import json
import sqlite3
import sys
from pathlib import Path

from .db import connect, transaction, utcnow
from .constants import SCHEMA_VERSION
from .store import data_root

DEFAULTS = {
    "review.group_replay_v1": True,
    "feedback.face_v1": True, "feedback.face_check_v1": True, "feedback.face_check_targeted_v1": True,
    "sync.poll_minutes": 10, "junk.grace_days": 30,
    "junk.auto_threshold": 0.95, "junk.triage_threshold": 0.5,
    "limits.download_concurrency": 2, "limits.download_mbps": 20,
    "limits.gpu_vram_gb": 4, "limits.gpu_duty_cycle": 0.5,
    "limits.yield_gpu_util": 0.3, "limits.yield_cpu_load": 0.7,
    "limits.full_speed_hours": None,
}
LABELS = {
    "portrait": ["a portrait photo of a person", "a close-up photo of a person's face", "a selfie"],
    "group": ["a group photo of people", "a photo of a group of people posing together",
              "a photo of a crowd of people"],
    "kids": ["a photo of a baby", "a photo of a newborn baby", "a photo of a toddler", "a photo of a child"],
    "pets": ["a photo of a dog", "a photo of a cat", "a photo of a pet"],
    "landscape": ["a landscape photo", "a photo of mountains", "a photo of a beach", "a scenic nature photo"],
    "travel": ["a vacation photo", "a photo of a famous landmark", "a travel photo of a city"],
    "events": ["a photo of a wedding", "a photo of a birthday party", "a photo of a celebration",
               "a photo of a party"],
    "sports": ["a photo of a person running a race", "a photo of people playing sports",
               "a photo of an athlete"],
    "home and garden": ["a photo of a house", "a photo of a room inside a home", "a photo of a garden"],
    "vehicles": ["a photo of a car", "a photo of a truck", "a photo of a motorcycle"],
    "food": ["a photo of food", "a photo of a meal on a plate", "a photo of a dessert"],
    "documents and receipts": ["a photo of a document", "a photo of a receipt", "a photo of a paper with text"],
    "screenshots": ["a screenshot of a phone screen", "a screenshot of a computer screen",
                    "a screenshot of an app"],
    "memes": ["a meme with text caption", "an internet meme", "an image macro with bold white text"],
}
JUNK_LABELS = ("food", "documents and receipts", "screenshots", "memes")


def migrate(path=None):
    path = Path(path or data_root() / "db" / "photos.sqlite")
    path.parent.mkdir(parents=True, exist_ok=True)
    db = connect("migrate", path, check_version=False)
    db.execute("CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL) STRICT")
    applied = {r[0] for r in db.execute("SELECT version FROM schema_migrations")}
    files = sorted((Path(__file__).parent / "migrations").glob("*.sql"))
    unknown = applied - {int(file.stem.split("_")[0]) for file in files}
    if unknown:
        db.close()
        # Deploying older code over a newer database would only fail later, at request time.
        raise RuntimeError(f"Database has migrations this code does not know: {sorted(unknown)}. "
                           "Deploy a tree that contains the currently deployed commit.")
    for file in files:
        version = int(file.stem.split("_")[0])
        if version in applied:
            continue
        sql = file.read_text(encoding="utf-8")
        try:
            db.executescript("BEGIN IMMEDIATE;\n" + sql + f"\nINSERT INTO schema_migrations VALUES ({version}, '{utcnow()}');\nCOMMIT;")
        except BaseException:
            if db.in_transaction:
                db.rollback()
            raise
    with transaction(db):
        db.execute("INSERT OR IGNORE INTO users VALUES (1, 'My library', ?)", (utcnow(),))
        db.executemany("INSERT OR IGNORE INTO settings VALUES (?,?,?)",
                       [(k, json.dumps(v), utcnow()) for k, v in DEFAULTS.items()])
        db.executemany("INSERT OR IGNORE INTO labels(name,prompts,junk_reason) VALUES (?,?,?)", [
            (name, json.dumps(prompts), name if name in JUNK_LABELS else None)
            for name, prompts in LABELS.items()])
        # Upgrade the original one-line defaults unless the user has edited them.
        db.executemany("UPDATE labels SET prompts=? WHERE name=? AND prompts=?", [
            (json.dumps(prompts), name, json.dumps([f"a photo of {name}"])) for name, prompts in LABELS.items()])
    db.close()


def needs_migration(path=None):
    """Read-only deploy preflight. Unknown versions are not a maintenance upgrade."""
    path = Path(path or data_root() / "db" / "photos.sqlite")
    known = {int(f.stem.split("_")[0]) for f in (Path(__file__).parent / "migrations").glob("*.sql")}
    if max(known) != SCHEMA_VERSION:
        raise RuntimeError("Migration files do not match SCHEMA_VERSION")
    if not path.exists():
        return True
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='schema_migrations'").fetchone():
            return True
        applied = {v for v, in db.execute("SELECT version FROM schema_migrations")}
    if applied - known:
        raise RuntimeError(f"Database has migrations this code does not know: {sorted(applied - known)}")
    return applied != known


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        sys.exit(42 if needs_migration() else 0)
    if sys.argv[1:]:
        sys.exit("Usage: python -m contracts.migrate [--check]")
    migrate()
