import hashlib
import json

from .constants import FACE_VERSION

# Group available faces when present, but do not block duplicate detection on them.
DEPENDENCIES = {"metadata": (), "thumbs": ("metadata",), "phash": (), "embed": (),
                "faces": ("thumbs",), "geocode": ("metadata",), "classify": ("embed", "metadata"),
                "group": ("metadata", "phash", "embed")}
METADATA_VERSION = "metadata:1"
THUMB_VERSION = "vips:256:1600:1"


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def shared_base_versions():
    return {"metadata": METADATA_VERSION, "thumbs": THUMB_VERSION, "faces": FACE_VERSION}


def stage_version(stage, base_versions):
    dependencies = DEPENDENCIES[stage]
    version = base_versions[stage]
    if dependencies:
        version += ":" + digest([stage_version(dependency, base_versions) for dependency in dependencies])
    return version


def current_faces_stage_version():
    return stage_version("faces", shared_base_versions())
