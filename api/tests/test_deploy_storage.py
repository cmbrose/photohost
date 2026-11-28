import hashlib
import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
WIN = "D:\\PhotoHost\\originals"
GUID = "5f1c2a7e-9b34-4c60-8d12-0e4a7b9c3d56"
STORE = "0123456789abcdef0123456789abcdef"

pytestmark = pytest.mark.skipif(os.name == "nt" or os.getuid() != 0, reason="Linux root fixture")


def put(root, data, ext="jpg"):
    name = f"{hashlib.sha256(data).hexdigest()}.{ext}"
    path = Path(root) / name[:2] / name[2:4] / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return name

MOUNT = r"""#!/bin/bash
# mount -t drvfs WIN TARGET -o OPTIONS: the "volume" is a host directory, linked in as the mount point.
[[ ${FAKE_MOUNT_FAIL:-} != 1 ]] || exit 32
echo "$*" >> "$FAKE_STATE/mount-calls"
win=$3 target=$4
rmdir "$target"
ln -s "$FAKE_VOLUME" "$target"
printf '%s %s 9p rw,dirsync,aname=drvfs;path=%s;uid=1000 0 0\n' "${win//\\/\\134}" "$target" "$win" >> "$mounts_file"
"""
UMOUNT = r"""#!/bin/bash
[[ -L $1 ]] || exit 1
rm "$1" && mkdir "$1"
grep -vF " $1 9p " "$mounts_file" > "$mounts_file.new" || true
mv "$mounts_file.new" "$mounts_file"
"""
CHATTR = '#!/bin/bash\necho "$*" >> "$FAKE_STATE/chattr-calls"\n'
PS = r"""#!/bin/bash
[[ $* == "-e -o comm=" && ${FAIL_RUNTIME_PS:-} != 1 ]] || exit 1
printf '%s\n' "$FAKE_PROCESSES"
"""
DOCKER = f"""#!{sys.executable}
import json, os, shutil, subprocess, sys, tempfile
args = sys.argv[1:]
state = os.environ["FAKE_STATE"]
with open(state + "/docker-calls", "a") as calls:
    calls.write(json.dumps(args) + "\\n")
if os.environ.get("FAKE_DOCKER_DOWN"):
    sys.exit(1)
containers = json.load(open(state + "/containers.json")) if os.path.exists(state + "/containers.json") else {{}}
if args[:1] == ["info"]:
    sys.exit(0)
if args[:2] == ["image", "inspect"]:
    sys.exit(0)
if args[:2] == ["ps", "-q"]:
    if os.environ.get("FAIL_PS"):
        sys.exit(1)
    print("\\n".join(containers))
    sys.exit(0)
if args[:1] == ["inspect"]:
    if os.environ.get("FAIL_INSPECT"):
        sys.exit(1)
    for source, rw in containers[args[-1]]:
        print(source + "|" + ("true" if rw else "false"))
    sys.exit(0)
if args[:1] == ["run"]:
    if os.environ.get("WAIT_COPY") and "copy" in args:
        import time
        open(state + "/copy-started", "w").close()
        while not os.path.exists(state + "/release-copy"):
            time.sleep(.025)
    mounts = {{}}
    private = None
    for i, a in enumerate(args):
        if a == "-v":
            host, _, rest = args[i + 1].partition(":")
            mounts[rest.split(":")[0]] = host
        if a == "--mount":
            kind, source, dest, access = args[i + 1].split(",")
            assert kind == "type=bind" and access == "readonly" and dest == "dst=/db-view/photos.sqlite"
            assert args[args.index("--tmpfs") + 1].startswith("/db-view:")
            private = tempfile.TemporaryDirectory(dir=state)
            os.chown(private.name, 1000, 1000)
            file = private.name + "/photos.sqlite"
            shutil.copyfile(source.removeprefix("src="), file)
            os.chmod(file, 0o444)
            mounts["/db-view"] = private.name
    def translate(value):
        for dest, host in mounts.items():
            if value == dest or value.startswith(dest + "/"):
                return host + value[len(dest):]
        return value
    tool = args.index("python") + 2
    identity = dict(user=1000, group=1000, extra_groups=[]) if os.environ.get("CHECK_TOOL_UID") else {{}}
    try:
        sys.exit(subprocess.run([sys.executable, translate(args[tool - 1])] + [translate(a) for a in args[tool:]],
                                **identity).returncode)
    finally:
        if private:
            private.cleanup()
sys.exit("unexpected docker call: " + " ".join(args))
"""


class Fake:
    def __init__(self, tmp):
        self.tmp = tmp
        self.root = tmp / "srv"
        self.state = tmp / "state"
        self.volume = tmp / "volume" / "PhotoHost" / "originals"
        self.mounts = tmp / "mounts"
        self.deploy = tmp / "deploy"
        bin_dir = tmp / "bin"
        for path in (self.root / "db", self.state, self.volume, bin_dir, self.deploy, self.root / "originals"):
            path.mkdir(parents=True, exist_ok=True)
        self.mounts.write_text("")
        for name, body in (("mount", MOUNT), ("umount", UMOUNT), ("chattr", CHATTR), ("docker", DOCKER), ("ps", PS)):
            (bin_dir / name).write_text(body)
            (bin_dir / name).chmod(0o755)
        for name in ("storage.sh", "storage_migrate.py"):
            shutil.copy(DEPLOY / name, self.deploy / name)
        script = (DEPLOY / "storage-cutover.sh").read_text()
        script = script.replace("root=/srv/photohost\n", f'root="{self.root}"\n')
        script = script.replace("stage=/mnt/photohost-originals-new", f'stage="{tmp / "stage"}"')
        script = script.replace("/var/run/docker.sock", str(tmp / "docker.sock"))
        script = script.replace("--max-load 4", "--max-load 0")
        assert "/mnt/photohost-originals-new" not in script and "root=/srv/photohost\n" not in script
        (self.deploy / "storage-cutover.sh").write_text(script)
        self.env = {**os.environ, "WSL_DISTRO_NAME": "photohost", "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "FAKE_STATE": str(self.state), "FAKE_VOLUME": str(self.volume), "mounts_file": str(self.mounts),
                    "FAKE_PROCESSES": "init\nps",
                    "PHOTOHOST_MIGRATE_MAX_LOAD": "0", "PHOTOHOST_MIGRATE_MBPS": "0"}
        self.rows = []
        self.live = []

    def add_live(self, data):
        name = put(self.root / "originals", data)
        self.live.append(name)
        self.rows.append((name[:64], name[65:], len(data), "present"))
        self.write_db()
        return name

    def write_db(self, extra=()):
        path = self.root / "db" / "photos.sqlite"
        path.unlink(missing_ok=True)
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE photos (sha256 TEXT, ext TEXT, bytes INTEGER, original_state TEXT)")
        db.executemany("INSERT INTO photos VALUES (?, ?, ?, ?)", [*self.rows, *extra])
        db.commit()
        db.close()

    def containers(self, mapping):
        (self.state / "containers.json").write_text(json.dumps(mapping))

    def command(self, action, path, *args, guid=GUID, volume=None):
        token = (volume or self.volume) / ".photohost-migration-id"
        nonce = token.read_text().strip() if token.is_file() else "-"
        if action == "cutover":
            guid, = args
            args = []
        return ["bash", str(self.deploy / "storage-cutover.sh"), action, path, guid, nonce, *args]

    def run(self, *args, guid=GUID, volume=None, **env):
        return subprocess.run(self.command(*args, guid=guid, volume=volume), env={**self.env, **env},
                              capture_output=True, text=True, timeout=120)

    def ready(self):
        """A complete, fully verified and marked pre-copy of three originals."""
        for i in range(3):
            self.add_live(bytes([i]) * 200)
        assert self.run("catch-up", WIN).returncode == 0
        assert self.run("verify", WIN, "full").returncode == 0
        assert self.run("mark", WIN).returncode == 0

    @property
    def marker_id(self):
        return json.loads((self.volume / ".photohost-originals").read_text())["id"]

    def mounted_from(self):
        return [line for line in self.mounts.read_text().splitlines() if line]


@pytest.fixture
def fake(tmp_path):
    return Fake(tmp_path)


def store_ids(directory):
    return sorted(p.name for p in Path(directory).rglob("*") if p.is_file() and p.name not in
                  {".photohost-originals", ".photohost-migration-id"})


def unchanged(fake):
    root = fake.root
    assert (root / "originals").is_dir() and not (root / "originals").is_symlink()
    assert not (root / "originals.c-premigration").exists() and not (root / "storage.conf").exists()
    assert store_ids(root / "originals") == sorted(fake.live)


def test_a_complete_move_pins_the_store_and_keeps_the_distro_copy(fake):
    fake.ready()
    assert (fake.volume / ".photohost-originals").is_file()
    late = fake.add_live(b"late" * 50)
    result = fake.run("cutover", WIN, GUID)
    assert result.returncode == 0, result.stderr
    conf = (fake.root / "storage.conf").read_text()
    assert f"originals_volume_guid={GUID}\n" in conf and "originals_path=PhotoHost\\originals\n" in conf
    assert f"originals_store_id={fake.marker_id}\n" in conf
    assert oct(stat.S_IMODE((fake.root / "storage.conf").stat().st_mode)) == "0o644"
    assert (fake.root / "originals").is_symlink()  # the shim's stand-in for the drvfs mount
    assert store_ids(fake.root / "originals") == sorted(fake.live)
    assert store_ids(fake.root / "originals.c-premigration") == sorted(fake.live)
    assert (fake.root / "run" / "storage-migration" / "final.manifest").read_text().split() == [late]
    assert fake.mounted_from() and WIN in fake.mounted_from()[0]
    assert "-t drvfs D:\\PhotoHost\\originals" in (fake.state / "mount-calls").read_text()
    # A second run, or one after the move, changes nothing.
    again = fake.run("cutover", WIN, GUID)
    assert again.returncode != 0 and "already moved" in again.stderr


def test_cutover_needs_a_full_checksum_pass_and_then_one_for_every_later_catch_up(fake):
    for i in range(2):
        fake.add_live(bytes([i]) * 100)
    assert fake.run("catch-up", WIN).returncode == 0
    assert fake.run("mark", WIN).returncode != 0
    first = fake.run("cutover", WIN, GUID)
    assert first.returncode != 0 and "verify full" in first.stderr
    assert fake.run("verify", WIN, "full").returncode == 0
    assert fake.run("mark", WIN).returncode == 0
    fake.add_live(b"third" * 20)
    assert fake.run("catch-up", WIN).returncode == 0
    second = fake.run("cutover", WIN, GUID)
    assert second.returncode != 0 and "verify pending" in second.stderr
    unchanged(fake)
    assert fake.run("verify", WIN, "pending").returncode == 0
    assert fake.run("cutover", WIN, GUID).returncode == 0


def test_a_failed_full_verify_records_nothing_and_a_corrupt_copy_blocks_marking(fake):
    for i in range(2):
        fake.add_live(bytes([i]) * 100)
    assert fake.run("catch-up", WIN).returncode == 0
    victim = next(p for p in fake.volume.rglob("*.jpg"))
    victim.write_bytes(b"X" * victim.stat().st_size)
    result = fake.run("verify", WIN, "full")
    assert result.returncode != 0 and "FAILED" in result.stderr
    assert not (fake.root / "run" / "storage-migration" / "full-verified").exists()
    assert fake.run("mark", WIN).returncode != 0 and not (fake.volume / ".photohost-originals").exists()


def test_a_database_original_missing_from_the_store_stops_the_cutover_before_any_switch(fake):
    fake.ready()
    fake.write_db(extra=[("e" * 64, "jpg", 9, "present")])
    mounts = mount_count(fake)
    result = fake.run("cutover", WIN, GUID)
    assert result.returncode != 0
    unchanged(fake)
    assert mount_count(fake) == mounts and fake.mounted_from()  # only the pre-copy stage stays mounted


@pytest.mark.parametrize("mounted", ["originals", "originals/ab", "db", "db/photos.sqlite", "", "/"])
def test_a_container_that_can_write_the_originals_or_db_blocks_cutover_and_rollback(fake, mounted):
    fake.ready()
    source = "/" if mounted == "/" else str(fake.root / mounted).rstrip("/")
    fake.containers({"abcdef012345": [[source, True]]})
    result = fake.run("cutover", WIN, GUID)
    assert result.returncode != 0 and "can still write" in result.stderr
    unchanged(fake)
    # Read-only users and unrelated writers do not block.
    fake.containers({"abcdef012345": [[str(fake.root / "originals"), False], [str(fake.root / "logs"), True]]})
    assert fake.run("cutover", WIN, GUID).returncode == 0
    fake.containers({"abcdef012345": [[source, True]]})
    blocked = fake.run("rollback", WIN)
    assert blocked.returncode != 0 and "can still write" in blocked.stderr
    assert (fake.root / "storage.conf").exists() and (fake.root / "originals.c-premigration").is_dir()


def test_normal_cutover_and_rollback_refuse_to_guess_when_docker_is_down(fake):
    fake.ready()
    result = fake.run("cutover", WIN, GUID, FAKE_DOCKER_DOWN="1")
    assert result.returncode != 0 and "dockerd is not running" in result.stderr
    unchanged(fake)
    assert fake.run("cutover", WIN, GUID).returncode == 0
    result = fake.run("rollback", WIN, FAKE_DOCKER_DOWN="1")
    assert result.returncode != 0 and "dockerd is not running" in result.stderr
    assert (fake.root / "storage.conf").exists() and (fake.root / "originals.c-premigration").is_dir()


@pytest.mark.parametrize("failure", ["FAIL_PS", "FAIL_INSPECT"])
def test_writer_inspection_errors_never_mean_quiesced(fake, failure):
    fake.ready()
    fake.containers({"synthetic": [[str(fake.root / "originals"), True]]})
    result = fake.run("cutover", WIN, GUID, **{failure: "1"})
    assert result.returncode and "writer check failed" in result.stderr
    unchanged(fake)
    fake.containers({"synthetic": [[str(fake.root / "originals"), False]]})
    assert fake.run("cutover", WIN, GUID).returncode == 0
    result = fake.run("rollback", WIN, **{failure: "1"})
    assert result.returncode and "writer check failed" in result.stderr and (fake.root / "storage.conf").exists()


@pytest.mark.parametrize("change", ["guid", "folder", "replacement", "nonce", "marker"])
def test_mark_and_cutover_refuse_proof_for_a_different_destination(fake, change):
    fake.ready()
    volume, guid, win = fake.volume, GUID, WIN
    if change == "guid":
        guid = "00000000" + GUID[8:]
    elif change == "folder":
        win += "2"
        fake.mounts.write_text(fake.mounts.read_text().replace(WIN, win))
    elif change == "replacement":
        # A different directory at the same path, even with both identity files copied.
        old = volume.with_name("old")
        volume.rename(old)
        shutil.copytree(old, volume)
    elif change == "nonce":
        (volume / ".photohost-migration-id").write_text("a" * 32 + "\n")
    else:
        volume_marker(fake, store="a" * 32)
    assert fake.run("mark", win, guid=guid).returncode
    assert fake.run("cutover", win, guid).returncode
    unchanged(fake)


def test_catch_up_and_full_verification_cannot_overlap(fake):
    fake.ready()
    fake.add_live(b"after baseline")
    copy = subprocess.Popen(fake.command("catch-up", WIN), env={**fake.env, "WAIT_COPY": "1"})
    try:
        for _ in range(200):
            if (fake.state / "copy-started").exists():
                break
            time.sleep(.025)
        assert (fake.state / "copy-started").exists()
        verify = subprocess.Popen(fake.command("verify", WIN, "full"), env=fake.env)
        try:
            with pytest.raises(subprocess.TimeoutExpired):
                verify.wait(timeout=.5)
        finally:
            (fake.state / "release-copy").touch()
            verify.wait(timeout=30)
        assert verify.returncode == 0
    finally:
        (fake.state / "release-copy").touch()
        copy.wait(timeout=30)
    assert copy.returncode == 0 and fake.run("cutover", WIN, GUID).returncode == 0


def test_post_cutover_full_verify_reconciles_retained_and_new_db_backed_originals(fake):
    fake.ready()
    assert fake.run("verify", WIN, "retained").returncode
    assert fake.run("cutover", WIN, GUID).returncode == 0
    fake.add_live(b"newly ingested after cutover")
    result = fake.run("verify", WIN, "full")
    assert result.returncode == 0, result.stderr
    assert '"hashed": 4' in result.stdout and '"source_files": 3' in result.stdout
    assert "Retained-copy audit passed" in result.stdout and store_ids(fake.root / "originals.c-premigration")
    assert fake.run("verify", WIN, "retained").returncode == 0
    assert "audit passed" not in fake.run("verify", WIN, "counts").stdout
    assert fake.run("verify", WIN, "pending").returncode


@pytest.fixture
def release_umask():
    # Match copy-app.sh even when another service test set an owner-only process umask.
    previous = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(previous)


def test_uid_1000_tool_can_complete_the_locked_sequence_without_owning_the_evidence_directory(release_umask):
    with tempfile.TemporaryDirectory() as tmp:
        fake = Fake(Path(tmp))
        fake.tmp.chmod(0o755)
        fake.env["CHECK_TOOL_UID"] = "1"
        for directory in (fake.volume, fake.root / "originals"):
            os.chown(directory, 1000, 1000)
        fake.ready()
        fake.add_live(b"added during pre-copy")
        assert fake.run("catch-up", WIN).returncode == 0
        assert fake.run("verify", WIN, "pending").returncode == 0
        path = fake.root / "db" / "photos.sqlite"
        db = sqlite3.connect(path)
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.close()
        assert list(path.parent.iterdir()) == [path]
        before = path.read_bytes()
        result = fake.run("cutover", WIN, GUID)
        assert result.returncode == 0, (result.stdout, result.stderr)
        assert list(path.parent.iterdir()) == [path] and path.read_bytes() == before

        # A committed ingest still only in the WAL must be counted by the live retained audit.
        db = sqlite3.connect(path)
        try:
            name = put(fake.volume, b"live WAL")
            db.execute("INSERT INTO photos VALUES (?, 'jpg', 8, 'present')", (name[:64],))
            db.commit()
            assert path.read_bytes() == before and Path(f"{path}-wal").stat().st_size > 0
            result = fake.run("verify", WIN, "retained")
            assert result.returncode == 0 and '"database_files": 5' in result.stdout, (result.stdout, result.stderr)
        finally:
            db.close()
        before = path.read_bytes()
        result = fake.run("rollback", WIN)
        assert result.returncode == 0, (result.stdout, result.stderr)
        assert list(path.parent.iterdir()) == [path] and path.read_bytes() == before


@pytest.mark.parametrize("action", ["cutover", "rollback"])
def test_stopped_verification_never_ignores_an_existing_wal(fake, action):
    fake.ready()
    if action == "rollback":
        assert fake.run("cutover", WIN, GUID).returncode == 0
    path = fake.root / "db" / "photos.sqlite"
    db = sqlite3.connect(path)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        before = path.read_bytes()
        db.execute("INSERT INTO photos VALUES (?, 'jpg', 1, 'present')", ("a" * 64,))
        db.commit()
        assert path.read_bytes() == before and Path(f"{path}-wal").stat().st_size > 0
        result = fake.run(action, WIN, *([GUID] if action == "cutover" else []))
        assert result.returncode and '"database_missing": 1' in result.stdout
        assert (fake.root / "storage.conf").exists() == (action == "rollback")
    finally:
        db.close()


@pytest.mark.parametrize("fault", ["absent", "aliased", "mounted", "retained_missing", "retained_corrupt",
                                   "live_missing", "live_corrupt", "retained_extra", "staging", "live_orphan", "db_missing",
                                   "missing_config", "wrong_pin", "altered_inventory"])
def test_post_cutover_audit_refuses_unaccounted_content_or_invalid_retained_source(fake, fault):
    fake.ready()
    assert fake.run("cutover", WIN, GUID).returncode == 0
    keep = fake.root / "originals.c-premigration"
    if fault in {"absent", "aliased"}:
        keep.rename(fake.tmp / "saved")
        if fault == "aliased":
            keep.symlink_to(fake.volume)
    elif fault == "mounted":
        with fake.mounts.open("a") as out:
            out.write(f"device {keep} ext4 rw 0 0\n")
    elif fault in {"retained_missing", "live_missing", "retained_corrupt", "live_corrupt"}:
        victim = next((keep if fault.startswith("retained") else fake.volume).rglob("*.jpg"))
        if fault.endswith("missing"):
            victim.unlink()
        else:
            victim.write_bytes(b"X" * victim.stat().st_size)
    elif fault in {"retained_extra", "staging"}:
        directory = keep if fault == "retained_extra" else keep / ".staging"
        directory.mkdir(exist_ok=True)
        (directory / "unrecognized.bin").write_bytes(b"must not delete")
    elif fault == "live_orphan":
        put(fake.volume, b"not in database")
    elif fault == "missing_config":
        (fake.root / "storage.conf").rename(fake.tmp / "saved-config")
    elif fault == "wrong_pin":
        conf(fake)
    elif fault == "altered_inventory":
        (fake.root / "run/storage-migration/retained.names").write_text("")
    else:
        fake.write_db(extra=[("e" * 64, "jpg", 9, "present")])
    result = fake.run("verify", WIN, "full")
    assert result.returncode and "audit passed" not in result.stdout
    assert (fake.root / "storage.conf").exists() == (fault != "missing_config")


def test_a_mount_failure_after_the_switch_puts_the_distro_copy_back(fake):
    fake.ready()
    fake.add_live(b"late" * 50)
    result = fake.run("cutover", WIN, GUID, FAKE_MOUNT_FAIL="1")
    assert result.returncode != 0 and "Restoring the originals" in result.stderr
    unchanged(fake)
    assert not fake.mounted_from()


def test_rollback_reconciles_writes_made_on_the_new_store_back_to_the_distro_disk(fake):
    fake.ready()
    assert fake.run("cutover", WIN, GUID).returncode == 0
    # Sync keeps writing to the new store after the move.
    written = put(fake.volume, b"after the move" * 30)
    assert not (fake.root / "originals.c-premigration" / written[:2]).exists()
    result = fake.run("rollback", WIN)
    assert result.returncode == 0, result.stderr
    originals = fake.root / "originals"
    assert originals.is_dir() and not originals.is_symlink() and not (fake.root / "storage.conf").exists()
    assert not (fake.root / "originals.c-premigration").exists()
    assert store_ids(originals) == sorted([*fake.live, written])
    assert (fake.root / "run" / "storage-migration" / "rollback.manifest").read_text().split() == [written]
    assert (originals / ".photohost-originals").is_file()  # legacy marker, written by the shared helper
    assert store_ids(fake.volume) == sorted([*fake.live, written])
    assert not fake.mounted_from()


def test_rollback_does_not_switch_back_when_the_copied_back_files_do_not_verify(fake):
    fake.ready()
    assert fake.run("cutover", WIN, GUID).returncode == 0
    victim = next(p for p in fake.volume.rglob("*.jpg"))
    kept = fake.root / "originals.c-premigration" / victim.parent.relative_to(fake.volume) / victim.name
    kept.unlink()
    # The volume now holds a file whose bytes do not match its name, so the copy back cannot be trusted.
    victim.write_bytes(b"X" * victim.stat().st_size)
    result = fake.run("rollback", WIN)
    assert result.returncode != 0
    assert (fake.root / "storage.conf").exists() and (fake.root / "originals").is_symlink()


def interrupted_cutover(fake, originals):
    """State after a hard kill between the rename and write_conf, then a reboot (mounts are gone)."""
    fake.ready()
    (fake.tmp / "stage").unlink()
    fake.mounts.write_text("")
    (fake.root / "originals").rename(fake.root / "originals.c-premigration")
    if originals == "empty":
        (fake.root / "originals").mkdir()


@pytest.mark.parametrize("originals", ["empty", "missing"])
@pytest.mark.parametrize("docker_down", [False, True])
def test_an_interrupted_cutover_never_starts_and_rollback_restores_the_distro_copy(fake, originals, docker_down):
    interrupted_cutover(fake, originals)
    if docker_down:
        fake.env["FAKE_DOCKER_DOWN"] = "1"
    calls = fake.state / "docker-calls"
    calls.write_text("")
    started = shell(fake)
    assert started.returncode != 0 and "interrupted" in started.stderr
    assert not (fake.root / "originals" / ".photohost-originals").exists()
    assert fake.run("catch-up", WIN).returncode != 0
    result = fake.run("rollback", WIN)
    assert result.returncode == 0, result.stderr
    unchanged(fake)
    assert not fake.mounted_from()
    assert shell(fake).returncode == 0
    if docker_down:
        assert [json.loads(line) for line in calls.read_text().splitlines()] == [["info"]]


@pytest.mark.parametrize("processes", [
    "init\ndockerd", "init\ncontainerd", "init\ncontainerd-shim",
    "init\ncontainerd-shim-runc-v2", "init\nrunc", "init\ndocker-proxy",
])
def test_interrupted_rollback_refuses_an_unreachable_docker_with_runtime_processes(fake, processes):
    interrupted_cutover(fake, "empty")
    result = fake.run("rollback", WIN, FAKE_DOCKER_DOWN="1", FAKE_PROCESSES=processes)
    assert result.returncode != 0 and "runtime processes remain" in result.stderr
    assert store_ids(fake.root / "originals.c-premigration") == sorted(fake.live)
    assert not list((fake.root / "originals").iterdir())


@pytest.mark.parametrize("fault", ["scan_failure", "empty_scan", "socket", "dangling_socket"])
def test_interrupted_rollback_refuses_unknown_runtime_state(fake, fault):
    interrupted_cutover(fake, "empty")
    env = {"FAKE_DOCKER_DOWN": "1"}
    if fault == "scan_failure":
        env["FAIL_RUNTIME_PS"] = "1"
    elif fault == "empty_scan":
        env["FAKE_PROCESSES"] = ""
    elif fault == "socket":
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(fake.tmp / "docker.sock"))
    else:
        (fake.tmp / "docker.sock").symlink_to(fake.tmp / "missing.sock")
    result = fake.run("rollback", WIN, **env)
    assert result.returncode != 0 and "writer check failed" in result.stderr
    assert store_ids(fake.root / "originals.c-premigration") == sorted(fake.live)
    assert not list((fake.root / "originals").iterdir())


@pytest.mark.parametrize("failure", ["FAIL_PS", "FAIL_INSPECT", "writer"])
def test_interrupted_rollback_refuses_writers_or_inspection_failures(fake, failure):
    interrupted_cutover(fake, "empty")
    fake.containers({"synthetic": [[str(fake.root / "originals.c-premigration"), True]]})
    result = fake.run("rollback", WIN, **({} if failure == "writer" else {failure: "1"}))
    message = "can still write" if failure == "writer" else "writer check failed"
    assert result.returncode != 0 and message in result.stderr
    assert store_ids(fake.root / "originals.c-premigration") == sorted(fake.live)
    assert not list((fake.root / "originals").iterdir())


def test_rollback_of_an_interrupted_cutover_refuses_when_something_wrote_to_the_empty_directory(fake):
    interrupted_cutover(fake, "empty")
    put(fake.root / "originals", b"stray")
    assert fake.run("rollback", WIN).returncode != 0
    assert (fake.root / "originals.c-premigration").is_dir()
    assert store_ids(fake.root / "originals.c-premigration") == sorted(fake.live)


@pytest.mark.parametrize("bad", ["D:/PhotoHost", "D:\\..\\x", "D:\\.hidden", "\\\\server\\share", "D:\\a b", "D:\\"])
def test_windows_paths_are_validated_before_anything_runs(fake, bad):
    for command in (("catch-up", bad), ("verify", bad, "full"), ("mark", bad), ("cutover", bad, GUID)):
        assert fake.run(*command).returncode != 0
    assert not (fake.state / "mount-calls").exists()


def test_cutover_needs_a_lowercase_volume_guid(fake):
    fake.ready()
    assert fake.run("cutover", WIN, GUID.upper()).returncode != 0
    unchanged(fake)


# --- storage.sh: identity checks at every start -------------------------------------------------

def shell(fake, want=None, **env):
    script = ('set -euo pipefail; die() { echo "$*" >&2; exit 1; }; root=$1; source "$2"; '
              'ensure_originals_storage "$3"')
    return subprocess.run(["bash", "-c", script, "_", str(fake.root), str(fake.deploy / "storage.sh"), want or ""],
                          env={**fake.env, **env}, capture_output=True, text=True, timeout=30)


def conf(fake, text=None, mode=0o644):
    path = fake.root / "storage.conf"
    path.write_text(text if text is not None else
                    f"originals_volume_guid={GUID}\noriginals_path=PhotoHost\\originals\noriginals_store_id={STORE}\n")
    path.chmod(mode)


def volume_marker(fake, store=STORE):
    (fake.volume / ".photohost-originals").write_text(json.dumps({"store": "photohost-originals", "id": store}) + "\n")


def mount_count(fake):
    calls = fake.state / "mount-calls"
    return len(calls.read_text().splitlines()) if calls.exists() else 0


def test_without_storage_conf_the_distro_disk_is_used_and_marked_once(fake):
    shutil.rmtree(fake.root / "originals")
    assert shell(fake).returncode == 0
    marker = fake.root / "originals" / ".photohost-originals"
    first = marker.read_text()
    assert '"layout": "distro"' in first and marker.stat().st_uid == 1000
    assert shell(fake).returncode == 0 and marker.read_text() == first
    assert mount_count(fake) == 0


def test_a_vanished_distro_originals_directory_is_never_recreated_as_an_empty_marked_store(fake):
    shutil.rmtree(fake.root / "originals")
    fake.write_db()
    result = shell(fake)
    assert result.returncode != 0 and "refusing to create an empty" in result.stderr
    assert not (fake.root / "originals").exists()


def test_a_path_or_a_mount_without_storage_conf_is_refused(fake):
    assert shell(fake, WIN).returncode != 0
    fake.mounts.write_text(f"{WIN} {fake.root}/originals 9p rw,aname=drvfs;path={WIN};uid=1000 0 0\n")
    assert shell(fake).returncode != 0


def test_the_pinned_volume_is_mounted_once_and_accepted_again_without_a_path(fake):
    conf(fake)
    volume_marker(fake)
    mounted = shell(fake, WIN)
    assert mounted.returncode == 0, mounted.stderr
    assert f"store {STORE}" in mounted.stdout and mount_count(fake) == 1
    assert "+i" in (fake.state / "chattr-calls").read_text()
    # start.sh from enable-tailscale.sh, or boot after the mount: no path, nothing to remount.
    for want in (None, WIN, WIN.lower()):
        assert shell(fake, want).returncode == 0
    assert mount_count(fake) == 1


@pytest.mark.parametrize("want", ["D:\\PhotoHost", "D:\\PhotoHost\\originals\\x", "E:\\Other\\originals", "D:PhotoHost\\originals"])
def test_a_path_other_than_the_pinned_folder_is_refused_before_mounting(fake, want):
    conf(fake)
    volume_marker(fake)
    assert shell(fake, want).returncode != 0 and mount_count(fake) == 0


def test_a_replaced_or_unformatted_volume_is_refused(fake):
    conf(fake)
    result = shell(fake, WIN)
    assert result.returncode != 0 and "initialized originals store" in result.stderr
    volume_marker(fake, store="f" * 32)
    wrong = shell(fake, WIN)
    assert wrong.returncode != 0 and "not the pinned one" in wrong.stderr
    (fake.volume / ".photohost-originals").unlink()
    (fake.volume / ".photohost-originals").symlink_to(fake.tmp / "elsewhere")
    assert shell(fake, WIN).returncode != 0


def test_a_missing_drive_or_a_missing_path_never_leaves_an_unprotected_empty_directory(fake):
    conf(fake)
    volume_marker(fake)
    missing = shell(fake)
    assert missing.returncode != 0 and "is not mounted" in missing.stderr
    failed = shell(fake, WIN, FAKE_MOUNT_FAIL="1")
    assert failed.returncode != 0 and "Could not mount" in failed.stderr
    assert "+i" in (fake.state / "chattr-calls").read_text()


def test_files_under_an_unmounted_directory_are_not_hidden_by_a_mount(fake):
    conf(fake)
    volume_marker(fake)
    put(fake.root / "originals", b"x" * 10)
    result = shell(fake, WIN)
    assert result.returncode != 0 and "refusing to hide" in result.stderr and mount_count(fake) == 0


def test_a_mount_from_another_folder_is_refused(fake):
    conf(fake)
    volume_marker(fake)
    fake.mounts.write_text(f"E:\\134Other {fake.root}/originals 9p rw,aname=drvfs;path=E:\\Other;uid=1000 0 0\n")
    assert shell(fake).returncode != 0
    assert shell(fake, WIN).returncode != 0 and mount_count(fake) == 0


@pytest.mark.parametrize("text", [
    "originals_volume_guid=abcd\noriginals_path=P\noriginals_store_id=" + STORE + "\n",
    f"originals_volume_guid={GUID.upper()}\noriginals_path=P\noriginals_store_id={STORE}\n",
    f"originals_volume_guid={GUID}\noriginals_path=P\\..\\x\noriginals_store_id={STORE}\n",
    f"originals_volume_guid={GUID}\noriginals_path=P/x\noriginals_store_id={STORE}\n",
    f"originals_volume_guid={GUID}\noriginals_path=P\noriginals_store_id=short\n",
    f"originals_volume_guid={GUID}\noriginals_path=P\n",
    f"originals_volume_guid={GUID}\noriginals_path=P\noriginals_store_id={STORE}\nextra=1\n",
    f"originals_volume_guid={GUID}\noriginals_path=P\noriginals_store_id={STORE}\n$(touch pwned)\n",
])
def test_an_invalid_storage_conf_stops_the_start_and_is_never_executed(fake, text):
    conf(fake, text)
    result = shell(fake, WIN)
    assert result.returncode != 0 and mount_count(fake) == 0
    assert not (fake.root / "pwned").exists() and not Path("pwned").exists()


@pytest.mark.parametrize("how", ["group_writable", "symlink"])
def test_an_unprotected_storage_conf_is_refused(fake, how):
    conf(fake)
    path = fake.root / "storage.conf"
    if how == "group_writable":
        path.chmod(0o664)
    else:
        target = fake.tmp / "real.conf"
        path.rename(target)
        path.symlink_to(target)
    assert shell(fake, WIN).returncode != 0 and mount_count(fake) == 0
