"""Starting Docker from start.sh, and the check Start-PhotoHost.ps1 makes after the start session has closed.

A dockerd launched from a wsl.exe session shares that session's process group. When the session closes WSL
hangs the group up: dockerd treats SIGHUP as a configuration reload, but its docker-proxy children die, so the
published ports refuse connections while the containers keep running. The readiness checks made inside the
session have already passed by then.
"""
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

fcntl = pytest.importorskip("fcntl")
termios = pytest.importorskip("termios")

pytestmark = pytest.mark.skipif(os.name == "nt" or shutil.which("bash") is None or shutil.which("setsid") is None,
                                reason="requires bash and setsid on Linux")

ROOT = Path(__file__).resolve().parents[2]


def install_stubs(directory, **bodies):
    directory.mkdir(parents=True)
    for name, body in bodies.items():
        stub = directory / name
        stub.write_text(f"#!{sys.executable}\n{body}")
        stub.chmod(0o755)


# Docker answers once the stub dockerd is up.
FAKE_DOCKER = r'''
import os
import sys
from pathlib import Path

sys.exit(0 if sys.argv[1:] == ["info"] and (Path(os.environ["FAKE"]) / "up").exists() else 1)
'''

# Like the real dockerd, installs a SIGHUP handler of its own (a configuration reload), which overrides nohup's
# SIG_IGN, instead of dying or ignoring it. Python handlers can run nested inside one another, so the stub keeps
# both signals blocked and takes them one at a time. A SIGUSR1 is a probe: the stub takes any hangup still pending
# before it answers, so a hangup sent before a probe is recorded first, whichever the kernel hands over first.
FAKE_DOCKERD = r'''
import os
import signal
import sys
import time
from pathlib import Path

fake = Path(os.environ["FAKE"])
pidfile = Path(sys.argv[sys.argv.index("--pidfile") + 1])
taken = []


def record(signum):
    taken.append(signal.Signals(signum).name)
    update = fake / "signals.new"
    update.write_text("".join(name + "\n" for name in taken))
    update.replace(fake / "signals")


signal.signal(signal.SIGHUP, lambda signum, frame: None)
signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGHUP, signal.SIGUSR1})
(fake / "session").write_text("%d %d %d" % (os.getpid(), os.getsid(0), os.getpgrp()))
pidfile.write_text(str(os.getpid()))
(fake / "up").touch()
deadline = time.monotonic() + 30
while (remaining := deadline - time.monotonic()) > 0:
    info = signal.sigtimedwait({signal.SIGHUP, signal.SIGUSR1}, remaining)
    if info is None:
        continue
    if info.si_signo == signal.SIGUSR1 and signal.sigtimedwait({signal.SIGHUP}, 0) is not None:
        record(signal.SIGHUP)
    record(info.si_signo)
'''

START_BLOCK = re.compile(r"^if \[\[ \$native != true \]\] && ! docker info .*?^fi$", re.S | re.M)


class Terminal:
    """A fake /srv/photohost with a stub dockerd, driven the way a wsl.exe session drives a script."""

    def __init__(self, base):
        self.srv, self.fake = base / "srv", base / "fake"
        for path in (self.srv / "logs", self.srv / "run" / "docker", self.fake):
            path.mkdir(parents=True)
        self.pidfile = self.srv / "run" / "docker.pid"
        self.bin = base / "bin"
        install_stubs(self.bin, docker=FAKE_DOCKER, dockerd=FAKE_DOCKERD)

    def run(self, script):
        """Runs the script as the leader of a session with a controlling terminal and returns once it has exited.

        When the leader exits the kernel hangs the terminal up, which signals the session's foreground
        process group. Returns the result and the session id."""
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE": str(self.fake)}
        argv = ["bash", "-c", f'set -euo pipefail; root="{self.srv}"\n{script}']
        master, slave = os.openpty()
        proc = subprocess.Popen(argv, env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
                                preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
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

    def signals(self, awaiting=()):
        """Probes the stub dockerd with SIGUSR1 and returns the signals it has taken, in the order it took them.

        Returns once the probe is answered and every signal in awaiting has arrived too, in any order, or after ten
        seconds without them. A hangup sent before the probe is always listed ahead of its answer."""
        os.kill(int(self.pidfile.read_text()), signal.SIGUSR1)
        log = self.fake / "signals"
        wanted = {"SIGUSR1", *awaiting}
        deadline = time.monotonic() + 10
        while True:
            seen = log.read_text().split() if log.exists() else []
            if wanted <= set(seen) or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        if "SIGUSR1" not in seen:
            raise AssertionError("the stub dockerd never answered")
        return seen

    def stop_dockerd(self):
        try:
            os.kill(int(self.pidfile.read_text()), signal.SIGKILL)
        except (FileNotFoundError, ProcessLookupError, ValueError):
            pass


@pytest.fixture
def terminal(tmp_path):
    fake = Terminal(tmp_path)
    yield fake
    fake.stop_dockerd()


# start.sh and boot.sh run as plain scripts. With job control on, setsid has to fork, and only --wait keeps
# dockerd_pid (which boot.sh watches) the pid of a live process.
@pytest.mark.parametrize("shell_options", ["", "set -m\n"], ids=["plain", "job-control"])
def test_dockerd_gets_a_session_of_its_own_so_a_closing_terminal_cannot_hang_it_up(terminal, shell_options):
    block = START_BLOCK.search((ROOT / "deploy" / "start.sh").read_text())
    assert block, "start.sh no longer contains the guarded WSL daemon-start block"
    result, leader = terminal.run(f'{shell_options}native=false\nsource "{ROOT}/deploy/handover.sh"\n{block.group(0)}\n'
                                  'kill -0 "$dockerd_pid" 2>/dev/null && echo "dockerd_pid is alive" || true')
    assert result.returncode == 0, result.stdout
    assert "dockerd_pid is alive" in result.stdout, "dockerd_pid does not name a live process"
    pid, sid, pgid = map(int, (terminal.fake / "session").read_text().split())
    assert sid != leader and (sid, pgid) == (pid, pid), "dockerd still shares the session that launched it"
    assert terminal.signals() == ["SIGUSR1"], "dockerd was hung up when the launching session ended"


def test_native_start_does_not_probe_or_launch_the_shared_daemon(terminal):
    block = START_BLOCK.search((ROOT / "deploy" / "start.sh").read_text())
    assert block
    result, _ = terminal.run('native=true\n'
                             'docker() { echo "unexpected daemon probe"; return 99; }\n'
                             'start_dockerd() { echo "unexpected daemon launch"; return 99; }\n'
                             f'{block.group(0)}\n')
    assert result.returncode == 0, result.stdout
    assert "unexpected daemon" not in result.stdout


def test_a_dockerd_left_in_the_launching_session_is_hung_up(terminal):
    # The control for the test above: it can only pass if this terminal setup delivers the hangup at all.
    result, _ = terminal.run(f'nohup dockerd --pidfile "{terminal.pidfile}" > /dev/null 2>&1 < /dev/null &\n'
                             f'for _ in {{1..100}}; do [[ -e "{terminal.fake}/up" ]] && break; sleep 0.1; done')
    assert result.returncode == 0, result.stdout
    seen = terminal.signals(awaiting={"SIGHUP"})
    assert sorted(seen) == ["SIGHUP", "SIGUSR1"], "the closing terminal did not hang up the dockerd left in it"


def test_dockerd_is_launched_in_one_place_and_in_a_session_of_its_own():
    launches = [(path.name, line.strip()) for path in sorted((ROOT / "deploy").glob("*.sh"))
                for line in path.read_text().splitlines()
                if re.search(r"\bdockerd\s+--", line) and not line.lstrip().startswith("#")]
    assert [name for name, _ in launches] == ["handover.sh"], launches
    assert launches[0][1].startswith("setsid "), launches


# Lists the running containers in fake/containers, newest first, the way docker does: every label filter must match.
PROBE_DOCKER = r'''
import json
import os
import sys
from pathlib import Path

fake = Path(os.environ["FAKE"])
verb, args = sys.argv[1], sys.argv[2:]
if verb == "info":
    sys.exit(1 if (fake / "docker-down").exists() else 0)
containers = json.loads((fake / "containers").read_text())
if verb == "ps":
    wanted = [arg[len("label="):].split("=", 1) for arg in args if arg.startswith("label=")]
    for container in containers:
        if all(container["labels"].get(key) == value for key, value in wanted):
            print(container["id"])
    sys.exit(0)
if verb == "port" and len(args) == 2 and args[1] == "8080":
    container = next(candidate for candidate in containers if candidate["id"] == args[0])
    if container["ports"]:
        print("\n".join(container["ports"]))
        sys.exit(0)
    print("Error: No public port '8080/tcp' published for " + args[0], file=sys.stderr)
    sys.exit(1)
sys.exit(97)
'''

# Each call takes the next step of the plan (the last one repeats): an int is curl's exit code, a string a body.
PROBE_CURL = r'''
import json
import os
import sys
from pathlib import Path

fake = Path(os.environ["FAKE"])
with (fake / "curl-calls").open("a") as calls:
    calls.write(json.dumps(sys.argv[1:]) + "\n")
plan = json.loads((fake / "curl-plan").read_text())
step = plan[min(len((fake / "curl-calls").read_text().splitlines()), len(plan)) - 1]
if isinstance(step, int):
    sys.exit(step)
print(step, end="")
'''

PROBE_SLEEP = r'''
import os
import sys
from pathlib import Path

with (Path(os.environ["FAKE"]) / "sleeps").open("a") as sleeps:
    sleeps.write(" ".join(sys.argv[1:]) + "\n")
'''

HEALTHY = '{"status":"ok"}'


def probe_text():
    """The bash text of the $probe block in Start-PhotoHost.ps1, as that script passes it to bash -c."""
    lines = (ROOT / "deploy" / "Start-PhotoHost.ps1").read_text().splitlines()
    first = next(index for index, line in enumerate(lines) if re.fullmatch(r"\$probe = \(@\(", line.strip()))
    parts = []
    for line in lines[first + 1:]:
        if line.strip() == ") -join ' ')":
            return " ".join(parts)
        quoted = re.fullmatch(r"\s*'((?:[^']|'')*)'", line)
        assert quoted, f"not a single-quoted element of the probe: {line!r}"
        parts.append(quoted.group(1).replace("''", "'"))
    raise AssertionError("the $probe block in Start-PhotoHost.ps1 is not closed")


WEB = {"com.docker.compose.project": "photohost", "com.docker.compose.service": "web",
       "com.docker.compose.oneoff": "False"}


class Probe:
    """The probe run against a stub docker, curl and sleep: nothing is slow and nothing real is touched."""

    def __init__(self, base):
        self.fake, self.bin = base / "fake", base / "bin"
        self.fake.mkdir()
        install_stubs(self.bin, docker=PROBE_DOCKER, curl=PROBE_CURL, sleep=PROBE_SLEEP)
        self.containers = [{"id": "web1", "labels": WEB, "ports": ["0.0.0.0:80", "[::]:80"]}]

    def run(self, plan=(HEALTHY,)):
        (self.fake / "containers").write_text(json.dumps(self.containers))
        (self.fake / "curl-plan").write_text(json.dumps(list(plan)))
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE": str(self.fake)}
        return subprocess.run(["bash", "-c", probe_text()], env=env, capture_output=True, text=True, timeout=60)

    def read(self, name):
        path = self.fake / name
        return path.read_text().splitlines() if path.exists() else []

    @property
    def curl_calls(self):
        return [json.loads(line) for line in self.read("curl-calls")]

    @property
    def sleeps(self):
        return self.read("sleeps")


@pytest.fixture
def probe(tmp_path):
    return Probe(tmp_path)


def test_the_probe_reaches_wsl_exe_intact_from_windows_powershell():
    # Windows PowerShell 5.1 does not escape embedded double quotes or backslashes in native arguments.
    text = probe_text()
    assert text and '"' not in text and "\\" not in text


def test_the_probe_passes_once_the_published_port_answers_and_names_it(probe):
    result = probe.run()
    assert (result.returncode, result.stdout) == (0, "published port 80 answers\n"), result.stderr
    assert probe.curl_calls == [["-fsS", "--max-time", "3", "--noproxy", "*", "-H", "Host: localhost",
                                 "http://127.0.0.1:80/photos/api/health"]]
    assert probe.sleeps == ["3"]


def test_the_probe_follows_whatever_host_port_docker_publishes(probe):
    probe.containers[0]["ports"] = ["[::]:8080", "0.0.0.0:8080"]
    assert probe.run().returncode == 0
    assert probe.curl_calls[0][-1] == "http://127.0.0.1:8080/photos/api/health"


@pytest.mark.parametrize("labels", [
    {**WEB, "com.docker.compose.oneoff": "True"},
    {**WEB, "com.docker.compose.project": "another"},
    {**WEB, "com.docker.compose.service": "api"},
], ids=["one-off", "other-project", "other-service"])
def test_the_probe_asks_about_the_web_service_of_this_project_only(probe, labels):
    # docker lists the newest container first and the probe takes the first one.
    probe.containers.insert(0, {"id": "stranger", "labels": labels, "ports": ["0.0.0.0:9090"]})
    result = probe.run()
    assert (result.returncode, result.stdout) == (0, "published port 80 answers\n"), result.stderr
    assert probe.curl_calls[0][-1] == "http://127.0.0.1:80/photos/api/health"


def test_the_probe_fails_after_a_bounded_wait_when_the_port_refuses(probe):
    result = probe.run(plan=[7])
    assert (result.returncode, result.stdout, result.stderr) == (1, "", "published port 80 does not answer\n")
    assert len(probe.curl_calls) == 6
    assert probe.sleeps == ["3"] + ["2"] * 6


def test_the_probe_recovers_when_the_port_answers_on_a_retry(probe):
    result = probe.run(plan=[7, 7, HEALTHY])
    assert (result.returncode, result.stdout) == (0, "published port 80 answers\n"), result.stderr
    assert len(probe.curl_calls) == 3
    assert probe.sleeps == ["3", "2", "2"]


def test_the_probe_accepts_only_the_health_answer(probe):
    # Something else answering on that port with a 200 is not the app.
    result = probe.run(plan=['{"status":"starting"}'])
    assert result.returncode == 1 and "does not answer" in result.stderr


@pytest.mark.parametrize("breakage, code, message", [
    ("docker-down", 4, "Docker is not answering"),
    ("no-web", 2, "No running PhotoHost web container"),
    ("no-port", 3, "The web container publishes no port 8080"),
    ("odd-port", 3, "The web container publishes no port 8080"),
])
def test_the_probe_says_what_is_missing_before_it_asks_the_port(probe, breakage, code, message):
    if breakage == "docker-down":
        (probe.fake / "docker-down").touch()
    elif breakage == "no-web":
        probe.containers = []
    else:
        probe.containers[0]["ports"] = [] if breakage == "no-port" else ["not an address"]
    result = probe.run()
    assert (result.returncode, result.stderr.splitlines()[-1]) == (code, message)
    assert probe.curl_calls == []
