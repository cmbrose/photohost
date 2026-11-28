import math
import os
import re
from datetime import datetime, timezone

import numpy as np
from PIL import Image, ImageOps
from pillow_heif import register_heif_opener

from contracts import thumbnail_path

# Must run before pyvips is imported: libvips links Debian's older libheif, and if it
# loads first pillow-heif's decoder binds to it and segfaults on HEIC input.
register_heif_opener()

# Originals come from OneDrive folders that may be shared, so they are untrusted input.
# Decode only these containers, identified by content rather than file name, so a
# renamed TIFF/FPX/PSD/etc. never reaches a rarely exercised decoder.
DECODERS = {"jpg": "JPEG", "png": "PNG", "webp": "WEBP", "heic": "HEIF"}


def image_kind(path):
    with open(path, "rb") as file:
        head = file.read(12)
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp":
        return "heic"
    raise ValueError("Unsupported or mislabeled image content")


def _open(path):
    return Image.open(path, formats=(DECODERS[image_kind(path)],))


def open_image(path):
    with _open(path) as image:
        return ImageOps.exif_transpose(image).convert("RGB")


def parse_date(value):
    if not value:
        return None
    value = str(value).strip().rstrip("\x00")
    if re.match(r"^\d{4}:\d\d:\d\d", value):
        value = value[:10].replace(":", "-") + value[10:]
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def filename_date(name):
    match = re.search(r"(?<!\d)(20\d{2})[-_]?(\d{2})[-_]?(\d{2})"
                      r"(?:[T _-]?(\d{2})[._:-]?(\d{2})[._:-]?(\d{2}))?", name)
    if match:
        try:
            return datetime(*(int(v or 0) for v in match.groups()))
        except ValueError:
            pass
    return None


def _coordinate(gps, key, ref, limit):
    try:
        parts = gps[key]
        value = float(parts[0]) + float(parts[1]) / 60 + float(parts[2]) / 3600
        direction = gps[ref]
        if isinstance(direction, bytes):
            direction = direction.decode("ascii")
        if direction in ("S", "W"):
            value = -value
        return value if math.isfinite(value) and abs(value) <= limit else None
    except (KeyError, TypeError, ValueError, ZeroDivisionError, IndexError):
        return None


def metadata(path, sources):
    with _open(path) as image:
        exif = image.getexif()
        try:
            details = exif.get_ifd(34665)
        except (KeyError, TypeError, ValueError):
            details = {}
        try:
            gps = exif.get_ifd(34853)
        except (KeyError, TypeError, ValueError):
            gps = {}
        orientation = int(exif.get(274, 1))
        width, height = image.size
        if orientation in (5, 6, 7, 8):
            width, height = height, width
        date = parse_date(details.get(36867) or exif.get(36867))
        offset = details.get(36881) or exif.get(36881)
        if date and offset and date.tzinfo is None:
            date = parse_date(date.isoformat() + str(offset).strip()) or date
        source = "exif" if date else None
        for row in sources:
            if date:
                break
            date = parse_date(row["remote_taken_at"])
            if date:
                source = "onedrive"
        for row in sources:
            if date:
                break
            date = filename_date(row["name"])
            if date:
                source = "filename"
        lat, lon = _coordinate(gps, 2, 1, 90), _coordinate(gps, 4, 3, 180)
        if lat is None or lon is None:
            lat = lon = None
        return dict(width=width, height=height, orientation=orientation,
                    taken_at_local=date.replace(tzinfo=None).isoformat(timespec="seconds") if date else None,
                    taken_at_utc=date.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
                    if date and date.tzinfo else None,
                    taken_at_source=source, lat=lat, lon=lon,
                    camera_make=str(exif.get(271, "")).strip("\x00 ") or None,
                    camera_model=str(exif.get(272, "")).strip("\x00 ") or None)


def thumbnails(path, photo, root):
    try:
        import pyvips
    except (ImportError, OSError) as exc:
        raise RuntimeError("Thumbnail stage requires libvips with WebP support") from exc
    # Defense in depth: never let libvips fall back to ImageMagick, PDF, or other untrusted loaders.
    if hasattr(pyvips, "block_untrusted_set"):
        pyvips.block_untrusted_set(True)
    decoded = None
    if image_kind(path) == "heic":
        # Portable libvips builds omit the GPL HEVC decoder; pillow-heif supplies it.
        image = open_image(path)
        decoded = pyvips.Image.new_from_memory(image.tobytes(), image.width, image.height, 3, "uchar")
    for size in (256, 1600):
        target = thumbnail_path(photo["sha256"], size, root)
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".partial")
        try:
            thumbnail = (decoded.thumbnail_image(size, height=size, size="down") if decoded is not None
                         else pyvips.Image.thumbnail(str(path), size, height=size, size="down"))
            thumbnail.webpsave(str(partial), Q=82, strip=True)
            os.replace(partial, target)
        finally:
            partial.unlink(missing_ok=True)


def phash(path):
    image = open_image(path).convert("L")
    pixels = np.asarray(image.resize((32, 32), Image.Resampling.LANCZOS), dtype=np.float64)
    n = np.arange(32)
    basis = np.cos((2 * n[None, :] + 1) * n[:, None] * np.pi / 64)
    basis[0] /= np.sqrt(2)
    low = (basis @ pixels @ basis.T)[:8, :8].ravel()
    bits = low > np.median(low[1:])
    value = sum(int(bit) << i for i, bit in enumerate(bits))
    if value >= 1 << 63:
        value -= 1 << 64
    image.thumbnail((1024, 1024))
    pixels = np.asarray(image, dtype=np.float64)
    if min(pixels.shape) < 3:
        sharpness = 0.0
    else:
        laplace = (-4 * pixels[1:-1, 1:-1] + pixels[:-2, 1:-1] + pixels[2:, 1:-1]
                   + pixels[1:-1, :-2] + pixels[1:-1, 2:])
        sharpness = float(laplace.var())
    return {"phash": value, "sharpness": sharpness}
