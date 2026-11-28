"""Nightly, consistent SQLite snapshots with bounded retention."""

import logging
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path

from contracts import connect, utcnow
from contracts.store import data_root

log = logging.getLogger(__name__)


def nightly_backup(db_path=None, root: Path | None = None) -> dict:
    directory = (root or data_root()) / "backups"
    directory.mkdir(parents=True, exist_ok=True)
    date = datetime.now().date().isoformat()
    destination = directory / f"photos-{date}.sqlite"
    if destination.is_symlink():
        raise ValueError("Backup destination must not be a symbolic link")
    if not destination.is_file():
        staging = directory / f".photos-{date}-{uuid.uuid4().hex}.sqlite"
        source = target = None
        try:
            source = connect("api", db_path)
            target = sqlite3.connect(staging)
            # backup() obtains a consistent SQLite snapshot without holding an
            # application write transaction or copying a live WAL by hand.
            source.backup(target, pages=128, sleep=0.05)
            target.close()
            target = None
            source.close()
            source = None
            staging.replace(destination)
        finally:
            if target:
                target.close()
            if source:
                source.close()
            staging.unlink(missing_ok=True)
    entries = list(directory.glob("photos-????-??-??.sqlite"))
    snapshots = sorted((path for path in entries if not path.is_symlink() and path.is_file()), reverse=True)
    if len(snapshots) != len(entries):
        log.warning("Ignoring %d non-regular backup entries during retention", len(entries) - len(snapshots))
    for path in snapshots[7:]:
        path.unlink()
    return {"state": "ok", "date": date, "file": destination.name,
            "checked_at": utcnow(), "retained": min(len(snapshots), 7)}
