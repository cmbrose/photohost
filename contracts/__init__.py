"""Shared, versioned storage and ownership contract."""
from .db import connect, transaction, utcnow
from .store import (original_path, thumbnail_path, data_root, require_originals_marker,
                    StorageUnavailable, ORIGINALS_MARKER)
from .constants import SCHEMA_VERSION, IMAGE_MODEL, IMAGE_DIM, FACE_MODEL, FACE_DIM, STAGES

__all__ = ["connect", "transaction", "utcnow", "original_path", "thumbnail_path",
           "data_root", "require_originals_marker", "StorageUnavailable", "ORIGINALS_MARKER",
           "SCHEMA_VERSION", "IMAGE_MODEL", "IMAGE_DIM", "FACE_MODEL",
           "FACE_DIM", "STAGES"]
