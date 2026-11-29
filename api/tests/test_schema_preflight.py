import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="native Linux preflight")


@pytest.fixture(scope="session")
def checker(tmp_path_factory):
    # The compilerless gate must build this exported tree in its offline compiler
    # container, then bind that gate-owned output into each Python test shard.
    supplied = os.environ.get("PHOTOHOST_SCHEMA_PREFLIGHT_TEST_BINARY")
    if supplied:
        binary = Path(supplied)
        assert binary.is_file(), supplied
        return binary
    compiler = shutil.which(os.environ.get("CC", "cc"))
    if not compiler:
        pytest.fail(
            "Native preflight coverage is required: compile this exported tree with "
            "deploy/build-schema-preflight.sh in the offline compiler container, then "
            "set PHOTOHOST_SCHEMA_PREFLIGHT_TEST_BINARY to that gate-owned output "
            "(or provide a local C compiler)."
        )
    build = tmp_path_factory.mktemp("schema-preflight-build")
    binary = build / "check"
    subprocess.run(
        ["sh", str(ROOT / "deploy" / "build-schema-preflight.sh"), str(binary)],
        env={**os.environ, "CC": compiler, "TMPDIR": str(build)},
        check=True, capture_output=True, text=True, timeout=60,
    )
    return binary


@pytest.fixture
def contracts(tmp_path):
    directory = tmp_path / "contracts"
    (directory / "migrations").mkdir(parents=True)
    (directory / "constants.py").write_text("SCHEMA_VERSION = 3\n")
    (directory / "migrate.py").write_text("# Present, but never executed by the native checker.\n")
    for version in (1, 2, 3):
        (directory / "migrations" / f"{version:03}_fixture.sql").write_text(
            "-- These files describe expected versions; they must not be executed.\n"
        )
    return directory


def make_database(path, versions=(1, 2, 3), *, strict=True):
    with sqlite3.connect(path) as db:
        schema = "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL" if strict else "version, applied_at"
        db.execute(f"CREATE TABLE schema_migrations({schema})" + (" STRICT" if strict else ""))
        db.executemany("INSERT INTO schema_migrations VALUES (?, 'fixture')", [(v,) for v in versions])
    return path


def run(checker, database, contracts, **kwargs):
    return subprocess.run(
        [str(checker), str(database), str(contracts)],
        capture_output=True, text=True, timeout=15, **kwargs,
    )


def assert_refused(result):
    assert result.returncode == 1, result
    assert "schema-preflight:" in result.stderr


def snapshot(*paths):
    return [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths]


def test_self_test_needs_no_database_or_python(checker, tmp_path):
    result = subprocess.run(
        [str(checker), "--self-test"], cwd=tmp_path, env={"PATH": "/nonexistent"},
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert list(tmp_path.iterdir()) == []


def test_matching_state_passes_without_writes(checker, contracts, tmp_path):
    database = make_database(tmp_path / "photos ? # ü.sqlite")
    before = snapshot(database)
    result = run(checker, database, contracts)
    assert result.returncode == 0, result.stderr
    assert snapshot(database) == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["contracts", database.name]


def test_actual_deployed_contract(checker, tmp_path):
    from contracts.constants import SCHEMA_VERSION

    directory = ROOT / "contracts"
    versions = {int(path.stem.split("_")[0]) for path in (directory / "migrations").glob("*.sql")}
    assert max(versions) == SCHEMA_VERSION
    database = make_database(tmp_path / "photos.sqlite", versions)
    result = run(checker, database, directory)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("versions", [(1, 2), (1, 2, 3, 4), (1, 3), (2, 3), ()],
                         ids=["older", "newer", "missing-middle", "missing-first", "empty"])
def test_applied_set_must_equal_known_set(checker, contracts, tmp_path, versions):
    database = make_database(tmp_path / "photos.sqlite", versions)
    before = snapshot(database)
    assert_refused(run(checker, database, contracts))
    assert snapshot(database) == before


def test_known_set_does_not_imply_contiguous_versions(checker, contracts, tmp_path):
    (contracts / "migrations" / "002_fixture.sql").unlink()
    database = make_database(tmp_path / "photos.sqlite", (1, 3))
    result = run(checker, database, contracts)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("versions", [(1, 2, 3, 3), ("1", 2, 3), (1.0, 2, 3), (None, 2, 3)])
def test_unexpected_rows_fail_closed(checker, contracts, tmp_path, versions):
    database = make_database(tmp_path / "photos.sqlite", versions, strict=False)
    assert_refused(run(checker, database, contracts))


@pytest.mark.parametrize("kind", ["missing", "empty", "corrupt", "directory"])
def test_invalid_database_fails_without_creating_or_changing_it(checker, contracts, tmp_path, kind):
    database = tmp_path / "photos.sqlite"
    if kind == "empty":
        database.touch()
    elif kind == "corrupt":
        database.write_bytes(b"not a sqlite database" * 512)
    elif kind == "directory":
        database.mkdir()
    before = snapshot(database) if kind in ("empty", "corrupt") else None
    assert_refused(run(checker, database, contracts))
    if before:
        assert snapshot(database) == before
    if kind == "missing":
        assert not database.exists()


def test_unreadable_database_fails(checker, contracts, tmp_path):
    database = make_database(tmp_path / "photos.sqlite")
    database.chmod(0)
    try:
        # Root bypasses chmod; drop privileges only in the disposable child.
        if os.getuid() == 0:
            tmp_path.chmod(0o755)
            contracts.chmod(0o755)
            for path in contracts.rglob("*"):
                path.chmod(0o755 if path.is_dir() else 0o644)
            shutil.copy(checker, tmp_path / "check")
            result = subprocess.run(
                ["./check", "./photos.sqlite", "./contracts"], cwd=tmp_path,
                user=65534, group=65534, extra_groups=[],
                capture_output=True, text=True, timeout=15,
            )
        else:
            result = run(checker, database, contracts)
        assert_refused(result)
        assert "unreadable" in result.stderr
    finally:
        database.chmod(0o600)


@pytest.mark.parametrize("schema", [
    "CREATE TABLE unrelated(value)",
    "CREATE VIEW schema_migrations AS SELECT 1 AS version",
    "CREATE TABLE schema_migrations(other_column)",
])
def test_missing_or_wrong_migration_table_fails(checker, contracts, tmp_path, schema):
    database = tmp_path / "photos.sqlite"
    with sqlite3.connect(database) as db:
        db.execute(schema)
    assert_refused(run(checker, database, contracts))


def test_corrupt_migration_btree_fails(checker, contracts, tmp_path):
    database = make_database(tmp_path / "photos.sqlite")
    with sqlite3.connect(database) as db:
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        page = db.execute("SELECT rootpage FROM sqlite_schema WHERE name='schema_migrations'").fetchone()[0]
    contents = bytearray(database.read_bytes())
    contents[(page - 1) * page_size] = 0
    database.write_bytes(contents)
    assert_refused(run(checker, database, contracts))


@pytest.mark.parametrize("missing", ["migrate.py", "constants.py", "migrations", "migrations/002_fixture.sql"])
def test_incomplete_deployed_contract_fails(checker, contracts, tmp_path, missing):
    database = make_database(tmp_path / "photos.sqlite")
    target = contracts / missing
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    assert_refused(run(checker, database, contracts))


@pytest.mark.parametrize("constant", [
    "", "OTHER = 3\n", "SCHEMA_VERSION = 2\n", "SCHEMA_VERSION = 4\n",
    "SCHEMA_VERSION = 1 + 2\n", "SCHEMA_VERSION = 3\nSCHEMA_VERSION = 3\n",
])
def test_schema_constant_must_match_migration_files(checker, contracts, tmp_path, constant):
    database = make_database(tmp_path / "photos.sqlite")
    (contracts / "constants.py").write_text(constant)
    assert_refused(run(checker, database, contracts))


@pytest.mark.parametrize("name", ["003_duplicate.sql", "invalid.sql", "004_.sql"])
def test_unexpected_migration_names_fail(checker, contracts, tmp_path, name):
    database = make_database(tmp_path / "photos.sqlite")
    (contracts / "migrations" / name).write_text("-- inert\n")
    assert_refused(run(checker, database, contracts))


@pytest.mark.parametrize("change", [
    "INSERT INTO schema_migrations VALUES (4, 'wal-only')",
    "DELETE FROM schema_migrations WHERE version=2",
])
def test_committed_wal_mismatch_is_seen_without_writes_or_checkpoint(
    checker, contracts, tmp_path, change,
):
    database = make_database(tmp_path / "photos.sqlite")
    writer = sqlite3.connect(database)
    try:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.execute(change)
        writer.commit()
        wal = Path(str(database) + "-wal")
        assert wal.stat().st_size > 0
        base_only = tmp_path / "base-only.sqlite"
        base_only.write_bytes(database.read_bytes())
        with sqlite3.connect(f"{base_only.as_uri()}?mode=ro", uri=True) as db:
            assert db.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall() == [(1,), (2,), (3,)]
        before = snapshot(database, wal)
        assert_refused(run(checker, database, contracts))
        assert snapshot(database, wal) == before
    finally:
        writer.close()


def test_uncommitted_wal_change_does_not_change_committed_snapshot(checker, contracts, tmp_path):
    database = make_database(tmp_path / "photos.sqlite")
    writer = sqlite3.connect(database)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("INSERT INTO schema_migrations VALUES (4, 'not-committed')")
        result = run(checker, database, contracts)
        assert result.returncode == 0, result.stderr
    finally:
        writer.rollback()
        writer.close()


def test_exclusive_lock_fails_within_bound(checker, contracts, tmp_path):
    database = make_database(tmp_path / "photos.sqlite")
    writer = sqlite3.connect(database)
    try:
        writer.execute("BEGIN EXCLUSIVE")
        started = time.monotonic()
        assert_refused(run(checker, database, contracts))
        assert time.monotonic() - started < 5
    finally:
        writer.rollback()
        writer.close()
