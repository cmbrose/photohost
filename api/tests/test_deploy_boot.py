import fcntl
import hashlib
import os
import re
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import termios
import time
from pathlib import Path

import pytest
from test_schema_preflight import checker

pytestmark = pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None or os.getuid() != 0,
    reason="requires bash and a root-owned Linux fixture",
)

ROOT = Path(__file__).resolve().parents[2]
SHA = "a" * 40

FAKE_DOCKER = r'''
import hashlib
import os
import sys
from pathlib import Path

fake = Path(os.environ["FAKE"])
state = fake / "state"
args = sys.argv[1:]
note = " ".join(args)
if args[:1] == ["compose"]:
    note += " [tag=%s release=%s]" % (os.environ.get("PHOTOHOST_IMAGE_TAG"), os.environ.get("PHOTOHOST_RELEASE"))
with (fake / "calls").open("a") as calls:
    calls.write(note + "\n")


def cid(svc):
    return hashlib.sha256(svc.encode()).hexdigest()


def service(container):
    return next((p.name for p in state.iterdir() if cid(p.name) == container), None)


verb = args[0]
if verb == "info":
    sys.exit(0 if (fake / "dockerd-up").exists() else 1)
if verb == "ps":
    if "{{.Names}}: {{.Status}}" in args:
        for path in sorted(state.iterdir()):
            print("photohost-%s-1: %s" % (path.name, path.read_text().split("|")[0]))
        sys.exit(0)
    svc = next(a.rsplit("=", 1)[1] for a in args if a.startswith("label=com.docker.compose.service="))
    if (state / svc).exists():
        print(cid(svc))
        if (fake / "duplicate" / svc).exists():
            print("f" * 64)
    sys.exit(0)
if verb == "inspect":
    svc = service(args[-1])
    if svc is None:
        sys.exit(1)
    print((state / svc).read_text())
    sys.exit(0)
if verb == "start":
    svc = service(args[-1])
    if svc is None or (fake / "start-fails" / svc).exists():
        sys.exit(1)
    (state / svc).write_text("running|")
    sys.exit(0)
if verb == "port":
    print("0.0.0.0:80")
    print("[::]:80")
    sys.exit(0)
if verb == "image":
    sys.exit(1 if (fake / "image-missing").exists() else 0)
if verb == "exec":
    if not (fake / "tailnet-ok").exists():
        sys.exit(1)
    if "status" in args:
        print('{"BackendState": "Running"}')
    else:
        print("x-photohost-release: " + (fake / "served-release").read_text())
        print()
        print('{"status":"ok"}')
    sys.exit(0)
if verb == "compose":
    if "run" not in args or args[-1] != "--check":
        sys.exit(98)
    schema = fake / "schema-exit"
    sys.exit(int(schema.read_text()) if schema.exists() else 0)
sys.exit(97)
'''

FAKE_DOCKERD = r'''
import os
import signal
import sys
import time
from pathlib import Path

fake = Path(os.environ["FAKE"])
args = sys.argv[1:]
pidfile = Path(args[args.index("--pidfile") + 1])
with (fake / "dockerd-calls").open("a") as calls:
    calls.write("%s pidfile_existed=%s\n" % (" ".join(args), pidfile.exists()))


# Like the real dockerd, handle SIGHUP (a configuration reload) instead of dying or ignoring it.
def note(signum, frame):
    with (fake / "dockerd-signals").open("a") as seen:
        seen.write(signal.Signals(signum).name + "\n")


signal.signal(signal.SIGHUP, note)
signal.signal(signal.SIGUSR1, note)
(fake / "dockerd-session").write_text("%d %d %d" % (os.getpid(), os.getsid(0), os.getpgrp()))
pidfile.write_text(str(os.getpid()))
(fake / "dockerd.pid").write_text(str(os.getpid()))
(fake / "dockerd-up").touch()
deadline = time.time() + 20
while time.time() < deadline:
    time.sleep(0.2)
'''

FAKE_CURL = r'''
import os
import sys
from pathlib import Path

fake = Path(os.environ["FAKE"])
url = next(a for a in sys.argv[1:] if a.startswith("http"))
web = fake / "state" / "web"
if not web.exists() or not web.read_text().startswith("running"):
    sys.exit(7)
if url.endswith("/photos"):
    print('<div id="app"><script src="/photos/assets/app.js"></script>')
elif "/photos/assets/" in url:
    pass
elif url.endswith("/photos/api/health"):
    print('{"status":"ok"}')
elif url.endswith("/photos/api/ready"):
    print("HTTP/1.1 200 OK")
    print("x-photohost-release: " + (fake / "served-release").read_text())
    print()
    print('{"status":"ok"}')
else:
    sys.exit(22)
'''

FAKE_SCHEMA_CHECK = r'''
import os
import sys
from pathlib import Path

fake = Path(os.environ["FAKE"])
with (fake / "preflight-calls").open("a") as calls:
    calls.write(" ".join(sys.argv[1:]) + "\n")
code = fake / "native-schema-exit"
sys.exit(int(code.read_text()) if code.exists() else 0)
'''

STORAGE_STUB = """\
ensure_originals_storage() {
    local up=no
    if [[ -e $FAKE/dockerd-up ]]; then up=yes; fi
    printf '[%s] dockerd-up=%s\\n' "$1" "$up" >> "$FAKE/storage-calls"
    if [[ -e $FAKE/storage-fails ]]; then die "originals storage does not match"; fi
}
"""


def cid(svc):
    return hashlib.sha256(svc.encode()).hexdigest()


class Host:
    """A fake /srv/photohost with stub docker, dockerd and curl, driven through the real boot.sh."""

    def __init__(self, base):
        self.srv, self.fake, self.bin = base / "srv", base / "fake", base / "bin"
        routing = self.srv / "run" / "routing"
        for path in (self.srv / "logs", self.srv / "run" / "docker", routing / "api", routing / "api-green",
                     self.fake / "state", self.bin):
            path.mkdir(parents=True)
        self.srv.chmod(0o755)
        self.release = self.srv / "releases" / SHA / "deploy"
        self.release.mkdir(parents=True)
        for name in ("canonical-env.sh", "handover.sh", "schema-preflight.sh"):
            shutil.copy(ROOT / "deploy" / name, self.release / name)
        script = (ROOT / "deploy" / "boot.sh").read_text()
        assert script.count("root=/srv/photohost") == 1
        (self.release / "boot.sh").write_text(script.replace("root=/srv/photohost", f'root="{self.srv}"'))
        (self.srv / ".env").write_text("PHOTOHOST_PORT=80\n")
        (self.srv / ".env").chmod(0o600)
        (routing / "active").symlink_to("api")
        (self.srv / "deployed-commit").symlink_to("run/routing/active/marker")
        self.set_marker(SHA)
        (self.fake / "served-release").write_text(SHA)
        (self.fake / "dockerd-up").touch()
        for svc in ("web", "sync", "api", "worker", "health-watch"):
            self.set(svc)
        self.set("api-green", "exited")
        for name, body in (("docker", FAKE_DOCKER), ("dockerd", FAKE_DOCKERD), ("curl", FAKE_CURL)):
            stub = self.bin / name
            stub.write_text(f"#!{sys.executable}\n{body}")
            stub.chmod(0o755)
        self.checker = self.srv / "run" / "schema-preflight" / SHA / "check"
        self.checker.parent.mkdir(parents=True)
        self.checker.write_text(f"#!{sys.executable}\n{FAKE_SCHEMA_CHECK}")
        self.checker.chmod(0o555)

    def set_marker(self, commit):
        (self.srv / "run" / "routing" / "api" / "marker").write_text(f"{commit}\nbranch=main\n")

    def set(self, svc, status="running", error=""):
        (self.fake / "state" / svc).write_text(f"{status}|{error}")

    def remove(self, svc):
        (self.fake / "state" / svc).unlink()

    def docker_down(self):
        (self.fake / "dockerd-up").unlink()

    def install_storage_stub(self):
        (self.release / "storage.sh").write_text(STORAGE_STUB)

    def environment(self, env=None):
        return {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE": str(self.fake),
                "WSL_DISTRO_NAME": "photohost", "PHOTOHOST_BOOT_START_GRACE": "0",
                "PHOTOHOST_BOOT_READY_WAIT": "20", "PHOTOHOST_BOOT_DOCKER_WAIT": "20",
                "PHOTOHOST_BOOT_TAILNET_WAIT": "0", "PHOTOHOST_BOOT_LOCK_WAIT": "1", **(env or {})}

    def popen(self, args=(SHA, "-"), env=None):
        return subprocess.Popen(["bash", str(self.release / "boot.sh"), *args], env=self.environment(env), text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def run_on_terminal(self, argv):
        """Runs argv as the leader of a session with a controlling terminal, as a wsl.exe session does.

        When the leader exits the kernel hangs the terminal up, which signals the session's foreground
        process group. Returns the result and the session id."""
        master, slave = os.openpty()
        proc = subprocess.Popen(argv, env=self.environment(), stdin=slave, stdout=slave, stderr=slave,
                                start_new_session=True, preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
        os.close(slave)
        output = b""
        deadline = time.monotonic() + 120
        try:
            while time.monotonic() < deadline:
                if select.select([master], [], [], 0.2)[0]:
                    try:
                        chunk = os.read(master, 4096)
                    except OSError:  # the last process on the terminal has gone
                        break
                    if not chunk:
                        break
                    output += chunk
                elif proc.poll() is not None:
                    break
            proc.wait(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()
            os.close(master)
        return subprocess.CompletedProcess(argv, proc.returncode, output.decode(errors="replace")), proc.pid

    def dockerd_signals(self):
        """The signals the stub dockerd handled. SIGUSR1 is sent last and handled after any pending SIGHUP."""
        os.kill(int((self.fake / "dockerd.pid").read_text()), signal.SIGUSR1)
        path = self.fake / "dockerd-signals"
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            seen = path.read_text().split() if path.exists() else []
            if "SIGUSR1" in seen:
                return seen
            time.sleep(0.05)
        raise AssertionError("the stub dockerd never answered")

    def run(self, args=(SHA, "-"), env=None):
        proc = self.popen(args, env)
        out, _ = proc.communicate(timeout=120)
        return subprocess.CompletedProcess(proc.args, proc.returncode, out)

    @property
    def calls(self):
        path = self.fake / "calls"
        return path.read_text().splitlines() if path.exists() else []

    @property
    def log(self):
        path = self.srv / "logs" / "boot.log"
        return path.read_text() if path.exists() else ""

    def started(self):
        return [call for call in self.calls if call.startswith("start ")]

    def stop_dockerd(self):
        try:
            os.kill(int((self.fake / "dockerd.pid").read_text()), signal.SIGKILL)
        except (FileNotFoundError, ProcessLookupError, ValueError):
            pass


@pytest.fixture
def host(tmp_path):
    fake = Host(tmp_path)
    yield fake
    fake.stop_dockerd()


def test_boot_resumes_a_running_app_without_changing_it(host):
    result = host.run()
    assert result.returncode == 0, result.stdout
    assert f"PhotoHost resumed and healthy: release {SHA[:12]}, API slot api" in host.log
    assert not (host.fake / "dockerd-calls").exists()
    assert {call.split()[0] for call in host.calls} <= {"info", "ps", "inspect", "port", "image", "compose"}
    compose = [call for call in host.calls if call.startswith("compose ")]
    assert len(compose) == 1 and "run --rm --no-deps -T migrate python -m contracts.migrate --check" in compose[0]
    assert f"[tag=local release={SHA}]" in compose[0]


REFUSALS = {
    "hold": (lambda h: (h.srv / "boot-hold").touch(), 79, "boot-hold exists"),
    "latch": (lambda h: (h.srv / "run" / "maintenance-required").touch(), 77, "maintenance start did not finish"),
    "moved": (lambda h: h.set_marker("b" * 40), 75, f"not {SHA[:12]}"),
    "interrupted": (lambda h: (h.srv / "pending").write_text(f"{SHA}\n{'c' * 40}\n"), 1, "was interrupted"),
    "unsafe-env": (lambda h: (h.srv / ".env").chmod(0o644), 1, "missing or unsafe"),
    "unmountable-storage": (lambda h: (h.srv / "storage.conf").write_text("pinned\n"), 1, "originals storage"),
}


@pytest.mark.parametrize("case", REFUSALS)
def test_boot_refuses_before_starting_or_touching_anything(host, case):
    prepare, code, message = REFUSALS[case]
    host.docker_down()
    prepare(host)
    result = host.run()
    assert result.returncode == code and message in result.stdout, result.stdout
    assert not host.calls and not (host.fake / "dockerd-calls").exists()


@pytest.mark.parametrize("args, env, message", [
    (("not-a-commit", "-"), {}, "Usage"),
    ((SHA, "C:\\Photo Library"), {}, "Invalid originals path"),
    ((SHA, "D:/photos"), {}, "Invalid originals path"),
    ((SHA, "-"), {"PHOTOHOST_BOOT_READY_WAIT": "soon"}, "whole seconds"),
    ((SHA, "-"), {"WSL_DISTRO_NAME": "Ubuntu"}, "photohost distro"),
])
def test_boot_rejects_unsafe_invocations(host, args, env, message):
    result = host.run(args, env)
    assert result.returncode == 1 and message in result.stdout
    assert not host.calls


def test_boot_waits_for_the_deploy_lock_and_gives_up_after_the_limit(host):
    with open(host.srv / "deploy.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        refused = host.run(env={"PHOTOHOST_BOOT_LOCK_WAIT": "1"})
        assert refused.returncode == 76 and not host.calls
        waiting = host.popen(env={"PHOTOHOST_BOOT_LOCK_WAIT": "30"})
        deadline = time.monotonic() + 20
        while "waiting up to 30s" not in host.log and time.monotonic() < deadline:
            time.sleep(0.1)
        assert waiting.poll() is None and not host.calls
        fcntl.flock(lock, fcntl.LOCK_UN)
    out, _ = waiting.communicate(timeout=60)
    assert waiting.returncode == 0, out


@pytest.mark.parametrize("arg, passed, configured", [
    ("-", "", False),
    ("X:\\PhotoHost\\originals", "X:\\PhotoHost\\originals", True),
])
def test_boot_verifies_the_originals_before_dockerd_exists(host, arg, passed, configured):
    host.docker_down()
    host.install_storage_stub()
    if configured:
        (host.srv / "storage.conf").write_text("pinned\n")
    result = host.run((SHA, arg))
    assert result.returncode == 0, result.stdout
    assert (host.fake / "storage-calls").read_text() == f"[{passed}] dockerd-up=no\n"
    assert (host.fake / "dockerd-calls").exists()


def test_boot_starts_nothing_when_the_originals_cannot_be_verified(host):
    host.docker_down()
    host.install_storage_stub()
    (host.srv / "storage.conf").write_text("pinned\n")
    (host.fake / "storage-fails").touch()
    result = host.run((SHA, "X:\\PhotoHost\\originals"))
    assert result.returncode == 1 and "originals storage does not match" in result.stdout
    assert not host.calls and not (host.fake / "dockerd-calls").exists()


@pytest.mark.parametrize("failure", ["missing", "mismatch"])
@pytest.mark.parametrize("warm", [False, True])
def test_schema_preflight_failure_never_invokes_docker_restore_or_workload(host, failure, warm):
    if not warm:
        host.docker_down()
    if failure == "missing":
        host.checker.unlink()
    else:
        (host.fake / "native-schema-exit").write_text("1")
    result = host.run()
    assert result.returncode == 1, result.stdout
    assert "Schema preflight refused" in result.stdout
    assert not (host.fake / "dockerd-calls").exists()
    assert host.calls == ["info"]
    assert (host.fake / "dockerd-up").exists() == warm
    if warm:
        assert "already running and is left untouched" in result.stdout
    else:
        assert "before cold Docker start" in result.stdout


def test_cold_boot_waits_for_schema_lock_before_preflight_or_restore(host):
    host.docker_down()
    with (host.srv / "run" / "schema.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        waiting = host.popen()
        try:
            deadline = time.monotonic() + 10
            while not host.calls and time.monotonic() < deadline:
                time.sleep(0.05)
            assert host.calls == ["info"]
            assert waiting.poll() is None
            assert not (host.fake / "preflight-calls").exists()
            assert not (host.fake / "dockerd-calls").exists()
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    out, _ = waiting.communicate(timeout=60)
    assert waiting.returncode == 0, out


def test_wal_only_schema_mismatch_blocks_cold_restore_with_the_actual_checker(host, checker):
    # The native-checker tests cover migration variants; this integrates a real WAL-only
    # mismatch with boot.sh so merely checking a marker or the base DB cannot pass.
    host.docker_down()
    host.checker.unlink()
    shutil.copyfile(checker, host.checker)
    host.checker.chmod(0o555)
    contracts = host.release.parent / "contracts"
    shutil.copytree(ROOT / "contracts", contracts)
    versions = sorted(int(path.stem.split("_")[0]) for path in (contracts / "migrations").glob("*.sql"))
    database = host.srv / "db" / "photos.sqlite"
    database.parent.mkdir()
    writer = sqlite3.connect(database)
    try:
        writer.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL) STRICT")
        writer.executemany("INSERT INTO schema_migrations VALUES (?, 'fixture')", [(version,) for version in versions])
        writer.commit()
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.execute("INSERT INTO schema_migrations VALUES (?, 'wal-only')", (max(versions) + 1,))
        writer.commit()
        wal = Path(str(database) + "-wal")
        assert wal.stat().st_size > 0
        before = (database.read_bytes(), wal.read_bytes())
        result = host.run()
        assert result.returncode == 1 and "before cold Docker start" in result.stdout, result.stdout
        assert host.calls == ["info"]
        assert not (host.fake / "dockerd-calls").exists()
        assert not (host.fake / "dockerd-up").exists()
        assert (database.read_bytes(), wal.read_bytes()) == before
    finally:
        writer.close()


@pytest.mark.parametrize("self_test_exit", [0, 1])
def test_normal_start_stages_checker_without_starting_the_export_container(tmp_path, self_test_exit):
    root = tmp_path / "host"
    installed = root / "run" / "schema-preflight" / SHA / "check"
    installed.parent.mkdir(parents=True)
    installed.write_text("previous checker")
    built = tmp_path / "built-checker"
    built.write_text(f'#!/bin/sh\ntest "$1" = --self-test || exit 99\nexit {self_test_exit}\n')
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    docker = bin_dir / "docker"
    docker.write_text("""#!/bin/sh
printf '%s\\n' "$*" >> "$CALLS"
case "$1" in
    create) printf '%s\\n' 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa';;
    cp) cp "$BUILT" "$3";;
    rm) ;;
    *) exit 97;;
esac
""")
    docker.chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", """
set -euo pipefail
root=$1
die() { echo "$*" >&2; exit 1; }
source "$2/deploy/canonical-env.sh"
source "$2/deploy/schema-preflight.sh"
stage_schema_preflight "$3"
""", "_", str(root), str(ROOT), SHA],
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "CALLS": str(calls), "BUILT": str(built)},
        capture_output=True, text=True, timeout=20,
    )
    assert (result.returncode == 0) == (self_test_exit == 0), result.stderr
    assert [line.split()[0] for line in calls.read_text().splitlines()] == ["create", "cp", "rm"]
    assert not list(installed.parent.parent.glob(".new.*"))
    assert installed.read_text() == (built.read_text() if self_test_exit == 0 else "previous checker")


STORAGE = ROOT / "deploy" / "storage.sh"


@pytest.mark.skipif(not STORAGE.exists(), reason="this tree has no external originals storage")
@pytest.mark.parametrize("configured, code, message", [
    (False, 0, "PhotoHost resumed and healthy"),
    (True, 1, "is not mounted"),
])
def test_boot_fits_the_real_storage_script(host, configured, code, message):
    host.docker_down()
    shutil.copy(STORAGE, host.release / "storage.sh")
    if configured:
        (host.srv / "storage.conf").write_text(
            "originals_volume_guid=00000000-0000-0000-0000-000000000000\n"
            "originals_path=PhotoHost\\originals\n"
            f"originals_store_id={'0' * 32}\n")
    result = host.run()
    assert result.returncode == code and message in result.stdout, result.stdout
    if configured:
        assert not host.calls and not (host.fake / "dockerd-calls").exists()
    else:
        assert (host.srv / "originals" / ".photohost-originals").is_file()


@pytest.mark.skipif(not STORAGE.exists(), reason="this tree has no external originals storage")
@pytest.mark.parametrize("kind", ["directory", "symlink"])
def test_boot_refuses_after_an_interrupted_originals_move(host, kind):
    host.docker_down()
    shutil.copy(STORAGE, host.release / "storage.sh")
    leftover = host.srv / "originals.c-premigration"
    if kind == "directory":
        leftover.mkdir()
    else:
        leftover.symlink_to(host.srv / "elsewhere")
    result = host.run()
    assert result.returncode == 1 and "was interrupted" in result.stdout, result.stdout
    assert not host.calls and not (host.fake / "dockerd-calls").exists()
    assert not (host.srv / "originals" / ".photohost-originals").exists()


def test_boot_starts_dockerd_like_start_sh_and_ignores_a_stale_pidfile(host):
    host.docker_down()
    (host.srv / "run" / "docker.pid").write_text(str(os.getpid()))
    result = host.run()
    assert result.returncode == 0, result.stdout
    launch = (host.fake / "dockerd-calls").read_text()
    assert f"--data-root {host.srv}/docker --exec-root {host.srv}/run/docker --pidfile {host.srv}/run/docker.pid" in launch
    assert "pidfile_existed=False" in launch
    with open(host.srv / "deploy.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_boot_gives_dockerd_a_session_of_its_own_so_a_closing_terminal_cannot_hang_it_up(host):
    # A dockerd that shares the launching wsl.exe session gets SIGHUP when that session closes; it reloads,
    # its docker-proxy children die and the published ports refuse connections (nohup does not help).
    # test_deploy_cold_start.py covers start.sh and checks that dockerd is launched in exactly one place.
    host.docker_down()
    result, session = host.run_on_terminal(["bash", str(host.release / "boot.sh"), SHA, "-"])
    assert result.returncode == 0, result.stdout
    pid, sid, pgid = map(int, (host.fake / "dockerd-session").read_text().split())
    assert sid != session and (sid, pgid) == (pid, pid), "dockerd still shares the session that launched it"
    assert host.dockerd_signals() == ["SIGUSR1"], "dockerd was hung up when the launching session ended"


def probe_text(script, variable):
    """The bash text a PowerShell script assigns to $variable as `(@('...' '...') -join ' ')`."""
    lines = (ROOT / "deploy" / script).read_text().splitlines()
    first = next(index for index, line in enumerate(lines) if line.strip() == f"{variable} = (@(")
    parts = []
    for line in lines[first + 1:]:
        if line.strip() == ") -join ' ')":
            return " ".join(parts)
        quoted = re.fullmatch(r"\s*'((?:[^']|'')*)'", line)
        assert quoted, f"not a single-quoted element of {variable}: {line!r}"
        parts.append(quoted.group(1).replace("''", "'"))
    raise AssertionError(f"the {variable} block in {script} is not closed")


def test_the_startup_script_runs_the_same_published_port_probe_as_start_photohost():
    # Both run it from a new wsl.exe session once the launching one has closed; test_deploy_cold_start.py
    # tests the text, including that it reaches wsl.exe intact from Windows PowerShell, so the copies must match.
    boot = probe_text("Start-PhotoHostOnBoot.ps1", "$script:PortProbe")
    assert boot and boot == probe_text("Start-PhotoHost.ps1", "$probe")


def test_boot_starts_only_what_docker_failed_to_restore(host):
    host.set("web", "exited", "driver failed programming external connectivity")
    host.set("worker", "exited")
    result = host.run()
    assert result.returncode == 0, result.stdout
    assert host.started() == [f"start {cid('web')}"]
    assert "worker was stopped before the restart; leaving it stopped" in host.log


@pytest.mark.parametrize("svc", ["web", "api"])
def test_boot_will_not_start_a_stopped_web_or_active_api(host, svc):
    host.set(svc, "exited")
    result = host.run()
    assert result.returncode == 1 and "was stopped before the restart" in result.stdout
    assert not host.started()


@pytest.mark.parametrize("exit_code", [42, 1])
def test_boot_does_not_retry_containers_when_the_schema_does_not_match(host, exit_code):
    host.set("web", "exited", "failed")
    (host.fake / "schema-exit").write_text(str(exit_code))
    result = host.run()
    assert result.returncode == 1 and "database" in result.stdout.lower()
    assert not host.started()
    if exit_code != 42:
        assert "Docker may already have restored containers" in result.stdout


@pytest.mark.parametrize("missing, code", [("all", 78), ("sync", 1)])
def test_boot_reports_missing_containers_instead_of_creating_them(host, missing, code):
    for svc in ("web", "sync", "api", "api-green", "worker", "health-watch") if missing == "all" else (missing,):
        host.remove(svc)
    result = host.run()
    assert result.returncode == code, result.stdout
    assert "Start-PhotoHost.ps1" in result.stdout
    assert not host.started() and not [c for c in host.calls if c.startswith("compose ")]


def test_boot_reports_an_app_that_never_becomes_ready(host):
    (host.fake / "served-release").write_text("b" * 40)
    result = host.run(env={"PHOTOHOST_BOOT_READY_WAIT": "2"})
    assert result.returncode == 1 and "was not ready within 2s" in result.stdout
    assert "photohost-web-1: running" in result.stdout


@pytest.mark.parametrize("joined", [True, False])
def test_boot_checks_the_tailnet_relay_but_only_warns(host, joined):
    (host.srv / "tailscale-hostname").write_text("photohost.example.ts.net\n")
    host.set("tailscale-relay")
    host.set("tailscale")
    if joined:
        (host.fake / "tailnet-ok").touch()
    result = host.run()
    assert result.returncode == 0, result.stdout
    assert ("Tailnet access is ready" in result.stdout) == joined
    assert ("WARNING: the tailnet check did not pass" in result.stdout) == (not joined)
    assert " --profile tailscale " in next(c for c in host.calls if c.startswith("compose "))
