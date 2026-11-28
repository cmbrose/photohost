import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from contracts.store import ORIGINALS_MARKER
from deploy import storage_migrate as migrate

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"


def put(root, data, ext="jpg", name=None):
    sha = hashlib.sha256(data).hexdigest()
    name = name or f"{sha}.{ext}"
    path = Path(root) / name[:2] / name[2:4] / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return name


def database(path, rows):
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE photos (sha256 TEXT, ext TEXT, bytes INTEGER, original_state TEXT)")
    db.executemany("INSERT INTO photos VALUES (?, ?, ?, ?)", rows)
    db.commit()
    db.close()


def test_marker_name_is_the_same_in_the_app_the_tool_and_the_shell_helper():
    assert migrate.MARKER == ORIGINALS_MARKER
    assert f"ORIGINALS_MARKER={ORIGINALS_MARKER}\n" in (DEPLOY / "storage.sh").read_text()


def test_copy_lists_only_files_it_wrote_and_is_repeatable(tmp_path):
    source, target = tmp_path / "src", tmp_path / "dst"
    names = {put(source, bytes([i]) * 100) for i in range(3)}
    (source / ".staging").mkdir()
    (source / ".staging" / "left.part").write_bytes(b"x")
    manifest = tmp_path / "m.txt"
    first = migrate.copy(source, target, megabytes_per_second=0, manifest=manifest)
    assert first["copied"] == 3 and not first["errors"] and not first["corrupt_source"]
    assert set(manifest.read_text().split()) == names
    again = tmp_path / "again.txt"
    second = migrate.copy(source, target, megabytes_per_second=0, manifest=again)
    assert second["copied"] == 0 and second["skipped"] == 3 and again.read_text() == ""
    late = put(source, b"late" * 50)
    third = migrate.copy(source, target, megabytes_per_second=0, manifest=again)
    assert third["copied"] == 1 and again.read_text().split() == [late]
    assert not list((target / ".staging").iterdir())


def test_a_source_file_whose_bytes_do_not_match_its_name_is_never_installed(tmp_path):
    source, target = tmp_path / "src", tmp_path / "dst"
    good = put(source, b"good" * 10)
    bad = put(source, b"actual bytes", name=hashlib.sha256(b"other bytes").hexdigest() + ".jpg")
    manifest = tmp_path / "m.txt"
    result = migrate.copy(source, target, megabytes_per_second=0, manifest=manifest)
    assert result["corrupt_source"] == [bad] and result["copied"] == 1
    assert manifest.read_text().split() == [good]
    assert not migrate.location(target, bad).exists()
    assert migrate.main(["copy", "--src", str(source), "--dst", str(target), "--max-mbps", "0"]) == 1


def test_full_verify_rehashes_everything_but_a_listed_verify_only_the_listed_files(tmp_path):
    source, target = tmp_path / "src", tmp_path / "dst"
    names = sorted(put(source, bytes([i]) * 64) for i in range(4))
    migrate.copy(source, target, megabytes_per_second=0)
    damaged = migrate.location(target, names[0])
    damaged.write_bytes(b"\0" * damaged.stat().st_size)
    listed = tmp_path / "names.txt"
    listed.write_text(names[1] + "\n")
    partial = migrate.verify(target, source=source, names=listed)
    assert partial["ok"] and partial["hash_scope"] == "listed" and partial["hashed"] == 1
    full = migrate.verify(target, source=source)
    assert not full["ok"] and full["hash_scope"] == "all" and full["hashed"] == 4
    assert full["hash_mismatch"] == 1 and full["examples"]["hash_mismatch"] == [names[0]]
    assert migrate.verify(target, source=source, rehash=False)["hash_scope"] == "none"


def test_verify_fails_when_the_copy_lacks_a_source_file_a_database_original_or_a_listed_name(tmp_path):
    source, target = tmp_path / "src", tmp_path / "dst"
    keep, lost = put(source, b"keep" * 8), put(source, b"lost" * 8)
    migrate.copy(source, target, megabytes_per_second=0)
    migrate.location(target, lost).unlink()
    rows = [(n[:64], n[65:], migrate.location(source, n).stat().st_size, "present") for n in (keep, lost)]
    rows.append(("f" * 64, "jpg", 5, "missing"))
    db = tmp_path / "photos.sqlite"
    database(db, rows)
    listed = tmp_path / "names.txt"
    listed.write_text(lost + "\n")
    result = migrate.verify(target, source=source, database=db, names=listed)
    assert not result["ok"]
    assert result["missing_from_destination"] == 2  # once as a listed name, once vs the source
    assert result["database_missing"] == 1 and result["database_files"] == 2
    migrate.copy(source, target, megabytes_per_second=0)
    assert migrate.verify(target, source=source, database=db)["ok"]
    # Extra files at the destination are reported but never fail the check.
    extra = put(target, b"orphan")
    final = migrate.verify(target, source=source, database=db)
    assert final["ok"] and final["extra_vs_source"] == 1 and final["examples"]["extra_vs_source"] == [extra]


def test_a_copy_with_a_wrong_size_is_reported_against_source_and_database(tmp_path):
    source, target = tmp_path / "src", tmp_path / "dst"
    name = put(source, b"payload" * 5)
    put(target, b"short", name=name)
    db = tmp_path / "photos.sqlite"
    database(db, [(name[:64], "jpg", migrate.location(source, name).stat().st_size, "present")])
    result = migrate.verify(target, source=source, database=db, rehash=False)
    assert not result["ok"] and result["size_differs_from_source"] == 1 and result["database_size_differs"] == 1


def test_manifest_lines_must_be_original_names(tmp_path):
    listing = tmp_path / "bad.txt"
    listing.write_text("../../etc/passwd\n")
    with pytest.raises(ValueError):
        migrate.read_names(listing)
    with pytest.raises(ValueError):
        migrate.verify(tmp_path, names=listing)


def test_the_database_is_opened_read_only(tmp_path):
    db = tmp_path / "photos.sqlite"
    database(db, [("a" * 64, "jpg", 1, "present")])
    assert migrate.database_originals(db) == {"a" * 64 + ".jpg": 1}
    # mode=ro never creates a missing database.
    with pytest.raises(sqlite3.OperationalError):
        migrate.database_originals(tmp_path / "absent.sqlite")
    assert not (tmp_path / "absent.sqlite").exists()


def test_mark_creates_the_store_id_once(tmp_path):
    first = migrate.mark(tmp_path)
    assert first["marker"] == "created" and len(first["id"]) == 32
    stored = json.loads((tmp_path / ORIGINALS_MARKER).read_text())
    assert stored["id"] == first["id"] and stored["store"] == "photohost-originals"
    assert migrate.mark(tmp_path)["marker"] == "exists"
    assert json.loads((tmp_path / ORIGINALS_MARKER).read_text())["id"] == first["id"]


def test_the_copy_throttle_spaces_out_bytes():
    waits, clock = [], [0.0]
    limiter = migrate.Limiter(1, sleep=waits.append, clock=lambda: clock[0])
    limiter.consume(1_000_000)
    limiter.consume(500_000)
    assert waits == pytest.approx([1.0, 1.5])
    assert migrate.wait_for_headroom(0, sleep=waits.append) == 0
    loads = iter([9.0, 9.0, 1.0])
    assert migrate.wait_for_headroom(4, sleep=lambda _: None, load=lambda: (next(loads), 0, 0)) == 10
