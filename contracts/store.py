import json
import os
import re
from pathlib import Path


# Written once into a real originals store (deploy/storage_migrate.py mark, deploy/storage.sh).
# Its absence means the directory is an empty mount point, not the library.
ORIGINALS_MARKER = ".photohost-originals"


class StorageUnavailable(RuntimeError):
    pass


def data_root() -> Path:
    return Path(os.environ.get("PHOTOHOST_ROOT", "/srv/photohost"))


def require_originals_marker(root: Path | None = None) -> None:
    """Refuse to treat an unmounted or empty directory as the originals store.

    Enabled by PHOTOHOST_REQUIRE_ORIGINALS_MARKER=1 (set in compose.yml) so a
    missing external drive can never look like a library whose files were all deleted.
    """
    if os.environ.get("PHOTOHOST_REQUIRE_ORIGINALS_MARKER") != "1":
        return
    marker = (root or data_root()) / "originals" / ORIGINALS_MARKER
    try:
        present = marker.is_file()
    except OSError:
        # A detached or failing volume often reports I/O errors rather than "not found".
        present = False
    if not present:
        raise StorageUnavailable(
            f"{marker} is missing or unreadable: the originals storage is not mounted, was not initialized "
            "or has failed. Refusing to continue; run Start-PhotoHost.ps1 so it can mount the storage volume.")
    expected = os.environ.get("PHOTOHOST_EXPECTED_ORIGINALS_ID")
    if expected:
        try:
            valid = (re.fullmatch(r"[a-f0-9]{32}", expected) and not marker.is_symlink()
                     and marker.stat().st_size <= 4096)
            value = json.loads(marker.read_text(encoding="utf-8")) if valid else {}
        except (OSError, ValueError):
            value = {}
        if not isinstance(value, dict) or value.get("store") != "photohost-originals" or value.get("id") != expected:
            raise StorageUnavailable("The originals marker does not match the configured library identity.")


def _hash(value: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError("Invalid SHA-256")
    return value


def original_path(sha256: str, ext: str, root: Path | None = None) -> Path:
    value = _hash(sha256)
    if ext not in ("jpg", "heic", "png", "webp"):
        raise ValueError("Unsupported image extension")
    return (root or data_root()) / "originals" / value[:2] / value[2:4] / f"{value}.{ext}"


def thumbnail_path(sha256: str, size: int, root: Path | None = None) -> Path:
    value = _hash(sha256)
    if size not in (256, 1600):
        raise ValueError("Unsupported thumbnail size")
    return (root or data_root()) / "derived" / "thumbs" / value[:2] / value[2:4] / f"{value}_{size}.webp"
