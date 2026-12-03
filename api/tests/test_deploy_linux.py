import contextlib
import gc
import importlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="native POSIX admission/identity contracts")


@pytest.fixture
def native(monkeypatch):
    monkeypatch.syspath_prepend(str(DEPLOY))
    return importlib.import_module("linux_host")


@pytest.fixture
def host(native, tmp_path, monkeypatch):
    # Real file ownership, atomic writes and flock; synthetic mount/daemon inventory only.
    host = native.Host.__new__(native.Host)
    host.root, host.originals, host.work = (tmp_path / name for name in ("runtime", "originals", "work"))
    for path in (host.root, host.originals, host.work):
        path.mkdir(mode=0o700)
    host.state = host.root / "run" / "native"
    host.state.mkdir(parents=True, mode=0o700)
    for name in ("jobs", "compose"):
        (host.state / name).mkdir(mode=0o700)
    for name in ("mutex", "lease"):
        (host.state / name).touch(mode=0o600)
    host.database = host.root / "db" / "photos.sqlite"
    host.database.parent.mkdir()
    host.database.write_bytes(b"selected fixture snapshot")
    (host.root / "deploy.lock").touch(mode=0o644)
    (host.work / ".photohost-work-root").write_text("private work fixture\n")
    host.config = {
        "schema": "photohost-linux-host/1", "host_id": "a" * 32, "store_id": "b" * 32,
        "work_marker_sha256": native.file_hash(host.work / ".photohost-work-root"),
        "engine_id": "fixture-engine", "selinux": False, "selinux_level": "", "agents": "paused",
        **{name: {"path": str(path), "mount": {"target": str(path), "uuid": f"fixture-{name}",
                                              "fstype": "ext4", "fsroot": "/"}}
           for name, path in (("runtime", host.root), ("originals", host.originals), ("work", host.work))}
    }
    host.path = host.root / "host.json"
    native.atomic_json(host.path, host.config)
    host.config_hash = native.file_hash(host.path)
    (host.originals / ".photohost-originals").write_text(json.dumps({"store": "photohost-originals", "id": "b" * 32}))
    info = host.database.stat()
    native.atomic_json(host.state / "adoption.json", {
        "host_id": "a" * 32, "phase": "ready", "database_identity": [info.st_dev, info.st_ino]})
    native.atomic_json(host.state / "desired.json", {"host_id": "a" * 32, "services": {}, "activation": None})
    native.atomic_json(host.state / "window.json", {
        "host_id": "a" * 32, "state": "OPEN", "id": None, "release": None, "history": []})
    host.run = native.command
    monkeypatch.setattr(host, "mounts", lambda: None)
    monkeypatch.setattr(host, "check_mount", lambda name: None)
    def operation_inventory(*args, **kwargs):
        assert args[:2] == ("ps", "-aq")
        return SimpleNamespace(stdout="", returncode=0)
    monkeypatch.setattr(host, "docker", operation_inventory)
    return host


def test_native_entrypoint_refuses_wsl_and_non_root(native, monkeypatch):
    monkeypatch.setattr(native.platform, "system", lambda: "Linux")
    monkeypatch.setattr(native.platform, "release", lambda: "6.6-microsoft-standard-WSL2")
    with pytest.raises(native.Refused, match="not Windows/WSL"):
        native.native_only()
    monkeypatch.setattr(native.platform, "release", lambda: "6.12-fixture")
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    with pytest.raises(native.Refused, match="as root"):
        native.native_only()


@pytest.mark.parametrize("damage", ["missing-db", "replaced-db", "wrong-marker", "partial", "alias"])
def test_storage_damage_cannot_admit_an_app_start(host, native, damage):
    if damage == "missing-db":
        host.database.unlink()
    elif damage == "replaced-db":
        replacement = host.database.with_suffix(".replacement")
        replacement.write_bytes(host.database.read_bytes())
        replacement.replace(host.database)
    elif damage == "wrong-marker":
        (host.originals / ".photohost-originals").write_text('{"store":"photohost-originals","id":"wrong"}')
    elif damage == "partial":
        value = native.read_json(host.state / "adoption.json")
        value["phase"] = "rehydrating"
        native.atomic_json(host.state / "adoption.json", value)
    else:
        original = host.database.with_suffix(".saved")
        host.database.rename(original)
        host.database.symlink_to(original)
    with pytest.raises((native.Refused, FileNotFoundError)):
        with host.admit("start"):
            pytest.fail("A damaged/partial store admitted a start")
    assert not list((host.state / "jobs").iterdir())


def test_flock_survives_pin_reread_and_is_held_through_final_receipt(host, native, monkeypatch):
    with host.admit("stage", ready=False) as job:
        for key, value in job.environment().items():
            if key.startswith("PHOTOHOST_NATIVE_"):
                monkeypatch.setenv(key, value)
        assert host.inherited_job()["id"] == job.record["id"]
        native.read_json(host.path)
        with pytest.raises(native.Refused, match="live operation"):
            with native.locked(host.state / "lease", blocking=False):
                pytest.fail("The shared lease was lost on a second file read")
        assert len(host.outstanding()) == 1
        job.finish()
        with pytest.raises(native.Refused, match="live operation"):
            with native.locked(host.state / "lease", blocking=False):
                pytest.fail("The lease was released before leaving the receipt scope")
    with native.locked(host.state / "lease", blocking=False):
        assert host.outstanding() == []


def test_native_job_really_inherits_its_flock_in_a_child_process(host):
    with host.admit("stage") as job:
        result = job.run([sys.executable, "-c", (
            "import fcntl, os, pathlib\n"
            "fd = int(os.environ['PHOTOHOST_NATIVE_LEASE_FD'])\n"
            "assert fd >= 20 and 'FLOCK' in pathlib.Path(f'/proc/self/fdinfo/{fd}').read_text()\n"
            "print('inherited lease remains locked')\n")])
        assert result.stdout == "inherited lease remains locked\n"
        job.finish()


@pytest.fixture
def adoption(host, native, monkeypatch):
    module = importlib.import_module("linux")
    shutil.rmtree(host.state)
    host.database.unlink()
    db = sqlite3.connect(host.database)
    db.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY)")
    db.execute("INSERT INTO schema_migrations VALUES(1)")
    db.commit()
    db.close()
    for name in ("models", "secrets"):
        (host.root / name).mkdir()
    (host.root / "models" / "fixture-model").write_bytes(b"preserved model")
    for name in ("token_cache.json", "account_id"):
        (host.root / "secrets" / name).write_text("private fixture")
    env = host.root / ".env"
    env.write_text("PHOTOHOST_PORT=80\n", encoding="ascii")
    env.chmod(0o600)
    records = host.work / "release-coordination"
    (records / "maintenance").mkdir(parents=True)
    enrollment = {"schema": "photohost-window-pin/1", "id": "c" * 32}
    windows = {"schema": "photohost-windows/1", "enrollment": "c" * 32, "windows": [{"phase": "finished"}]}
    (records / "maintenance-enrollment.json").write_text(json.dumps(enrollment))
    (records / "maintenance" / "windows.json").write_text(json.dumps(windows))
    monkeypatch.setattr(host, "daemon", lambda: None)
    monkeypatch.setattr(module, "resolve", lambda *args: "d" * 40)
    monkeypatch.setattr(module, "ancestor", lambda *args: True)
    monkeypatch.setattr(module, "git", lambda *args: "contracts/migrations/001_initial.sql")
    monkeypatch.setattr(module, "known_versions", lambda *args: {1})
    args = SimpleNamespace(source_commit="d" * 40, snapshot_sha256=native.file_hash(host.database),
                           old_producers_stopped=True)
    return module, args, records


@pytest.mark.parametrize("journal_mode", ["DELETE", "WAL"])
def test_adoption_pins_the_selected_database_and_does_not_claim_native_serving(host, native, adoption, journal_mode):
    module, args, _ = adoption
    with contextlib.closing(sqlite3.connect(host.database)) as db:
        db.execute(f"PRAGMA journal_mode={journal_mode}")
    args.snapshot_sha256 = native.file_hash(host.database)
    before = host.database.read_bytes()
    result = module.adopt(host, args)
    assert result["phase"] == "rehydrating"
    assert result["snapshot_sha256"] == args.snapshot_sha256
    assert host.database.read_bytes() == before
    assert not any(Path(str(host.database) + suffix).exists() for suffix in ("-wal", "-shm"))
    assert host.ledger()["activation"] is None
    assert "origin=migration-not-yet-serving" in (host.root / "deployed-commit").read_text()
    with pytest.raises(native.Refused, match="still being restored"):
        host.guard()
    assert module.adopt(host, args) == result
    args.snapshot_sha256 = "f" * 64
    with pytest.raises(native.Refused, match="Another snapshot"):
        module.adopt(host, args)


def test_schema_read_leaves_wal_sidecars_usable_by_application_user(native, tmp_path):
    database = tmp_path / "photos.sqlite"
    with contextlib.closing(sqlite3.connect(database)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO schema_migrations VALUES(1)")
        db.commit()
    before = database.read_bytes()
    assert before[18:20] == b"\x02\x02"
    os.chown(tmp_path, 1000, 1000)
    os.chown(database, 1000, 1000)
    database.chmod(0o600)
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        assert native.schema_versions(database) == {1}
        assert database.read_bytes() == before
        for suffix in ("-wal", "-shm"):
            sidecar = database.with_name(database.name + suffix)
            assert not sidecar.exists() or sidecar.stat().st_uid == 1000
        workload = """
import os, sqlite3, sys
os.chroot(sys.argv[1])
os.chdir("/")
os.setgroups([])
os.setgid(1000)
os.setuid(1000)
db = sqlite3.connect("/photos.sqlite")
db.execute("INSERT INTO schema_migrations VALUES(2)")
db.commit()
db.close()
"""
        result = subprocess.run([sys.executable, "-I", "-B", "-c", workload, str(tmp_path)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    finally:
        if was_enabled:
            gc.enable()
        gc.collect()


def test_schema_read_includes_committed_wal_frames(native, tmp_path):
    database = tmp_path / "photos.sqlite"
    with contextlib.closing(sqlite3.connect(database)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY)")
        writer.execute("INSERT INTO schema_migrations VALUES(1)")
        writer.commit()
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.execute("INSERT INTO schema_migrations VALUES(2)")
        writer.commit()
        assert database.with_name("photos.sqlite-wal").stat().st_size
        assert native.schema_versions(database) == {1, 2}
        with pytest.raises(native.Refused, match="closed snapshot"):
            native.schema_versions(database, snapshot=True)


@pytest.mark.parametrize("damage", ["snapshot", "schema", "legacy-job", "legacy-window", "producers"])
def test_adoption_refuses_unmatched_snapshot_schema_or_old_obligations_before_writes(
        host, native, adoption, monkeypatch, damage):
    module, args, records = adoption
    before = host.database.read_bytes()
    if damage == "snapshot":
        args.snapshot_sha256 = "f" * 64
    elif damage == "schema":
        monkeypatch.setattr(module, "known_versions", lambda *args: {1, 2})
    elif damage == "legacy-job":
        (records / "maintenance" / "job-outstanding.json").write_text("{}")
    elif damage == "legacy-window":
        windows = records / "maintenance" / "windows.json"
        value = json.loads(windows.read_text())
        value["windows"][0]["phase"] = "held"
        windows.write_text(json.dumps(value))
    else:
        args.old_producers_stopped = False
    with pytest.raises(native.Refused):
        module.adopt(host, args)
    assert host.database.read_bytes() == before
    assert not host.state.exists()


@pytest.mark.parametrize("journal_mode", ["DELETE", "WAL"])
def test_interrupted_adoption_can_resume_only_the_same_snapshot(host, native, adoption, monkeypatch, journal_mode):
    module, args, _ = adoption
    with contextlib.closing(sqlite3.connect(host.database)) as db:
        db.execute(f"PRAGMA journal_mode={journal_mode}")
    args.snapshot_sha256 = native.file_hash(host.database)
    real_write = module.atomic_json
    def interrupt_receipt(path, value):
        if path.name == "adoption.json":
            raise OSError("fixture interruption before final receipt")
        real_write(path, value)
    monkeypatch.setattr(module, "atomic_json", interrupt_receipt)
    with pytest.raises(OSError, match="fixture interruption"):
        module.adopt(host, args)
    assert (host.state / "adopting.json").is_file()
    assert not (host.state / "adoption.json").exists()
    monkeypatch.setattr(module, "atomic_json", real_write)
    assert module.adopt(host, args)["phase"] == "rehydrating"
    assert not (host.state / "adopting.json").exists()


def test_lost_job_blocks_further_launches_even_after_its_lease_closes(host, native):
    with pytest.raises(RuntimeError, match="lost receipt"):
        with host.admit("verify"):
            raise RuntimeError("lost receipt")
    assert host.outstanding()[0]["state"] == "uncertain"
    with native.locked(host.state / "lease", blocking=False):
        pass
    with pytest.raises(native.Refused, match="reconciliation"):
        with host.admit("verify"):
            pytest.fail("A stale PID was incorrectly treated as completion")


def test_hold_blocks_new_admission_and_exact_release_controls_maintenance(host, native):
    state = host.window()
    state.update(state="HOLD", id="c" * 32, release="d" * 40)
    native.atomic_json(host.state / "window.json", state)
    with pytest.raises(native.Refused, match="HOLD"):
        with host.admit("stage"):
            pytest.fail("HOLD admitted ordinary work")
    with pytest.raises(native.Refused, match="exact held window"):
        with host.admit("start", window_id="c" * 32, release="e" * 40):
            pytest.fail("Wrong release admitted")
    with host.admit("start", window_id="c" * 32, release="d" * 40) as job:
        job.finish()


def test_inherited_job_rejects_replaced_config_and_a_closed_lease(host, native, monkeypatch):
    with host.admit("start") as job:
        for key, value in job.environment().items():
            if key.startswith("PHOTOHOST_NATIVE_"):
                monkeypatch.setenv(key, value)
        monkeypatch.setenv("PHOTOHOST_NATIVE_LEASE_FD", "2")
        with pytest.raises(native.Refused, match="inherited native lease"):
            host.inherited_job()
        monkeypatch.setenv("PHOTOHOST_NATIVE_LEASE_FD", str(job.lease))
        job.record["config_hash"] = "f" * 64
        native.atomic_json(host.state / "jobs" / f"{job.record['id']}.json", job.record)
        with pytest.raises(native.Refused, match="Changed"):
            host.inherited_job()
        job.finish("failed")


def test_daemon_check_does_not_socket_activate_shared_docker(host, native):
    called = []

    def run(args, **kwargs):
        called.append(args)
        return SimpleNamespace(returncode=3, stdout="", stderr="")

    host.run = run
    with pytest.raises(native.Refused, match="never starts/socket-activates"):
        native.Host.docker(host, "ps")
    assert called == [["systemctl", "is-active", "--quiet", "docker.service"]]


@pytest.mark.parametrize("field,value", [("uuid", "wrong-device"), ("fsroot", "/snapshot"),
                                        ("target", "/late-mount"), ("fstype", "autofs")])
def test_mount_guard_rejects_wrong_volume_or_btrfs_snapshot_before_effects(host, native, monkeypatch, field, value):
    def run(args, **kwargs):
        assert args[0] == "findmnt"
        info = {**host.config["runtime"]["mount"], "options": "rw"}
        info[field] = value
        return SimpleNamespace(stdout=json.dumps({"filesystems": [info]}), returncode=0)

    host.run = run
    monkeypatch.setattr(native, "protected_parents", lambda path: None)
    with pytest.raises(native.Refused, match="filesystem"):
        native.Host.check_mount(host, "runtime")


def test_failed_storage_guard_drains_recorded_containers_and_keeps_resume_intent(host, native, monkeypatch):
    module = importlib.import_module("linux")
    container = {"Id": "c" * 64, "Image": "sha256:" + "d" * 64, "State": {"Running": True},
                 "Config": {"Labels": {"com.docker.compose.project": "photohost",
                                       "com.docker.compose.service": "sync", "io.photohost.native-host": "a" * 32}},
                 "HostConfig": {"RestartPolicy": {"Name": "no"}},
                 "Mounts": [{"Type": "bind", "Source": str(host.root / "db"),
                             "Destination": "/srv/photohost/db", "RW": True}]}
    ledger = host.ledger()
    ledger["services"]["sync"] = {"running": True, "container": host.validate_container(container, "sync")}
    native.atomic_json(host.state / "desired.json", ledger)
    monkeypatch.setattr(host, "inspect_service", lambda service: container if service == "sync" else None)
    def missing():
        raise native.Refused("Originals/work filesystem is unavailable")
    monkeypatch.setattr(host, "mounts", missing)
    calls = []
    def docker(*args, **kwargs):
        calls.append(args)
        assert args == ("stop", "--time", "-1", container["Id"])
        container["State"]["Running"] = False
        return SimpleNamespace(stdout="", returncode=0)
    monkeypatch.setattr(host, "docker", docker)
    with pytest.raises(native.Refused, match="gracefully drained"):
        module.resume(host)
    assert len(calls) == 1
    assert host.ledger() == ledger
    assert not host.outstanding()
    stopped = module.stop(host, SimpleNamespace(window=None, release=None, keep_ingress=False), shutdown=True)
    assert stopped["desired_state_preserved"]
    assert host.ledger() == ledger


def test_completion_receipt_cannot_hide_a_remaining_operation_container(host, native, monkeypatch):
    monkeypatch.setattr(host, "docker", lambda *args, **kwargs: SimpleNamespace(stdout="container-id\n"))
    with pytest.raises(native.Refused, match="container remains"):
        with host.admit("verify") as job:
            job.finish()
    assert host.outstanding()[0]["state"] == "uncertain"


@pytest.mark.parametrize("wanted", [True, False, "false", 1, None])
def test_resume_uses_persisted_intent_not_docker_exit_status(host, native, monkeypatch, wanted):
    module = importlib.import_module("linux")
    commit = "d" * 40
    (host.root / "deployed-commit").write_text(commit + "\n")
    container = {"Id": "c" * 64, "Image": "sha256:" + "d" * 64,
                 "State": {"Running": False, "ExitCode": 0, "Restarting": False},
                 "Config": {"Labels": {"com.docker.compose.project": "photohost",
                                       "com.docker.compose.service": "sync", "io.photohost.native-host": "a" * 32}},
                 "HostConfig": {"RestartPolicy": {"Name": "no"}},
                 "Mounts": [{"Type": "bind", "Source": str(host.root / "db"),
                             "Destination": "/srv/photohost/db", "RW": True}]}
    ledger = host.ledger()
    ledger.update(active_slot="api", activation={"commit": commit})
    ledger["services"]["sync"] = {"running": wanted, "container": host.validate_container(container, "sync")}
    native.atomic_json(host.state / "desired.json", ledger)
    monkeypatch.setattr(host, "inspect_service", lambda service: container if service == "sync" else None)
    monkeypatch.setattr(module, "schema_versions", lambda *args, **kwargs: {1})
    monkeypatch.setattr(module, "known_versions", lambda *args: {1})
    calls = []
    def docker(*args, **kwargs):
        calls.append(args)
        if args[0] == "start":
            assert args == ("start", container["Id"])
            container["State"]["Running"] = True
        else:
            assert args == ("image", "inspect", container["Image"])
        return SimpleNamespace(stdout="", returncode=0)
    monkeypatch.setattr(host, "docker", docker)
    if type(wanted) is not bool:
        with pytest.raises(native.Refused, match="service intent"):
            module.resume(host)
        assert not calls and not container["State"]["Running"]
        assert host.outstanding()[0]["state"] == "uncertain"
        return
    result = module.resume(host)
    assert result["intended_services"] == (["sync"] if wanted else [])
    assert container["State"]["Running"] is wanted
    assert sum(args[0] == "start" for args in calls) == int(wanted)
    assert host.ledger() == ledger


def test_sealing_refuses_retained_extras_and_requires_preview_preparation(host, native, monkeypatch):
    module = importlib.import_module("linux")
    storage = importlib.import_module("storage_migrate")
    (host.root / "run" / "schema.lock").touch(mode=0o600)
    monkeypatch.setattr(host, "inspect_service", lambda service: None)
    receipt = native.read_json(host.state / "adoption.json")
    receipt["phase"] = "rehydrating"
    native.atomic_json(host.state / "adoption.json", receipt)
    with pytest.raises(native.Refused, match="prepare-previews"):
        module.seal(host, SimpleNamespace(ack_unrecoverable=None))
    job = host.outstanding()[0]
    job["state"] = "reconciled"
    native.atomic_json(host.state / "jobs" / f"{job['id']}.json", job)
    receipt["previews"] = {"missing_previews": 1, "thumbnail_rows_requeued": 1}
    native.atomic_json(host.state / "adoption.json", receipt)
    monkeypatch.setattr(storage, "verify", lambda *args, **kwargs: {"ok": True, "extra_vs_database": 1})
    with pytest.raises(native.Refused, match="absent from the selected snapshot"):
        module.seal(host, SimpleNamespace(ack_unrecoverable=None))
    assert native.read_json(host.state / "adoption.json")["phase"] == "rehydrating"


def test_sealing_wal_store_requires_exact_unavailable_ack_without_blocking_app_uid(host, native, monkeypatch):
    module = importlib.import_module("linux")
    (host.root / "run" / "schema.lock").touch(mode=0o600)
    monkeypatch.setattr(host, "inspect_service", lambda service: None)
    host.database.unlink()
    with contextlib.closing(sqlite3.connect(host.database)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE photos(sha256 TEXT, ext TEXT, bytes INTEGER, original_state TEXT)")
        db.executemany("INSERT INTO photos VALUES(?, 'jpg', 5, ?)", [
            ("a" * 64, "present"), ("b" * 64, "unrecoverable"), ("c" * 64, "unrecoverable")])
        db.commit()
    target = host.originals / "aa" / "aa" / ("a" * 64 + ".jpg")
    target.parent.mkdir(parents=True)
    target.write_bytes(b"photo")
    os.chown(host.database.parent, 1000, 1000)
    os.chown(host.database, 1000, 1000)
    host.database.chmod(0o600)
    info = host.database.stat()
    receipt = native.read_json(host.state / "adoption.json")
    receipt.update(phase="rehydrating", database_identity=[info.st_dev, info.st_ino],
                   previews={"missing_previews": 1, "thumbnail_rows_requeued": 1})
    native.atomic_json(host.state / "adoption.json", receipt)
    before = host.database.read_bytes()
    for ack in (None, 1):
        with pytest.raises(native.Refused, match="2 originals are unavailable"):
            module.seal(host, SimpleNamespace(ack_unrecoverable=ack))
        assert native.read_json(host.state / "adoption.json")["phase"] == "rehydrating"
        job = host.outstanding()[0]
        job["state"] = "reconciled"
        native.atomic_json(host.state / "jobs" / f"{job['id']}.json", job)
    result = module.seal(host, SimpleNamespace(ack_unrecoverable=2))
    assert result["phase"] == "ready" and result["unrecoverable"] == 2
    assert host.database.read_bytes() == before
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(host.database) + suffix)
        assert not sidecar.exists() or sidecar.stat().st_uid == 1000
    assert host.guard()["phase"] == "ready"
    assert not host.outstanding()


def test_native_compose_eliminates_defaults_but_preserves_windows_input(native):
    original = {"name": "photohost", "services": {
        name: {"restart": "unless-stopped", "volumes": [
            {"type": "bind", "source": "/srv/photohost/db", "target": "/srv/photohost/db",
             "bind": {"create_host_path": True}}]} for name in native.SERVICES}}
    original["services"]["sync"]["volumes"].append(
        {"type": "bind", "source": "/srv/photohost/originals", "target": "/srv/photohost/originals"})
    config = {"runtime": {"path": "/var/srv/photohost"}, "originals": {"path": "/var/mnt/library/originals"},
              "host_id": "a" * 32, "store_id": "b" * 32, "selinux_level": ""}
    result = native.native_compose(original, config)
    assert original["services"]["api"]["restart"] == "unless-stopped"
    assert all(item["restart"] == "no" for item in result["services"].values())
    assert all(volume["bind"] == {"create_host_path": False, "selinux": "z"}
               for service in result["services"].values() for volume in service["volumes"])
    assert result["services"]["sync"]["volumes"][1]["source"] == "/var/mnt/library/originals"
    original["services"]["api"]["volumes"][0]["source"] = "/srv/photohost/wrong-database"
    with pytest.raises(native.Refused, match="data source"):
        native.native_compose(original, config)


def test_resume_identity_refuses_changed_container_policy_and_binds(host, native):
    container = {"Id": "c" * 64, "Image": "sha256:" + "d" * 64,
                 "Config": {"Labels": {"com.docker.compose.project": "photohost",
                                       "com.docker.compose.service": "sync", "io.photohost.native-host": "a" * 32}},
                 "HostConfig": {"RestartPolicy": {"Name": "no"}},
                 "Mounts": [{"Type": "bind", "Source": str(host.root / "db"),
                             "Destination": "/srv/photohost/db", "RW": True}]}
    expected = host.validate_container(container, "sync")
    container["HostConfig"]["RestartPolicy"]["Name"] = "unless-stopped"
    with pytest.raises(native.Refused, match="daemon-autostart"):
        host.validate_container(container, "sync", expected=expected)
    container["HostConfig"]["RestartPolicy"]["Name"] = "no"
    container["Mounts"][0]["Source"] = str(host.root / "other-db")
    with pytest.raises(native.Refused, match="identity changed"):
        host.validate_container(container, "sync", expected=expected)
    with pytest.raises(native.Refused, match="actual binds"):
        host.validate_container(container, "sync", rendered={"services": {"sync": {"volumes": [{
            "source": str(host.root / "db"), "target": "/srv/photohost/db"}]}}})


def test_native_key_changes_only_suites_that_consume_changed_input(monkeypatch):
    monkeypatch.syspath_prepend(str(DEPLOY))
    module = importlib.import_module("verify_inputs")
    config = module.configuration()
    images = {suite["Image"]: "sha256:" + "1" * 64 for suite in config["suites"].values()}
    images[config["suites"]["python"]["CompilerImage"]] = "sha256:" + "2" * 64
    entries = {"deploy/linux.py": "a", "sync/service.py": "a", "api/changelog.json": "a",
               "README.md": "a", "deploy/verify-suites.json": "a"}

    def keys(changes):
        listing = "\n".join(f"100644 blob {value * 40}\t{path}" for path, value in sorted({**entries, **changes}.items()))
        return module.suite_keys(listing, images)

    baseline = keys({})
    assert keys({"README.md": "b"}) == baseline
    assert keys({"api/changelog.json": "b"})["python"] == baseline["python"]
    assert keys({"api/changelog.json": "b"})["changelog"] != baseline["changelog"]
    assert keys({"sync/service.py": "b"})["python"] != baseline["python"]
    assert keys({"sync/service.py": "b"})["browser"] == baseline["browser"]
    assert all(keys({"deploy/linux.py": "b"})[name] != baseline[name] for name in baseline)


def test_linux_evidence_requires_explicit_pinned_root_context(monkeypatch):
    monkeypatch.syspath_prepend(str(DEPLOY))
    release = importlib.import_module("release_record")
    path = "/var/mnt/photohost/work/native-evidence/result.json"
    with pytest.raises(release.Refused, match="evidence"):
        release.evidence(path)
    assert release.evidence(path, "/var/mnt/photohost/work") == path
    for bad in ("/var/mnt/other/work/result.json", "/var/mnt/photohost/work/../elsewhere",
                "/var/mnt/photohost/work-extra/result.json"):
        with pytest.raises(release.Refused, match="evidence"):
            release.evidence(bad, "/var/mnt/photohost/work")
    assert release.evidence(r"D:\PhotoHost\work\prior\result.json") == r"D:\PhotoHost\work\prior\result.json"


def test_expected_originals_identity_is_opt_in_and_refuses_wrong_or_corrupt_marker(tmp_path, monkeypatch):
    from contracts.store import StorageUnavailable, require_originals_marker
    originals = tmp_path / "originals"
    originals.mkdir()
    marker = originals / ".photohost-originals"
    marker.write_text("legacy marker")
    monkeypatch.setenv("PHOTOHOST_REQUIRE_ORIGINALS_MARKER", "1")
    monkeypatch.delenv("PHOTOHOST_EXPECTED_ORIGINALS_ID", raising=False)
    require_originals_marker(tmp_path)
    monkeypatch.setenv("PHOTOHOST_EXPECTED_ORIGINALS_ID", "a" * 32)
    for value in ("not json", "[]", json.dumps({"store": "photohost-originals", "id": "b" * 32})):
        marker.write_text(value)
        with pytest.raises(StorageUnavailable, match="identity"):
            require_originals_marker(tmp_path)
    marker.write_text(json.dumps({"store": "photohost-originals", "id": "a" * 32}))
    require_originals_marker(tmp_path)
