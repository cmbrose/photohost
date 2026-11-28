"""Operator-invoked network provisioning; never imported by the worker loop.

Model artifacts are fetched from pinned, immutable locations and verified
against SHA-256 digests before they are installed. Update a pin only after
reviewing the upstream change, together with the matching digest.
"""
import argparse
import hashlib
import os
import shutil
import urllib.request
import zipfile
from pathlib import Path

from contracts import data_root
from contracts.constants import (
    FACE_DETECTOR_FILENAME, FACE_MODEL_DIRECTORY, FACE_RECOGNIZER_FILENAME, IMAGE_CHECKPOINT_FILENAME,
)

SIGLIP_REPOSITORY = "timm/ViT-B-16-SigLIP"
SIGLIP_REVISION = "41f575766f40e752fdd1383e9565b7f02388c1c4"
SIGLIP_WEIGHTS = ("open_clip_model.safetensors", "81942ea8c09b9e41963357cca5d2682118bf7eb7491c2ae51a28bc4f4f95b194")
SIGLIP_TOKENIZER = {
    "tokenizer.json": "83051c8005acc696637fe0c62c711ecee4b59083b4cf07ff9ad5f637eb2a3d2a",
    "tokenizer_config.json": "8571e0cf70f7ae095c5c544ab94b7967e94c79262202d61604da10cbe426cecb",
    "special_tokens_map.json": "3a60d3bb0808e7e629845031c2d720d33c2aceee1a6c535255de15d45b9f1ac7",
}
FACE_WEIGHTS = (
    (FACE_DETECTOR_FILENAME,
     "https://media.githubusercontent.com/media/opencv/opencv_zoo/"
     "48b10fa505aeb51fbd127fc60a5c660040e823b7/models/face_detection_yunet/"
     "face_detection_yunet_2023mar.onnx",
     "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"),
    (FACE_RECOGNIZER_FILENAME,
     "https://media.githubusercontent.com/media/onnx/models/"
     "4c46cd00fbdb7cd30b6c1c17ab54f2e1f4f7b177/validated/vision/body_analysis/arcface/model/"
     "arcfaceresnet100-8.onnx",
     "f3a6bc281e72f88862f5748b53be3d76b3b48f8f1ab1f4a537941bdc4e1b01da"),
)
GEONAMES_URL = "https://download.geonames.org/export/dump/"
# GeoNames dumps change daily, so they cannot be digest-pinned; they are parsed
# as plain text and size-capped instead.
GEONAMES_MAX_BYTES = 256 * 1024**2
CHUNK = 1024**2


class IntegrityError(RuntimeError):
    pass


def huggingface_url(filename):
    return f"https://huggingface.co/{SIGLIP_REPOSITORY}/resolve/{SIGLIP_REVISION}/{filename}"


def sha256(path):
    with Path(path).open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def download(url, target, sha256=None, max_bytes=None):
    """Stream to a partial file, verify, then atomically install."""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".partial")
    try:
        digest = hashlib.sha256()
        size = 0
        with urllib.request.urlopen(url, timeout=60) as response, partial.open("wb") as output:
            while chunk := response.read(CHUNK):
                size += len(chunk)
                if max_bytes is not None and size > max_bytes:
                    raise IntegrityError(f"{url} exceeds {max_bytes} bytes")
                digest.update(chunk)
                output.write(chunk)
        if sha256 is not None and digest.hexdigest() != sha256:
            raise IntegrityError(f"{url} SHA-256 {digest.hexdigest()} does not match pinned {sha256}")
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)


def provision_siglip(root):
    models = Path(root) / "models"
    filename, digest = SIGLIP_WEIGHTS
    download(huggingface_url(filename), models / IMAGE_CHECKPOINT_FILENAME, digest)
    for name, digest in SIGLIP_TOKENIZER.items():
        download(huggingface_url(name), models / "siglip" / "tokenizer" / name, digest)


def provision_faces(root):
    directory = Path(root) / "models" / FACE_MODEL_DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    for name, url, expected in FACE_WEIGHTS:
        target = directory / name
        if target.is_file() and sha256(target) == expected:
            continue
        download(url, target, expected)


def provision_geonames(root):
    directory = Path(root) / "models" / "geonames"
    directory.mkdir(parents=True, exist_ok=True)
    archive = directory / "cities500.zip"
    download(GEONAMES_URL + "cities500.zip", archive, max_bytes=GEONAMES_MAX_BYTES)
    try:
        with zipfile.ZipFile(archive) as source:
            if source.getinfo("cities500.txt").file_size > GEONAMES_MAX_BYTES:
                raise IntegrityError("cities500.txt exceeds the size cap")
            with source.open("cities500.txt") as content:
                partial = directory / "cities500.txt.partial"
                with partial.open("wb") as target:
                    shutil.copyfileobj(content, target)
                os.replace(partial, directory / "cities500.txt")
    finally:
        archive.unlink(missing_ok=True)
    for name in ("admin1CodesASCII.txt", "countryInfo.txt"):
        download(GEONAMES_URL + name, directory / name, max_bytes=GEONAMES_MAX_BYTES)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Explicitly download model weights or GeoNames data")
    parser.add_argument("component", choices=("siglip", "faces", "geonames", "all"))
    parser.add_argument("--root", type=Path, default=data_root())
    args = parser.parse_args(argv)
    for component, function in (("siglip", provision_siglip), ("faces", provision_faces), ("geonames", provision_geonames)):
        if args.component in (component, "all"):
            function(args.root)


if __name__ == "__main__":
    main()