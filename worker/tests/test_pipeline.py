import hashlib
import json
import sqlite3

import numpy as np
import pytest
from PIL import Image

from contracts import StorageUnavailable, transaction
from contracts.constants import FACE_VERSION
from worker.images import filename_date, metadata, open_image, phash
from worker.models import Models, vector


def row(db, table, photo):
    return db.execute(f"SELECT * FROM {table} WHERE " + ("id=?" if table == "photos" else "photo_id=?"), (photo,)).fetchone()


def test_face_version_preserves_existing_transitive_format(store):
    _, _, _, worker, _, _ = store

    def previous_digest(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]

    thumbs = "vips:256:1600:1:" + previous_digest(["metadata:1"])
    assert worker.versions["faces"] == FACE_VERSION + ":" + previous_digest([thumbs])


def test_metadata_orientation_exif_and_fallbacks(store):
    _, seed, db, worker, add, _ = store
    exif = Image.Exif()
    exif[274] = 6
    exif[271] = "Example"
    exif[34665] = {36867: "2025:12:31 22:12:10", 36881: "-06:00"}
    photo, path = add(exif=exif)
    assert worker.run_stage(photo, "metadata") == "done"
    result = row(db, "photos", photo)
    assert (result["width"], result["height"]) == (64, 96)
    assert result["taken_at_local"] == "2025-12-31T22:12:10"
    assert result["taken_at_utc"] == "2026-01-01T04:12:10Z"
    assert result["taken_at_source"] == "exif"
    assert result["camera_make"] == "Example"
    assert open_image(path).size == (64, 96)
    second, second_path = add(color="green", name="IMG_20251105_132211.jpg")
    assert metadata(second_path, list(db.execute("SELECT * FROM source_items WHERE photo_id=?", (second,))))["taken_at_source"] == "filename"
    with transaction(seed):
        seed.execute("UPDATE source_items SET remote_taken_at='2024-06-02T12:00:00Z' WHERE photo_id=?", (second,))
    assert worker.run_stage(second, "metadata") == "done"
    assert row(db, "photos", second)["taken_at_source"] == "onedrive"
    assert row(db, "photos", second)["taken_at_utc"] == "2024-06-02T12:00:00Z"
    assert filename_date("IMG_20261399.jpg") is None


def test_decoders_are_chosen_by_content_and_limited_to_photo_formats(tmp_path):
    renamed_png = tmp_path / "actually-png.jpg"
    Image.new("RGB", (8, 4)).save(renamed_png, "PNG")
    assert open_image(renamed_png).size == (8, 4)
    for name, fmt in (("tiff.jpg", "TIFF"), ("bmp.png", "BMP"), ("gif.webp", "GIF")):
        path = tmp_path / name
        Image.new("RGB", (8, 4)).save(path, fmt)
        with pytest.raises(ValueError, match="Unsupported"):
            open_image(path)
        with pytest.raises(ValueError, match="Unsupported"):
            metadata(path, [])


def test_gps_is_only_from_exif(store):
    _, _, db, worker, add, _ = store
    exif = Image.Exif()
    exif[34853] = {1: "N", 2: (41.0, 30.0, 0.0), 3: "W", 4: (87.0, 15.0, 0.0)}
    photo, _ = add(exif=exif)
    assert worker.run_stage(photo, "metadata") == "done"
    result = row(db, "photos", photo)
    assert result["lat"] == 41.5
    assert result["lon"] == -87.25
    # GPS photos cannot silently claim geocoding succeeded without the dataset.
    assert worker.run_stage(photo, "geocode") == "failed"
    assert "GeoNames missing" in db.execute("SELECT error FROM stage_runs WHERE stage='geocode'").fetchone()[0]


def test_offline_geonames_fixture(store):
    root, _, db, worker, add, _ = store
    directory = root / "models" / "geonames"
    directory.mkdir(parents=True)
    fields = ["1", "Testville", "Testville", "", "41.5", "-87.25", "P", "PPL", "US", "", "IL", "", "", "", "1000"]
    (directory / "cities500.txt").write_text("\t".join(fields), encoding="utf-8")
    (directory / "admin1CodesASCII.txt").write_text("US.IL\tIllinois\n", encoding="utf-8")
    (directory / "countryInfo.txt").write_text("US\tUSA\t840\tUS\tUnited States\n", encoding="utf-8")
    assert worker.geodata.lookup(41.5001, -87.25) == {"country": "United States", "region": "Illinois", "city": "Testville"}
    assert worker.geodata.lookup(None, None) == {"country": None, "region": None, "city": None}


def test_geonames_uses_city_instead_of_neighborhood(store):
    root, seed, db, worker, add, clock = store
    directory = root / "models" / "geonames"
    directory.mkdir(parents=True)
    places = [
        ("Chicago", 41.85, -87.65, "PPLA2", "IL", "031"),
        ("Lincoln Park", 41.9217, -87.64783, "PPLX", "IL", "031"),
        ("Near North Side", 41.90003, -87.6345, "PPLX", "IL", "031"),
        ("Oak Park", 41.885, -87.784, "PPL", "IL", "031"),
        ("Washington", 38.89511, -77.03637, "PPLC", "DC", "001"),
        ("Capitol Hill", 38.889, -77.00025, "PPLX", "DC", "001"),
        ("Downtown DC", 38.90, -77.03, "PPL", "DC", ""),
    ]
    lines = ["\t".join([str(i), name, name, "", str(lat), str(lon), "P", feature, "US", "", region, county, "", "", "1000"])
             for i, (name, lat, lon, feature, region, county) in enumerate(places, 1)]
    (directory / "cities500.txt").write_text("\n".join(lines), encoding="utf-8")
    (directory / "admin1CodesASCII.txt").write_text("US.IL\tIllinois\nUS.DC\tDistrict of Columbia\n", encoding="utf-8")
    (directory / "countryInfo.txt").write_text("US\tUSA\t840\tUS\tUnited States\n", encoding="utf-8")
    for lat, lon in [(41.9217, -87.64783), (41.90003, -87.6345)]:
        assert worker.geodata.lookup(lat, lon) == {"country": "United States", "region": "Illinois", "city": "Chicago"}
    for lat, lon in [(38.889, -77.00025), (38.90, -77.03)]:
        assert worker.geodata.lookup(lat, lon) == {"country": "United States", "region": "District of Columbia", "city": "Washington"}
    assert worker.geodata.lookup(41.885, -87.784)["city"] == "Oak Park"

    photo, path = add()
    assert worker.run_stage(photo, "metadata") == "done"
    seed.execute("UPDATE photos SET lat=41.9217,lon=-87.64783,city='Lincoln Park',original_state='purged' WHERE id=?", (photo,))
    seed.execute("INSERT INTO stage_runs(photo_id,stage,version,status,attempts,updated_at) VALUES (?,'geocode','old','done',1,?)",
                 (photo, clock()))
    path.unlink()
    worker.cycle()
    assert row(db, "photos", photo)["city"] == "Chicago"
    assert db.execute("SELECT version FROM stage_runs WHERE photo_id=? AND stage='geocode'", (photo,)).fetchone()[0] == worker.versions["geocode"]


def test_geocoding_prioritizes_existing_coordinates(store, monkeypatch):
    root, seed, db, worker, add, _ = store
    directory = root / "models" / "geonames"
    directory.mkdir(parents=True)
    fields = ["1", "Chicago", "Chicago", "", "41.85", "-87.65", "P", "PPLA2", "US", "", "IL", "031", "", "", "1000"]
    (directory / "cities500.txt").write_text("\t".join(fields), encoding="utf-8")
    older, _ = add(name="IMG_20200101_120000.jpg")
    newer, _ = add(name="IMG_20260101_120000.jpg", color="green")
    worker.refresh()
    for photo in (older, newer):
        assert worker.run_stage(photo, "metadata") == "done"
        assert worker.run_stage(photo, "thumbs") == "done"
    seed.execute("UPDATE photos SET lat=41.85,lon=-87.65 WHERE id=?", (older,))
    worker.batch_size = 1
    stages = []
    run_stage = worker.run_stage
    def record_stage(photo, stage):
        stages.append(stage)
        return run_stage(photo, stage)
    monkeypatch.setattr(worker, "run_stage", record_stage)
    worker.cycle()
    assert row(db, "photos", older)["city"] == "Chicago"
    assert db.execute("SELECT 1 FROM stage_runs WHERE photo_id=? AND stage='geocode'", (newer,)).fetchone() is None
    assert stages.index("geocode") < stages.index("faces")


def test_phash_is_signed_sqlite_safe_and_deterministic(store):
    _, _, db, worker, add, _ = store
    photo, path = add()
    first = phash(path)
    assert first == phash(path)
    assert -(1 << 63) <= first["phash"] < 1 << 63
    assert first["sharpness"] > 0
    assert worker.run_stage(photo, "phash") == "done"
    assert row(db, "photos", photo)["phash"] == first["phash"]


def test_atomic_rollback_retry_backoff_and_crash_recovery(store, monkeypatch):
    _, _, db, worker, add, clock = store
    photo, _ = add()
    def compute(stage, photo, path):
        assert not db.in_transaction
        def commit(connection):
            connection.execute("UPDATE photos SET width=123 WHERE id=?", (photo["id"],))
            raise RuntimeError("deliberate commit failure")
        return commit
    monkeypatch.setattr(worker, "compute", compute)
    assert worker.run_stage(photo, "metadata") == "failed"
    assert row(db, "photos", photo)["width"] is None
    failure = row(db, "stage_runs", photo)
    assert failure["attempts"] == 1
    assert failure["run_after"] == "2026-01-02T03:05:05Z"
    assert not worker.eligible(photo, "metadata")
    clock.value = failure["run_after"]
    assert worker.eligible(photo, "metadata")
    assert worker.run_stage(photo, "metadata") == "failed"
    assert row(db, "stage_runs", photo)["run_after"] == "2026-01-02T03:15:05Z"
    clock.value = "2026-01-02T03:15:05Z"
    worker.run_stage(photo, "metadata")
    assert not worker.eligible(photo, "metadata")
    worker.retry_failed()
    assert worker.eligible(photo, "metadata")
    with transaction(db):
        db.execute("UPDATE stage_runs SET status='running',attempts=1 WHERE photo_id=?", (photo,))
    worker.recover()
    assert worker.eligible(photo, "metadata")
    assert row(db, "stage_runs", photo)["attempts"] == 0


def test_group_fk_counts_reconcile_by_family_and_survive_exact_version_successes(store, monkeypatch):
    _, seed, db, worker, add, clock = store
    photos = [add(color=color)[0] for color in ("red", "green", "blue")]
    for photo in photos:
        for stage in ("metadata", "phash", "embed"):
            assert worker.run_stage(photo, stage) == "done"
    first_version = worker.versions["group"]
    seed.execute("INSERT INTO settings VALUES ('group.phash_distance','7',?)", (clock(),))
    worker.refresh()
    second_version = worker.versions["group"]
    assert first_version != second_version
    versions = [first_version, second_version, second_version.replace("group:4:", "group:5:", 1)]
    cluster = seed.execute("INSERT INTO face_clusters(model_version,created_at) VALUES (?,?)",
                           (FACE_VERSION, clock())).lastrowid
    person = seed.execute("INSERT INTO people(owner_id,name,created_at) VALUES (1,'Test',?)",
                          (clock(),)).lastrowid
    seed.execute("INSERT INTO face_suggestion_reviews VALUES (?,?,'no',?)", (cluster, person, clock()))
    original_compute = worker.compute

    def compute(stage, photo, path):
        assert stage == "group"
        group_commit = original_compute(stage, photo, path)
        def commit(connection):
            group_commit(connection)
            # Reproduce the reviewed-cluster deletion that caused the grouping incident.
            connection.execute("DELETE FROM face_clusters WHERE id=?", (cluster,))
        return commit

    monkeypatch.setattr(worker, "compute", compute)
    for photo, version in zip(photos, versions):
        worker.versions["group"] = version
        assert worker.eligible(photo, "group")
        assert worker.run_stage(photo, "group") == "failed"
    assert db.execute("SELECT count(*) FROM dup_group_members").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM face_clusters WHERE id=?", (cluster,)).fetchone()[0] == 1
    grouped_failures = [tuple(r) for r in db.execute(
        "SELECT version,count(*) FROM stage_runs WHERE stage='group' AND status='failed' "
        "AND error='IntegrityError: FOREIGN KEY constraint failed' GROUP BY version ORDER BY version")]
    assert grouped_failures == sorted((version, 1) for version in versions)
    failures = lambda: [tuple(r) for r in db.execute(
        "SELECT hour,version,category,count FROM stage_outcome_counts "
        "WHERE stage='group' AND outcome='failed' ORDER BY hour,version")]
    initial = [
        ("2026-01-02T03:00:00Z", "group:4", "IntegrityError:foreign_key", 2),
        ("2026-01-02T03:00:00Z", "group:5", "IntegrityError:foreign_key", 1)]
    assert failures() == initial
    assert sum(r[3] for r in failures()) == sum(count for _, count in grouped_failures)
    assert db.execute("SELECT count(*) FROM stage_outcome_counts WHERE stage='group' AND outcome='done'").fetchone()[0] == 0

    clock.value = "2026-01-02T04:30:00Z"
    worker.versions["group"] = versions[0]
    assert worker.run_stage(photos[0], "group") == "failed"
    expected = initial + [("2026-01-02T04:00:00Z", "group:4", "IntegrityError:foreign_key", 1)]
    assert failures() == expected
    assert db.execute("SELECT count(*) FROM stage_runs WHERE stage='group' AND status='failed'").fetchone()[0] == 3
    monkeypatch.setattr(worker, "compute", original_compute)
    for photo, version in zip(photos, versions):
        worker.versions["group"] = version
        assert worker.run_stage(photo, "group") == "done"
    assert failures() == expected
    assert [tuple(r) for r in db.execute(
        "SELECT photo_id,version,status FROM stage_runs WHERE stage='group' ORDER BY photo_id")
    ] == [(photo, version, "done") for photo, version in zip(photos, versions)]
    assert [tuple(r) for r in db.execute(
        "SELECT version,outcome,category,count FROM stage_outcome_counts WHERE stage='group' AND outcome='done' ORDER BY version")
    ] == sorted((version, "done", "", 1) for version in versions)


def test_recovery_counts_original_group_families_once_and_prunes_old_hours(store):
    _, _, db, worker, add, clock = store
    photos = [add(color=color)[0] for color in ("red", "green")]
    versions = [worker.versions["group"], worker.versions["group"] + ":continuation"]
    clock.value = "2026-01-02T03:59:59Z"
    with transaction(db):
        db.executemany(
            "INSERT INTO stage_runs(photo_id,stage,version,status,attempts,updated_at) "
            "VALUES (?,'group',?,'running',1,?)",
            [(photo, version, clock()) for photo, version in zip(photos, versions)])
    worker.versions["group"] = versions[0].replace("group:4:", "group:5:", 1)
    worker.recover()
    worker.recover()
    counts = lambda: [tuple(r) for r in db.execute(
        "SELECT hour,stage,version,outcome,category,count FROM stage_outcome_counts ORDER BY hour")]
    assert counts() == [("2026-01-02T03:00:00Z", "group", "group:4", "failed", "Interrupted", 2)]
    assert [tuple(r) for r in db.execute(
        "SELECT version,status,attempts FROM stage_runs ORDER BY photo_id")
    ] == [(version, "failed", 0) for version in versions]
    clock.value = "2026-01-02T04:00:00Z"
    with transaction(db):
        db.execute("UPDATE stage_runs SET status='running',attempts=1 WHERE photo_id=?", (photos[0],))
    worker.recover()
    clock.value = "2026-04-02T04:30:00Z"
    worker.prune_outcome_counts()
    assert counts() == [("2026-01-02T04:00:00Z", "group", "group:4", "failed", "Interrupted", 1)]


def test_versions_dependencies_and_missing_original(store):
    _, _, db, worker, add, _ = store
    photo, path = add()
    assert not worker.eligible(photo, "thumbs")
    worker.run_stage(photo, "metadata")
    assert worker.eligible(photo, "thumbs")
    assert not worker.eligible(photo, "faces")
    db.execute("INSERT INTO stage_runs(photo_id,stage,version,status,attempts,updated_at) VALUES (?,?,?,?,?,?)",
               (photo, "thumbs", worker.versions["thumbs"], "done", 1, "2026-01-01T00:00:00Z"))
    assert worker.eligible(photo, "faces")
    assert not worker.eligible(photo, "metadata")
    worker.versions["metadata"] = "metadata:future"
    assert worker.eligible(photo, "metadata")
    assert not worker.eligible(photo, "thumbs")
    path.unlink()
    assert worker.run_stage(photo, "metadata") == "skipped"
    assert not worker.eligible(photo, "metadata")


def test_a_detached_originals_store_does_not_turn_pending_stages_into_skips(store, monkeypatch):
    _, _, db, worker, add, _ = store
    photo, path = add()
    monkeypatch.setenv("PHOTOHOST_REQUIRE_ORIGINALS_MARKER", "1")
    marker = worker.root / "originals" / ".photohost-originals"
    path.rename(path.with_name("moved"))
    with pytest.raises(StorageUnavailable):
        worker.run_stage(photo, "metadata")
    # The stage is left running for recover() to reopen; nothing was recorded as skipped or failed.
    assert row(db, "stage_runs", photo)["status"] == "running"
    assert db.execute("SELECT count(*) FROM stage_outcome_counts").fetchone()[0] == 0
    # With the store marked, a genuinely deleted original is still skipped as before.
    marker.write_text("{}")
    assert worker.run_stage(photo, "metadata") == "skipped"


def test_new_category_rescores_existing_photos_without_overwriting_reviews(store, monkeypatch):
    _, seed, db, worker, add, clock = store
    photos = [add(color=color)[0] for color in ("red", "green")]
    for photo in photos:
        for stage in ("metadata", "embed", "classify"):
            assert worker.run_stage(photo, stage) == "done"
    version = worker.versions["classify"]
    label = seed.execute("INSERT INTO labels(name,prompts) VALUES ('snow','[\"a photo of snow\"]')").lastrowid
    seed.execute(
        "INSERT INTO photo_label_reviews"
        "(photo_id,label_id,owner_id,decision,reviewed_at,label_name,prompts) "
        "VALUES (?, ?,1,'removed',?,'snow','[\"a photo of snow\"]')", (photos[0], label, clock()))
    worker.refresh()
    assert worker.versions["classify"] != version
    monkeypatch.setattr(worker.models, "classify", lambda embedding, labels: {item["id"]: .8 for item in labels})
    seed.execute("UPDATE photos SET original_state='purged' WHERE id=?", (photos[0],))
    # Cached embeddings must also propagate categories to photos without originals.
    for photo in photos:
        assert worker.eligible(photo, "classify")
    assert worker.cycle()["failed"] == 0
    assert [r[0] for r in db.execute(
        "SELECT included FROM v_photo_labels WHERE label_id=? ORDER BY photo_id", (label,))] == [0, 1]
    prediction = db.execute("SELECT * FROM photo_label_predictions WHERE photo_id=? AND label_id=?",
                            (photos[0], label)).fetchone()
    assert prediction["score"] == .8 and prediction["model_version"] == worker.versions["classify"]
    assert prediction["prompts"] == '["a photo of snow"]'
    assert db.execute("SELECT count(*) FROM photo_label_reviews").fetchone()[0] == 1
    with pytest.raises(sqlite3.DatabaseError):
        db.execute("DELETE FROM photo_label_reviews")


def test_classification_conservative_auto_and_user_decisions(store):
    _, seed, db, worker, add, clock = store
    photo, _ = add(size=(1080, 1920))
    for stage in ("metadata", "phash", "embed", "classify"):
        assert worker.run_stage(photo, stage) == "done"
    initial = row(db, "photos", photo)
    assert initial["junk_tier"] == "auto"
    with transaction(seed):
        seed.execute("UPDATE photos SET decision='keep',decided_at=? WHERE id=?", (clock(), photo))
    clock.value = "2026-01-03T03:04:05Z"
    worker.run_stage(photo, "classify")
    kept = row(db, "photos", photo)
    assert kept["visibility"] == "active"
    assert kept["junk_tiered_at"] == initial["junk_tiered_at"]
    with transaction(db):
        db.execute("UPDATE photos SET camera_make='Camera' WHERE id=?", (photo,))
    worker.run_stage(photo, "classify")
    assert row(db, "photos", photo)["junk_tier"] == "triage"
    second, _ = add(size=(900, 600), color="green")
    for stage in ("metadata", "embed", "classify"):
        worker.run_stage(second, stage)
    assert row(db, "photos", second)["junk_tier"] == "triage"
    before = worker.versions.copy()
    with transaction(seed):
        seed.execute("UPDATE labels SET prompts=? WHERE name='screenshots'", (json.dumps(["phone screenshot"]),))
    worker.refresh()
    assert worker.versions["classify"] != before["classify"]
    assert worker.versions["embed"] == before["embed"]


@pytest.mark.parametrize(("people_score", "sharpness", "duplicate", "expected"), [
    (.8, 100, False, (0, None, "none")),
    (.2, 100, False, (0, None, "none")),
    (.19, 100, False, (.99, "food", "triage")),
    (.8, 10, False, (.65, "blurry or dark", "triage")),
    (.8, 100, True, (.85, "near-duplicate", "triage")),
    (.8, 10, True, (.85, "near-duplicate", "triage")),
])
def test_non_junk_category_protects_only_against_category_reasons(
        store, monkeypatch, people_score, sharpness, duplicate, expected):
    _, seed, db, worker, add, _ = store
    photo, _ = add()
    seed.execute("UPDATE labels SET enabled=0")
    seed.execute("UPDATE labels SET enabled=1 WHERE name IN ('food','portrait')")
    worker.refresh()
    assert {label["name"] for label in worker.labels} == {"food", "portrait"}
    monkeypatch.setattr(worker.models, "classify", lambda embedding, labels: {
        label["id"]: .99 if label["name"] == "food" else people_score for label in labels})
    for stage in ("metadata", "embed"):
        assert worker.run_stage(photo, stage) == "done"
    db.execute("UPDATE photos SET sharpness=? WHERE id=?", (sharpness, photo))
    if duplicate:
        db.execute("INSERT INTO dup_group_members(photo_id,group_id,suggested_keeper) VALUES (?,1,0)", (photo,))
    assert worker.run_stage(photo, "classify") == "done"
    result = row(db, "photos", photo)
    assert (result["junk_score"], result["junk_reason"], result["junk_tier"]) == expected


@pytest.mark.parametrize("decision", [None, "keep", "junk"])
def test_removing_category_junk_reason_reclassifies_existing_triage(store, monkeypatch, decision):
    _, seed, db, worker, add, clock = store
    photo, _ = add()
    monkeypatch.setattr(worker.models, "classify", lambda embedding, labels: {
        label["id"]: .9 if label["name"] == "food" else .01 for label in labels})
    for stage in ("metadata", "embed", "classify"):
        assert worker.run_stage(photo, stage) == "done"
    assert row(db, "photos", photo)["junk_tier"] == "triage"
    seed.execute("UPDATE photos SET decision=?,decided_at=? WHERE id=?", (decision, clock(), photo))
    before = worker.versions.copy()
    seed.execute("UPDATE labels SET junk_reason=NULL WHERE name='food'")
    worker.refresh()
    assert worker.versions["embed"] == before["embed"]
    assert worker.eligible(photo, "classify")
    clock.value = "2026-01-03T03:04:05Z"
    assert worker.run_stage(photo, "classify") == "done"
    result = row(db, "photos", photo)
    assert (result["junk_score"], result["junk_reason"], result["junk_tier"]) == (0, None, "none")
    assert result["decision"] == decision
    assert result["decided_at"] == "2026-01-02T03:04:05Z"
    assert result["junk_tiered_at"] == clock()


def test_models_missing_errors_not_fake_vectors(store):
    root, _, db, worker, add, _ = store
    photo, _ = add()
    worker.models = Models(root)
    assert worker.run_stage(photo, "embed") == "failed"
    assert db.execute("SELECT count(*) FROM vec_photos").fetchone()[0] == 0
    assert "SigLIP model missing" in row(db, "stage_runs", photo)["error"]
    assert worker.run_stage(photo, "faces") == "failed"
    assert db.execute("SELECT count(*) FROM faces").fetchone()[0] == 0
    with pytest.raises(ValueError):
        vector(np.zeros(768), 768)
    with pytest.raises(ValueError):
        vector(np.array([np.nan] * 512), 512)
    assert vector(np.ones(768), 768).nbytes == 768 * 4


def test_face_model_upgrade_does_not_mix_existing_identities(store):
    _, seed, db, worker, add, _ = store
    old_photo, _ = add()
    new_photo, _ = add(color="green")
    with transaction(seed):
        seed.execute(
            "INSERT INTO faces(photo_id,x,y,w,h,det_score,model_version) VALUES (?,.1,.1,.2,.2,.99,'old-model')",
            (old_photo,))
    worker.refresh()
    called = []
    worker.models.faces = lambda image: called.append(True) or []

    assert worker.run_stage(new_photo, "faces") == "failed"
    assert "identity-preserving migration" in row(db, "stage_runs", new_photo)["error"]
    assert not called
    assert db.execute("SELECT count(*) FROM faces").fetchone()[0] == 1


@pytest.mark.parametrize("failed_faces", [False, True])
def test_duplicate_grouping_does_not_require_face_detection(store, failed_faces):
    _, _, db, worker, add, _ = store
    first, _ = add()
    second, _ = add(color="green")
    worker.models.classify = lambda embedding, labels: {label["id"]: .1 for label in labels}

    def missing_faces(image):
        raise RuntimeError("Face model unavailable")

    worker.models.faces = missing_faces
    for photo in (first, second):
        for stage in ("metadata", "phash", "embed", "classify"):
            assert worker.run_stage(photo, stage) == "done"
        if failed_faces:
            assert worker.run_stage(photo, "faces") == "failed"
    with transaction(db):
        db.execute("UPDATE photos SET phash=42,sharpness=100")
        db.execute("UPDATE photos SET sharpness=50 WHERE id=?", (second,))
    assert worker.eligible(first, "group")
    assert worker.run_stage(first, "group") == "done"
    members = list(db.execute("SELECT * FROM dup_group_members ORDER BY photo_id"))
    assert [(r["photo_id"], r["suggested_keeper"]) for r in members] == [(first, 1), (second, 0)]
    assert members[0]["group_id"] == members[1]["group_id"]
    assert worker.eligible(second, "classify")
    assert worker.run_stage(second, "classify") == "done"
    assert row(db, "photos", second)["junk_reason"] == "near-duplicate"
    assert row(db, "photos", second)["junk_tier"] == "triage"
    # Metadata is still required for the capture-time comparison.
    with transaction(db):
        db.execute("DELETE FROM stage_runs WHERE photo_id=? AND stage='metadata'", (second,))
    assert not worker.eligible(second, "group")


def test_grouping_is_owner_isolated_and_stable(store):
    _, seed, db, worker, add, _ = store
    first, _ = add()
    second, _ = add(color="green")
    outsider, _ = add(owner=2)
    for photo in (first, second, outsider):
        for stage in ("metadata", "phash", "embed", "faces"):
            assert worker.run_stage(photo, stage) == "done"
    # Set deterministic exact pHash agreement independently of fixture colors.
    with transaction(db):
        db.execute("UPDATE photos SET phash=42")
    assert worker.run_stage(second, "group") == "done"
    members = list(db.execute("SELECT * FROM dup_group_members ORDER BY photo_id"))
    assert [r["photo_id"] for r in members] == [first, second]
    assert sum(r["suggested_keeper"] for r in members) == 1
    worker.models.faces = lambda image: [dict(x=.1, y=.1, w=.2, h=.2, det_score=.99, embedding=np.ones(512))]
    assert worker.run_stage(first, "faces") == "done"
    assert worker.run_stage(first, "group") == "done"
    face = db.execute("SELECT * FROM faces WHERE photo_id=?", (first,)).fetchone()
    cluster = face["cluster_id"]
    with transaction(seed):
        person = seed.execute("INSERT INTO people(owner_id,name,created_at) VALUES (1,'Alice','now')").lastrowid
        seed.execute("INSERT INTO cluster_person VALUES (?,?)", (cluster, person))
        seed.execute("INSERT INTO face_overrides VALUES (?,NULL)", (face["id"],))
    assert worker.run_stage(first, "faces") == "done"
    assert worker.run_stage(second, "faces") == "done"
    assert worker.run_stage(second, "group") == "done"
    faces = list(db.execute("SELECT * FROM faces ORDER BY id"))
    assert len(faces) == 2
    assert faces[0]["id"] == face["id"]
    assert faces[0]["cluster_id"] == cluster
    # The user removed this exact face from Alice, so its twin is not labeled Alice.
    assert faces[1]["cluster_id"] != cluster
    assert db.execute("SELECT person_id FROM face_overrides").fetchone()[0] is None
    assert db.execute("SELECT name FROM people").fetchone()[0] == "Alice"


def _unit(*values):
    result = np.zeros(512)
    result[:len(values)] = values
    return result / np.linalg.norm(result)


def _grouped_face(worker, db, add, embedding, color):
    photo, _ = add(color=color)
    worker.models.faces = lambda image: [dict(x=.1, y=.1, w=.2, h=.2, det_score=.99, embedding=embedding)]
    for stage in ("metadata", "phash", "embed", "faces", "group"):
        assert worker.run_stage(photo, stage) == "done"
    return db.execute("SELECT id,cluster_id FROM faces WHERE photo_id=?", (photo,)).fetchone()


def _person_of(db, face_id):
    return db.execute("SELECT person_id FROM v_face_person WHERE face_id=?", (face_id,)).fetchone()[0]


def test_incoming_faces_learn_from_labeled_and_corrected_faces(store):
    _, seed, db, worker, add, _ = store
    first = _grouped_face(worker, db, add, _unit(1), "red")
    # A different angle/age of the same person that initially formed its own cluster.
    second = _grouped_face(worker, db, add, _unit(0, 1), "green")
    assert first["cluster_id"] != second["cluster_id"]
    with transaction(seed):
        alice = seed.execute("INSERT INTO people(owner_id,name,created_at) VALUES (1,'Alice','now')").lastrowid
        seed.execute("INSERT INTO cluster_person VALUES (?,?)", (first["cluster_id"], alice))
        seed.execute("INSERT INTO face_overrides VALUES (?,?)", (second["id"], alice))
    incoming = _grouped_face(worker, db, add, _unit(.1, 1), "yellow")
    # Matches only the corrected face, yet joins Alice instead of the old unnamed cluster.
    assert incoming["cluster_id"] == first["cluster_id"]
    assert _person_of(db, incoming["id"]) == alice
    prediction = db.execute("SELECT * FROM face_named_predictions").fetchone()
    assert (prediction["face_id"], prediction["person_id"], prediction["cluster_id"]) == (
        incoming["id"], alice, first["cluster_id"])
    assert prediction["cosine"] == pytest.approx(1 / np.sqrt(1.01))
    assert prediction["runner_up_cosine"] is None
    assert db.execute("SELECT count(*) FROM face_labels").fetchone()[0] == 0
    with transaction(seed):
        seed.execute("INSERT INTO face_overrides VALUES (?,NULL)", (incoming["id"],))
        seed.execute("INSERT INTO face_labels VALUES (?,NULL,'now',1)", (incoming["id"],))
        seed.execute("UPDATE settings SET value='false' WHERE key='feedback.face_v1'")
    photo_id = db.execute("SELECT photo_id FROM faces WHERE id=?", (incoming["id"],)).fetchone()[0]
    assert worker.run_stage(photo_id, "group") == "done"
    later = _grouped_face(worker, db, add, _unit(1), "cyan")
    assert _person_of(db, later["id"]) == alice
    assert _person_of(db, incoming["id"]) is None
    assert db.execute("SELECT count(*) FROM face_named_predictions").fetchone()[0] == 1


def test_ambiguous_incoming_faces_stay_unnamed(store):
    _, seed, db, worker, add, _ = store
    first = _grouped_face(worker, db, add, _unit(1, .1), "red")
    second = _grouped_face(worker, db, add, _unit(.1, 1), "green")
    with transaction(seed):
        for face, name in ((first, "Alice"), (second, "Bob")):
            person = seed.execute("INSERT INTO people(owner_id,name,created_at) VALUES (1,?,'now')", (name,)).lastrowid
            seed.execute("INSERT INTO cluster_person VALUES (?,?)", (face["cluster_id"], person))
    clear = _grouped_face(worker, db, add, _unit(1, .15), "blue")
    assert clear["cluster_id"] == first["cluster_id"]
    between = _grouped_face(worker, db, add, _unit(1, 1), "yellow")
    assert between["cluster_id"] not in (first["cluster_id"], second["cluster_id"])
    assert _person_of(db, between["id"]) is None
    predictions = db.execute("SELECT face_id,cosine,runner_up_cosine FROM face_named_predictions").fetchall()
    assert len(predictions) == 1 and predictions[0]["face_id"] == clear["id"]
    assert predictions[0]["cosine"] > predictions[0]["runner_up_cosine"]


def test_near_faces_join_unnamed_clusters_by_average_similarity(store):
    _, _, db, worker, add, _ = store
    first = _grouped_face(worker, db, add, _unit(1), "red")
    # Similarity .45: below the named threshold, but typical for the same person.
    near = _grouped_face(worker, db, add, _unit(.45, np.sqrt(1 - .45 ** 2)), "green")
    assert near["cluster_id"] == first["cluster_id"]
    stranger = _grouped_face(worker, db, add, _unit(0, 0, 1), "blue")
    assert stranger["cluster_id"] != first["cluster_id"]


def test_cluster_scores_average_every_member_of_large_clusters():
    import sqlite3
    from worker.grouping import FACE_VERSION, _Clusters
    db = sqlite3.connect(":memory:")
    db.executescript("""CREATE TABLE faces(id INTEGER PRIMARY KEY, cluster_id INTEGER, model_version TEXT);
                        CREATE TABLE vec_faces(face_id INTEGER, embedding BLOB);
                        CREATE TABLE cluster_person(cluster_id INTEGER, person_id INTEGER);
                        CREATE TABLE face_suggestion_reviews(cluster_id INTEGER);
                        CREATE TABLE face_suggestion_undo(cluster_id INTEGER);""")
    # More members than one fetch batch, with a distinct tail after the old 512-member cap.
    embeddings = [_unit(1)] * 1100 + [_unit(0, 1)] * 200
    for face, embedding in enumerate(embeddings, 1):
        db.execute("INSERT INTO faces VALUES (?,7,?)", (face, FACE_VERSION))
        db.execute("INSERT INTO vec_faces VALUES (?,?)", (face, embedding.astype("<f4").tobytes()))
    clusters = _Clusters(db, 1)
    assert clusters.load(7)[1] == 1300
    assert clusters.score(_unit(0, 1), 7) == pytest.approx(200 / 1300, abs=1e-6)


def test_unowned_clusters_consolidate_but_owned_clusters_are_kept(store):
    _, seed, db, worker, add, _ = store
    a = _grouped_face(worker, db, add, _unit(1), "red")
    b = _grouped_face(worker, db, add, _unit(.3, 1), "green")
    assert a["cluster_id"] != b["cluster_id"]
    bridge = _grouped_face(worker, db, add, _unit(1, 1), "blue")
    clusters = {r[0] for r in db.execute("SELECT cluster_id FROM faces")}
    assert len(clusters) == 1 and bridge["cluster_id"] in clusters
    assert db.execute("SELECT count(*) FROM face_clusters").fetchone()[0] == 1

    c = _grouped_face(worker, db, add, _unit(0, 0, 1), "yellow")
    d = _grouped_face(worker, db, add, _unit(0, 0, .3, 1), "white")
    with transaction(seed):
        hidden = seed.execute("INSERT INTO people(owner_id,hidden,created_at) VALUES (1,1,'now')").lastrowid
        seed.execute("INSERT INTO cluster_person VALUES (?,?)", (c["cluster_id"], hidden))
    _grouped_face(worker, db, add, _unit(0, 0, 1, 1), "black")
    assert db.execute("SELECT cluster_id FROM faces WHERE id=?", (c["id"],)).fetchone()[0] == c["cluster_id"]
    assert db.execute("SELECT cluster_id FROM faces WHERE id=?", (d["id"],)).fetchone()[0] != c["cluster_id"]


@pytest.mark.parametrize("reference", ["review", "undo"])
@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("protected", ["a", "b"])
def test_reviewed_cluster_is_not_consolidated_even_if_review_arrives_after_compute(
        store, monkeypatch, reference, late, protected):
    _, seed, db, worker, add, _ = store
    a = _grouped_face(worker, db, add, _unit(1), "red")
    b = _grouped_face(worker, db, add, _unit(.3, 1), "green")
    reviewed = a if protected == "a" else b
    with transaction(seed):
        person = seed.execute("INSERT INTO people(owner_id,name,created_at) VALUES (1,'Alice','now')").lastrowid

    def review():
        with transaction(seed):
            if reference == "review":
                seed.execute("INSERT INTO face_suggestion_reviews VALUES (?,?,'no','now')", (reviewed["cluster_id"], person))
            else:
                seed.execute(
                    "INSERT INTO face_suggestion_undo(owner_id,person_id,cluster_id,before_state,after_state) "
                    "VALUES (1,?,?, '{}','{}')", (person, reviewed["cluster_id"]))

    if not late:
        review()
    else:
        original_compute = worker.compute
        def compute(stage, photo, path):
            commit = original_compute(stage, photo, path)
            if stage == "group":
                review()
            return commit
        monkeypatch.setattr(worker, "compute", compute)
    _grouped_face(worker, db, add, _unit(1, 1), "blue")
    assert db.execute("SELECT cluster_id FROM faces WHERE id=?", (a["id"],)).fetchone()[0] == a["cluster_id"]
    assert db.execute("SELECT cluster_id FROM faces WHERE id=?", (b["id"],)).fetchone()[0] == b["cluster_id"]
    assert db.execute("SELECT 1 FROM face_clusters WHERE id=?", (reviewed["cluster_id"],)).fetchone()

    from worker.regroup import regroup
    regroup(db)
    assert db.execute("SELECT cluster_id FROM faces WHERE id=?", (reviewed["id"],)).fetchone()[0] == reviewed["cluster_id"]
    assert db.execute("SELECT 1 FROM face_clusters WHERE id=?", (reviewed["cluster_id"],)).fetchone()


def test_old_exhausted_group_failure_is_retried_with_fixed_version(store):
    _, _, db, worker, add, _ = store
    photo, _ = add()
    for stage in ("metadata", "phash", "embed"):
        assert worker.run_stage(photo, stage) == "done"
    old_version = worker.versions["group"].replace("group:4:", "group:3:", 1)
    db.execute(
        "INSERT INTO stage_runs(photo_id,stage,version,status,attempts,run_after,error,updated_at) "
        "VALUES (?,'group',?,'failed',3,'2099-01-01T00:00:00Z','IntegrityError: FOREIGN KEY constraint failed','now')",
        (photo, old_version))
    assert worker.eligible(photo, "group")
    assert worker.run_stage(photo, "group") == "done"
    result = db.execute("SELECT * FROM stage_runs WHERE photo_id=? AND stage='group'", (photo,)).fetchone()
    assert (result["version"], result["status"], result["attempts"], result["error"], result["run_after"]) == (
        worker.versions["group"], "done", 1, None, None)


def test_regroup_releases_only_unlabeled_clusters(store):
    from worker.regroup import regroup
    _, seed, db, worker, add, _ = store
    named = _grouped_face(worker, db, add, _unit(1), "red")
    loose = _grouped_face(worker, db, add, _unit(0, 1), "green")
    corrected = _grouped_face(worker, db, add, _unit(0, 0, 1), "blue")
    with transaction(seed):
        alice = seed.execute("INSERT INTO people(owner_id,name,created_at) VALUES (1,'Alice','now')").lastrowid
        seed.execute("INSERT INTO cluster_person VALUES (?,?)", (named["cluster_id"], alice))
        seed.execute("INSERT INTO face_overrides VALUES (?,?)", (corrected["id"], alice))
    assert regroup(db) == {"faces_released": 1, "clusters_removed": 1}
    rows = dict(db.execute("SELECT id,cluster_id FROM faces"))
    assert rows == {named["id"]: named["cluster_id"], loose["id"]: None, corrected["id"]: corrected["cluster_id"]}
    assert worker.eligible(db.execute("SELECT photo_id FROM faces WHERE id=?", (loose["id"],)).fetchone()[0], "group")


def test_cycle_is_bounded_stage_first_and_idempotent(store):
    _, _, db, worker, add, _ = store
    first, _ = add()
    second, _ = add(color="green")
    worker.batch_size = 1
    outcome = worker.cycle()
    assert outcome == {"done": 1, "failed": 0, "skipped": 0}
    assert [r[0] for r in db.execute("SELECT stage FROM stage_runs")] == ["metadata"]
    assert worker.cycle()["done"] == 1
    assert db.execute("SELECT count(*) FROM stage_runs WHERE stage='metadata'").fetchone()[0] == 2
    assert not worker.eligible(first, "metadata")
    assert not worker.eligible(second, "metadata")


def test_libvips_thumbnail_outputs_or_explicit_dependency_failure(store):
    from contracts import thumbnail_path
    _, _, db, worker, add, _ = store
    photo, _ = add(size=(500, 300))
    worker.run_stage(photo, "metadata")
    assert row(db, "photos", photo)["thumbs_ready_at"] is None
    result = worker.run_stage(photo, "thumbs")
    if result == "failed":
        error = db.execute("SELECT error FROM stage_runs WHERE stage='thumbs'").fetchone()[0]
        assert "libvips" in error or "HEIF" in error
        assert row(db, "photos", photo)["thumbs_ready_at"] is None
    else:
        original = row(db, "photos", photo)
        assert original["thumbs_ready_at"] is not None
        for size in (256, 1600):
            with Image.open(thumbnail_path(original["sha256"], size, worker.root)) as thumbnail:
                assert thumbnail.format == "WEBP"
                assert max(thumbnail.size) <= size
        # A rerun (e.g. after a thumbnail version bump) never moves or clears readiness.
        worker.clock = lambda: "2099-01-01T00:00:00Z"
        assert worker.run_stage(photo, "thumbs") == "done"
        assert row(db, "photos", photo)["thumbs_ready_at"] == original["thumbs_ready_at"]


def test_missing_previews_can_be_requeued_without_reprocessing_faces_or_other_stages(store):
    from contracts import thumbnail_path
    from worker.pipeline import queue_missing_thumbnails
    root, seed, db, worker, add, _ = store
    photo, _ = add()
    complete, _ = add(color="green")
    purged, _ = add(color="yellow")
    for candidate in (photo, complete, purged):
        assert worker.run_stage(candidate, "metadata") == "done"
        assert worker.run_stage(candidate, "thumbs") == "done"
    worker.models.faces = lambda image: [dict(
        x=.1, y=.1, w=.2, h=.2, det_score=.99, embedding=np.eye(1, 512)[0])]
    assert worker.run_stage(photo, "faces") == "done"
    face = db.execute("SELECT id FROM faces WHERE photo_id=?", (photo,)).fetchone()[0]
    with transaction(seed):
        seed.execute("INSERT INTO people(id,owner_id,name,created_at) VALUES(81,1,'Retained name','2026-01-02')")
        seed.execute("INSERT INTO face_labels VALUES(?,81,'2026-01-02',1)", (face,))
        seed.execute("INSERT INTO face_overrides VALUES(?,81)", (face,))
        seed.execute("UPDATE photos SET original_state='purged' WHERE id=?", (purged,))
    for candidate in (photo, purged):
        digest = row(db, "photos", candidate)["sha256"]
        thumbnail_path(digest, 1600, root).unlink()
    def preserved():
        return {name: [tuple(item) for item in db.execute(f"SELECT * FROM {name}")]
                for name in ("photos", "faces", "vec_faces", "people", "face_labels", "face_overrides")}
    before = preserved()
    other_stages = [tuple(item) for item in db.execute("SELECT * FROM stage_runs WHERE stage!='thumbs'")]
    assert queue_missing_thumbnails(db, root) == {"missing_previews": 1, "thumbnail_rows_requeued": 1}
    assert worker.eligible(photo, "thumbs")
    assert not worker.eligible(photo, "faces")
    assert not worker.eligible(complete, "thumbs")
    assert not worker.eligible(purged, "thumbs")
    assert worker.run_stage(photo, "thumbs") == "done"
    assert queue_missing_thumbnails(db, root) == {"missing_previews": 0, "thumbnail_rows_requeued": 0}
    assert preserved() == before
    assert [tuple(item) for item in db.execute("SELECT * FROM stage_runs WHERE stage!='thumbs'")] == other_stages


def test_cycle_refreshes_thresholds_and_yields_without_claiming(store):
    _, seed, db, worker, add, _ = store
    photo, _ = add()
    previous = worker.versions.copy()
    with transaction(seed):
        seed.execute("UPDATE settings SET value='0.8' WHERE key='junk.auto_threshold'")
    worker.refresh()
    assert worker.settings["junk.auto_threshold"] == .8
    assert worker.versions["classify"] != previous["classify"]
    worker.governor.allowed = lambda *args: False
    assert worker.cycle() == {"done": 0, "failed": 0, "skipped": 0}
    assert db.execute("SELECT count(*) FROM stage_runs").fetchone()[0] == 0
    assert db.execute("SELECT state FROM service_status WHERE service='worker'").fetchone()[0] == "paused"


def test_initial_batch_clusters_preserve_identity_across_reruns(store):
    _, _, db, worker, add, _ = store
    photos = [add(color=color)[0] for color in ("red", "green", "yellow")]
    for index, photo in enumerate(photos):
        embedding = np.zeros(512)
        embedding[0 if index < 2 else 1] = 1
        worker.models.faces = lambda image, value=embedding: [
            dict(x=.1, y=.1, w=.2, h=.2, det_score=.99, embedding=value)]
        for stage in ("metadata", "phash", "embed", "faces"):
            assert worker.run_stage(photo, stage) == "done"
    assert worker.run_stage(photos[0], "group") == "done"
    before = [tuple(r) for r in db.execute("SELECT id,cluster_id FROM faces ORDER BY id")]
    assert before[0][1] == before[1][1]
    assert before[2][1] != before[0][1]
    assert worker.run_stage(photos[0], "group") == "done"
    assert [tuple(r) for r in db.execute("SELECT id,cluster_id FROM faces ORDER BY id")] == before


def test_cli_once_runs_with_an_empty_migrated_store(store):
    import subprocess
    import sys
    root, *_ = store
    outcome = subprocess.run(
        [sys.executable, "-m", "worker", "--once", "--root", str(root)],
        capture_output=True, text=True, timeout=30)
    assert outcome.returncode == 0, outcome.stderr
    assert json.loads(outcome.stdout) == {"done": 0, "failed": 0, "skipped": 0}


def test_generated_heic_decodes_and_produces_real_image_derivations(store):
    _, _, db, worker, add, _ = store
    photo, path = add(ext="heic")
    assert open_image(path).size == (96, 64)
    assert worker.run_stage(photo, "metadata") == "done"
    assert worker.run_stage(photo, "phash") == "done"
    result = row(db, "photos", photo)
    assert (result["width"], result["height"]) == (96, 64)
    assert result["phash"] is not None


@pytest.mark.parametrize("ext", ["jpg", "heic"])
def test_real_libvips_thumbnail_orientation_and_heic(store, ext):
    from contracts import thumbnail_path
    try:
        import pyvips
    except (ImportError, OSError):
        pytest.skip("Install pyvips-binary or native libvips for codec integration tests")
    _, _, db, worker, add, _ = store
    exif = Image.Exif()
    exif[274] = 6
    photo, path = add(size=(500, 300), exif=exif, ext=ext)
    expected = open_image(path).size
    assert worker.run_stage(photo, "metadata") == "done"
    assert worker.run_stage(photo, "thumbs") == "done", db.execute(
        "SELECT error FROM stage_runs WHERE photo_id=? AND stage='thumbs'", (photo,)).fetchone()[0]
    original = row(db, "photos", photo)
    assert (original["width"], original["height"]) == expected
    for size in (256, 1600):
        output = thumbnail_path(original["sha256"], size, worker.root)
        with Image.open(output) as thumbnail:
            assert thumbnail.format == "WEBP"
            assert max(thumbnail.size) <= min(max(expected), size)
            assert thumbnail.width / thumbnail.height == pytest.approx(expected[0] / expected[1], abs=.01)
        assert not output.with_name(output.name + ".partial").exists()
