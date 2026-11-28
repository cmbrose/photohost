import io
import json

import numpy as np
import pytest
from PIL import Image, ImageFilter

from contracts.constants import FACE_VERSION
from worker.duplicates import BATCH, VERSION, compare_images, shadow_batch


def textured():
    rng = np.random.default_rng(42)
    image = Image.fromarray(rng.integers(30, 210, (256, 320, 3), dtype=np.uint8))
    return image.filter(ImageFilter.GaussianBlur(2))


def test_identical_pixels_and_conservative_edits():
    image = textured()
    result, evidence = compare_images(image, image.copy(), [], [], False)
    assert result == "propose" and evidence["match_class"] == "identical_pixels"
    bright = Image.fromarray((np.asarray(image).astype(np.float32) * 1.08 + 4).astype(np.uint8))
    result, evidence = compare_images(image, bright, [], [], True)
    assert result == "propose" and evidence["match_class"] == "tone_recompression"
    color = Image.fromarray((np.asarray(image) * np.array([.92, 1.03, 1.1]) + [3, -2, 1]).astype(np.uint8))
    assert compare_images(image, color, [], [], True)[0] == "propose"
    output = io.BytesIO()
    image.save(output, "JPEG", quality=95, subsampling=0)
    with Image.open(io.BytesIO(output.getvalue())) as jpeg:
        assert compare_images(image, jpeg, [], [], True)[0] == "propose"
    face = [(.2, .2, .4, .4)]
    assert compare_images(image, bright, face, face, True)[0] == "propose"


@pytest.mark.parametrize("location", [(80, 80), (240, 180)])
def test_changed_local_face_or_scene_detail_abstains(location):
    image = textured()
    edited = image.copy()
    # A small mouth/eye or scene patch must not be hidden by high global similarity.
    x, y = location
    edited.paste((50, 50, 50), (x, y, x + 5, y + 3))
    face = [(.2, .2, .4, .4)]
    assert compare_images(image, edited, face, face, True)[0] == "abstain"
    assert compare_images(image, edited, [], [], True)[0] == "abstain"


def test_uncertain_faces_dimensions_and_flat_images_abstain():
    image = textured()
    changed = Image.fromarray((np.asarray(image).astype(np.float32) + 2).astype(np.uint8))
    assert compare_images(image, changed, [], [], False)[0] == "abstain"
    assert compare_images(image, changed, [(.2, .2, .4, .4)], [], True)[0] == "abstain"
    assert compare_images(image, changed, [(.2, .2, .4, .4)], [(.21, .2, .4, .4)], True)[0] == "abstain"
    assert compare_images(image, changed, [(.2, .2, .05, .05)], [(.2, .2, .05, .05)], True)[0] == "abstain"
    assert compare_images(image, image.resize((160, 128)), [], [], True)[0] == "abstain"
    assert compare_images(Image.new("RGB", (100, 100), "red"),
                          Image.new("RGB", (100, 100), "blue"), [], [], True)[0] == "abstain"


def test_face_checks_reject_small_subtle_expression_detail():
    image = textured()
    pixels = np.asarray(image).copy()
    # A subtle local edit can pass the global limits, but not face-detail limits.
    pixels[90:93, 90:95] += 5
    face = [(.2, .2, .4, .4)]
    outcome, evidence = compare_images(image, Image.fromarray(pixels), face, face, True)
    assert outcome == "abstain" and "Face detail changed" in evidence["reason"]


def test_metadata_only_copy_can_pass_without_faces(store):
    root, seed, db, worker, add, clock = store
    keeper, _ = add(size=(128, 128))
    exif = Image.Exif()
    exif[270] = "metadata-only edit"
    candidate, _ = add(size=(128, 128), exif=exif)
    seed.executemany("INSERT INTO dup_group_members VALUES (?,1,?)", [(keeper, 1), (candidate, 0)])
    shadow_batch(db, root, clock())
    row = db.execute("SELECT * FROM duplicate_evaluations").fetchone()
    assert row["outcome"] == "propose"
    assert json.loads(row["evidence"])["match_class"] == "identical_pixels"


@pytest.mark.parametrize("kind", ["profile", "alpha"])
def test_color_profile_and_transparency_uncertainty_abstains(store, kind):
    root, seed, db, worker, add, clock = store
    keeper, _ = add(size=(128, 128))
    candidate, path = add(size=(128, 128), color="green")
    image = textured()
    if kind == "profile":
        image.save(path, "JPEG", icc_profile=b"different-profile")
    else:
        image.convert("RGBA").save(path, "PNG")
    seed.executemany("INSERT INTO dup_group_members VALUES (?,1,?)", [(keeper, 1), (candidate, 0)])
    shadow_batch(db, root, clock())
    row = db.execute("SELECT * FROM duplicate_evaluations").fetchone()
    assert row["outcome"] == "abstain"
    assert ("profiles" if kind == "profile" else "Transparency") in json.loads(row["evidence"])["reason"]


def test_batch_is_bounded_resumable_direct_and_never_changes_junk(store, monkeypatch):
    root, seed, db, worker, add, clock = store
    keeper, _ = add(size=(128, 128), color="green")
    candidates = [add(size=(128, 128), color=(i * 15, 50, 80))[0] for i in range(BATCH + 2)]
    seed.execute("INSERT INTO dup_group_members VALUES (?,100,1)", (keeper,))
    seed.executemany("INSERT INTO dup_group_members VALUES (?,100,0)", [(p,) for p in candidates])
    seed.execute("UPDATE photos SET decision='keep',junk_tier='triage' WHERE id=?", (candidates[0],))
    before = [tuple(r) for r in seed.execute("SELECT id,decision,junk_tier,visibility FROM photos")]
    calls = []

    def evaluate(connection, directory, pair):
        calls.append((pair["photo_id"], pair["keeper_id"]))
        return "propose", {"reason": "test", "match_class": "identical_pixels", "checks": {}}

    monkeypatch.setattr("worker.duplicates.evaluate_pair", evaluate)
    shadow_batch(db, root, clock())
    assert len(calls) == BATCH
    shadow_batch(db, root, clock())
    assert len(calls) == BATCH + 2
    shadow_batch(db, root, clock())
    assert len(calls) == BATCH + 2
    assert all(k == keeper for _, k in calls)
    assert [tuple(r) for r in seed.execute("SELECT id,decision,junk_tier,visibility FROM photos")] == before
    # A keeper change compares directly to the new keeper, never via group transitivity.
    seed.execute("UPDATE dup_group_members SET suggested_keeper=(photo_id=?)", (candidates[0],))
    shadow_batch(db, root, clock())
    assert calls[-1][1] == candidates[0]
    assert db.execute("SELECT count(*) FROM duplicate_evaluations WHERE version=?", (VERSION,)).fetchone()[0] > BATCH + 2


def test_real_batch_missing_face_readiness_refresh_and_error(store):
    root, seed, db, worker, add, clock = store
    keeper, _ = add(size=(128, 128))
    candidate, path = add(size=(128, 128), color="green")
    seed.executemany("INSERT INTO dup_group_members VALUES (?,1,?)", [(keeper, 1), (candidate, 0)])
    shadow_batch(db, root, clock())
    result = db.execute("SELECT * FROM duplicate_evaluations").fetchone()
    assert result["outcome"] == "abstain"
    assert "incomplete" in json.loads(result["evidence"])["reason"]
    seed.executemany(
        "INSERT INTO stage_runs(photo_id,stage,version,status,updated_at) VALUES (?,'faces',?,'done',?)",
        [(p, FACE_VERSION, clock()) for p in (keeper, candidate)])
    path.unlink()
    assert shadow_batch(db, root, clock())[0]["photo_id"] == candidate
    assert db.execute("SELECT outcome FROM duplicate_evaluations ORDER BY id DESC").fetchone()[0] == "error"
