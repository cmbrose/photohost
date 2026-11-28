"""Optional private hints for ordering eligible face reviews, never for labeling."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from contracts import data_root

MAX_BYTES = 2 * 1024 * 1024


class PriorityEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    owner_id: int = Field(gt=0)
    face_id: int = Field(gt=0)
    person_id: int = Field(gt=0)
    photo_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class PriorityFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1]
    generated_at: datetime
    entries: list[PriorityEntry] = Field(max_length=20000)


def read_manifest(root, filename, schema):
    path = (root or data_root()) / "models" / filename
    try:
        with path.open("rb") as stream:
            content = stream.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(content) > MAX_BYTES:
        raise ValueError("Face review manifest exceeds the size limit")
    manifest = schema.model_validate(json.loads(content))
    generated = manifest.generated_at
    if generated.tzinfo is None:
        raise ValueError("Face review manifest requires a timezone")
    age = datetime.now(timezone.utc) - generated
    if age < -timedelta(minutes=5):
        raise ValueError("Face review manifest is dated in the future")
    if age > timedelta(days=30):
        return None
    return manifest


def load_face_priority(root: Path | None):
    manifest = read_manifest(root, "face-review-priority.json", PriorityFile)
    if manifest is None:
        return set()
    return {(entry.owner_id, entry.face_id, entry.person_id, entry.photo_sha256)
            for entry in manifest.entries}
