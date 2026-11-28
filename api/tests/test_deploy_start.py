import gzip
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest


@pytest.mark.skipif(os.name == "nt" or shutil.which("bash") is None, reason="requires bash")
@pytest.mark.parametrize("failure", ["ready", "asset", "identity", "public", "none"])
def test_candidate_and_public_checks_preserve_prior_route_on_failure(tmp_path, failure):
    root = Path(__file__).resolve().parents[2]
    for slot in ("api", "api-green"):
        (tmp_path / slot).mkdir()
        (tmp_path / slot / "marker").write_text(slot)
    (tmp_path / "active").symlink_to("api")
    curl = tmp_path / "curl"
    curl.write_text("""#!/bin/sh
case "$*" in
 *public*) test "$FAILURE" != public || exit 22;;
esac
case "$*" in
 */photos) echo '<div id="app"><script src="/photos/assets/app.js">' ;;
 */photos/assets/*) test "$FAILURE" != asset ;;
 */health) echo '{"status":"ok"}' ;;
 */ready) test "$FAILURE" != ready || exit 22
     echo "x-photohost-release: $(if [ "$FAILURE" = identity ]; then echo stale; else echo new; fi)"
     echo; echo '{"status":"ok"}' ;;
 *) exit 99 ;;
esac
""")
    curl.chmod(0o755)
    result = subprocess.run(["bash", "-c", """
        set -eu
        source "$1"
        check_public() { check_http http://public new; }
        check_http http://candidate new
        activate . api-green api
    """, "_", str(root / "deploy" / "handover.sh")], cwd=tmp_path, timeout=10,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "FAILURE": failure})
    assert (result.returncode == 0) == (failure == "none")
    assert (tmp_path / "active" / "marker").read_text() == ("api-green" if failure == "none" else "api")


@pytest.mark.skipif(os.name == "nt", reason="requires Linux symlinks and flock")
def test_sync_stages_without_touching_live_tree_or_marker_and_refuses_stale_parent(tmp_path):
    root = Path(__file__).resolve().parents[2]
    script = (root / "deploy" / "copy-app.sh").read_text().replace("root=/srv/photohost", f'root="{tmp_path}"')
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "legacy").touch()
    marker = tmp_path / "deployed-commit"
    marker.write_text("old\n")
    archive = tmp_path / "release.tar"
    with tarfile.open(archive, "w") as tar:
        tar.add(root / "Dockerfile", arcname="Dockerfile")
    sha = "b" * 40
    env = dict(os.environ, WSL_DISTRO_NAME="photohost", PHOTOHOST_SOURCE=str(root), PHOTOHOST_ARCHIVE=str(archive),
               PHOTOHOST_COMMIT=sha, PHOTOHOST_EXPECTED_DEPLOYED="old", PHOTOHOST_BRANCH="main",
               PHOTOHOST_DIRTY="0", PHOTOHOST_FORCE="0")
    subprocess.run(["bash", "-c", script, "_", "sync"], env=env, check=True)
    assert marker.read_text() == "old\n" and not (tmp_path / "app" / "Dockerfile").exists()
    assert (tmp_path / "releases" / sha / "Dockerfile").is_file()
    assert not (tmp_path / "releases" / sha / "legacy").exists()
    marker.write_text("another\n")
    assert subprocess.run(["bash", "-c", script, "_", "sync"], env=env).returncode != 0


@pytest.mark.skipif(os.name == "nt" or shutil.which("bash") is None, reason="requires bash")
def test_archive_logs_splits_by_log_day_and_prunes_one_container_past_the_cutoff(tmp_path):
    root = Path(__file__).resolve().parents[2]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$PHOTOHOST_TEST_LOG"\n'
        'case "$1" in\n'
        '  ps) echo 0123456789abcdef0123;;\n'
        '  inspect) echo "api 2026-11-01T10:00:00.123Z";;\n'
        '  logs) while [ $# -gt 0 ]; do [ "$1" = --since ] && s=$2; shift; done\n'
        '        case "$s" in 2026-11-10*) ;; *) echo "logged $s";; esac;;\n'
        'esac\n'
    )
    docker.chmod(0o755)
    archive = tmp_path / "archive"
    base = archive / "api" / "20261101T100000_0123456789ab"
    base.parent.mkdir(parents=True)
    legacy = base.with_name(base.name + ".log.gz")
    legacy.write_bytes(gzip.compress(b"old\n"))
    os.utime(legacy, (0, 0))
    base.with_name(base.name + ".log.gz.since").write_text("2026-11-01T11:00:00Z\n")
    log = tmp_path / "docker.log"

    def run(now):
        log.write_text("")
        env = {
            **os.environ,
            "PHOTOHOST_TEST_LOG": str(log),
            "PHOTOHOST_LOG_ARCHIVE": str(archive),
            "PHOTOHOST_LOG_ARCHIVE_NOW": now,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
        }
        subprocess.run(["bash", str(root / "deploy" / "archive-logs.sh")], env=env, check=True,
                       capture_output=True, timeout=30)
        return [line for line in log.read_text().splitlines() if line.startswith("logs ")]

    def day(name):
        return base.with_name(f"{base.name}.{name}.log.gz")

    # 2026-11-01T12:00Z: resumes from the legacy cursor and drops the legacy file by mtime.
    assert run("1793534400") == [
        "logs --timestamps --since 2026-11-01T11:00:00Z --until 2026-11-01T12:00:00Z 0123456789abcdef0123"
    ]
    assert gzip.decompress(day("20261101").read_bytes()) == b"logged 2026-11-01T11:00:00Z\n"
    assert not legacy.exists()
    # 2026-11-21T12:00Z: the same container is 20 days old; only the last 14 days are kept.
    calls = run("1795262400")
    assert calls[0].startswith("logs --timestamps --since 2026-11-07T00:00:00Z --until 2026-11-08T00:00:00Z ")
    assert calls[-1].startswith("logs --timestamps --since 2026-11-21T00:00:00Z --until 2026-11-21T12:00:00Z ")
    kept = sorted(p.name.split(".")[1] for p in base.parent.glob("*.log.gz"))
    assert kept == [f"202611{d:02d}" for d in range(7, 22) if d != 10]
    assert gzip.decompress(day("20261121").read_bytes()) == b"logged 2026-11-21T00:00:00Z\n"
    assert (base.parent / f"{base.name}.since").read_text() == "2026-11-21T12:00:00Z\n"
    assert not base.with_name(base.name + ".log.gz.since").exists()
    assert day("20261121").stat().st_mode & 0o777 == 0o600
    assert archive.stat().st_mode & 0o777 == 0o700
    assert not list(archive.glob(".chunk.*"))