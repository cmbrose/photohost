"""Experimental same-capture evidence. Never writes photo decisions or tiers."""

import json

import numpy as np
from PIL import Image

from contracts import original_path, transaction
from contracts.constants import DUPLICATE_SHADOW_VERSION as VERSION, FACE_VERSION
from .images import _open, open_image

MAX_PIXELS = 24_000_000
BATCH = 4


def compare_images(a, b, faces_a, faces_b, faces_ready):
    evidence = {"reason": "", "match_class": "uncertain", "checks": {}, "limits": {
        "mean_error": 1.5, "worst_tile_error": 3.0, "max_error": 12.0,
        "face_mean_error": 1.0, "face_max_error": 6.0,
        "max_gradient_error": 10.0, "face_max_gradient_error": 4.0}}

    def result(outcome, reason):
        evidence["reason"] = reason
        return outcome, evidence

    limits = evidence["limits"]

    if a.size != b.size:
        return result("abstain", "Different oriented dimensions; no resizing or alignment assumed.")
    if a.width * a.height > MAX_PIXELS:
        return result("abstain", "Image size outside the full-detail evaluation budget.")
    identical = True
    for y in range(0, a.height, 256):
        box = (0, y, a.width, min(y + 256, a.height))
        if not np.array_equal(np.asarray(a.crop(box)), np.asarray(b.crop(box))):
            identical = False
            break
    if identical:
        evidence["checks"]["decoded_pixels_equal"] = True
        evidence["match_class"] = "identical_pixels"
        return result("propose", "Identical oriented decoded RGB pixels.")
    if min(a.size) < 64:
        return result("abstain", "Nonidentical image too small for full-detail checks.")
    if not faces_ready:
        return result("abstain", "Face detection incomplete or outdated; only identical pixels can pass.")
    if len(faces_a) != len(faces_b):
        return result("abstain", "Face counts differ.")
    paired = zip(sorted(faces_a), sorted(faces_b))
    for first, second in paired:
        if (max(abs(x - y) for x, y in zip(first, second)) > .005
                or min(first[2] * a.width, first[3] * a.height,
                       second[2] * a.width, second[3] * a.height) < 32):
            return result("abstain", "Face location changed or face too small for expression checks.")
    # Fit only a bounded global per-channel gain/offset. No local warps or smoothing:
    # those could explain away a changed expression.
    step = max(1, int(np.ceil(max(a.size) / 512)))
    x = np.asarray(a)[::step, ::step].reshape(-1, 3).astype(np.float32)
    y = np.asarray(b)[::step, ::step].reshape(-1, 3).astype(np.float32)
    variance = x.var(axis=0)
    if float(variance.min()) < 25:
        return result("abstain", "Insufficient texture to establish a tone-only edit.")
    gain = ((x - x.mean(0)) * (y - y.mean(0))).mean(0) / variance
    offset = y.mean(0) - gain * x.mean(0)
    if np.any(gain < .8) or np.any(gain > 1.2) or np.any(abs(offset) > 24):
        return result("abstain", "Tone change exceeds the conservative global adjustment range.")
    total, count, peak, tile, gradient = 0.0, 0, 0.0, 0.0, 0.0
    previous_row = None
    for top in range(0, a.height, 16):
        box = (0, top, a.width, min(top + 16, a.height))
        before = np.asarray(a.crop(box)).astype(np.float32)
        after = np.asarray(b.crop(box)).astype(np.float32)
        adjusted = before * gain + offset
        if np.any(adjusted < 0) or np.any(adjusted > 255):
            return result("abstain", "Global adjustment clips pixels; detail equivalence is uncertain.")
        residual = adjusted - after
        error = abs(residual)
        gradient = max(gradient, float(abs(np.diff(residual, axis=1)).max()),
                       float(abs(np.diff(residual, axis=0)).max()) if residual.shape[0] > 1 else 0)
        if previous_row is not None:
            gradient = max(gradient, float(abs(residual[0] - previous_row).max()))
        previous_row = residual[-1]
        total += float(error.sum())
        count += error.size
        peak = max(peak, float(error.max()))
        tile = max(tile, max(float(error[:, left:left + 16].mean()) for left in range(0, a.width, 16)))
    checks = evidence["checks"]
    checks.update(mean_error=total / count, worst_tile_error=tile, max_error=peak,
                  max_gradient_error=gradient, gain=gain.tolist(), offset=offset.tolist(), face_count=len(faces_a))
    if (total / count > limits["mean_error"] or tile > limits["worst_tile_error"]
            or peak > limits["max_error"] or gradient > limits["max_gradient_error"]):
        return result("abstain", "Local scene/detail differences exceed strict residual limits.")
    face_mean, face_peak, face_gradient = 0.0, 0.0, 0.0
    for face in [*faces_a, *faces_b]:
        fx, fy, fw, fh = face
        if not (0 <= fx < fx + fw <= 1 and 0 <= fy < fy + fh <= 1):
            return result("abstain", "Invalid face bounds.")
        box = (int(fx * a.width), int(fy * a.height),
               int((fx + fw) * a.width), int((fy + fh) * a.height))
        residual = (np.asarray(a.crop(box)).astype(np.float32) * gain + offset
                    - np.asarray(b.crop(box)).astype(np.float32))
        error = abs(residual)
        face_gradient = max(face_gradient, float(abs(np.diff(residual, axis=0)).max()),
                            float(abs(np.diff(residual, axis=1)).max()))
        face_mean, face_peak = max(face_mean, float(error.mean())), max(face_peak, float(error.max()))
    checks.update(face_mean_error=face_mean, face_max_error=face_peak, face_max_gradient_error=face_gradient)
    if (face_mean > limits["face_mean_error"] or face_peak > limits["face_max_error"]
            or face_gradient > limits["face_max_gradient_error"]):
        return result("abstain", "Face detail changed; expression equivalence is uncertain.")
    evidence["match_class"] = "tone_recompression"
    return result("propose", "Strict full-resolution global tone/recompression residual and face checks passed.")


def evaluate_pair(db, root, pair):
    photos = [db.execute("SELECT * FROM photos WHERE id=?", (pair[key],)).fetchone()
              for key in ("photo_id", "keeper_id")]
    paths = [original_path(p["sha256"], p["ext"], root) for p in photos]
    profiles = []
    for path in paths:
        with _open(path) as image:
            if image.width * image.height > MAX_PIXELS:
                return "abstain", {"reason": "Original exceeds the 24-megapixel decode budget.", "checks": {}}
            if "A" in image.getbands() or "transparency" in image.info or getattr(image, "n_frames", 1) != 1:
                return "abstain", {"reason": "Transparency or multiple frames require manual review.", "checks": {}}
            profiles.append(image.info.get("icc_profile"))
    if profiles[0] != profiles[1]:
        return "abstain", {"reason": "Different color profiles require manual review.", "checks": {}}
    faces, ready = [], True
    for photo in photos:
        run = db.execute("SELECT * FROM stage_runs WHERE photo_id=? AND stage='faces'", (photo["id"],)).fetchone()
        ready = ready and bool(run and run["status"] == "done" and run["version"].startswith(FACE_VERSION))
        detected = list(db.execute("SELECT * FROM faces WHERE photo_id=?", (photo["id"],)))
        ready = ready and all(f["model_version"] == FACE_VERSION and f["det_score"] >= .9 for f in detected)
        faces.append([tuple(f[k] for k in ("x", "y", "w", "h")) for f in detected])
    with open_image(paths[0]) as a, open_image(paths[1]) as b:
        return compare_images(a, b, *faces, ready)


def shadow_batch(db, root, now, allowed=lambda: True, rest=lambda elapsed: None):
    import time

    pending = list(db.execute(
        """SELECT pair.* FROM v_duplicate_pairs pair
           WHERE NOT EXISTS (SELECT 1 FROM duplicate_evaluations e
             WHERE e.photo_id=pair.photo_id AND e.keeper_id=pair.keeper_id
             AND e.version=? AND e.inputs=pair.inputs)
           ORDER BY pair.photo_id LIMIT ?""", (VERSION, BATCH)))
    errors = []
    for pair in pending:
        if not allowed():
            break
        started = time.monotonic()
        try:
            outcome, evidence = evaluate_pair(db, root, pair)
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            outcome, evidence = "error", {"reason": f"{type(exc).__name__}: {exc}"[:1000], "checks": {}}
            errors.append({"photo_id": pair["photo_id"], **evidence})
        with transaction(db):
            db.execute(
                """INSERT OR IGNORE INTO duplicate_evaluations
                   (photo_id,keeper_id,version,inputs,outcome,evidence,evaluated_at) VALUES (?,?,?,?,?,?,?)""",
                (pair["photo_id"], pair["keeper_id"], VERSION, pair["inputs"], outcome, json.dumps(evidence), now))
        rest(time.monotonic() - started)
    return errors
