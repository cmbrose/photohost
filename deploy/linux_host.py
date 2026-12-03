"""Fail-closed host identity and admission for the operator-run Linux adapter."""

import contextlib
import fcntl
import hashlib
import json
import os
import platform
import re
import sqlite3
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
HEX64 = re.compile(r"[0-9a-f]{64}\Z")
ID = re.compile(r"[0-9a-f]{32}\Z")
SERVICES = {"api", "api-green", "worker", "sync", "web", "health-watch",
            "tailscale", "tailscale-relay", "migrate", "provision", "suggestion-agent"}
RESUME_ORDER = ("sync", "api", "api-green", "web", "tailscale-relay", "tailscale",
                "worker", "health-watch")
STOP_ORDER = ("worker", "sync", "api", "api-green", "health-watch",
              "tailscale", "tailscale-relay", "web")
TERMINAL = {"completed", "failed", "partial", "reconciled"}


class Refused(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise Refused(message)


def native_only():
    require(platform.system() == "Linux" and "microsoft" not in platform.release().lower()
            and not os.environ.get("WSL_DISTRO_NAME"),
            "This adapter is for the native Linux host, not Windows/WSL.")
    require(os.geteuid() == 0, "Run the native operator adapter as root.")


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def command(args, *, check=True, capture=True, **kwargs):
    result = subprocess.run([str(arg) for arg in args], text=True, capture_output=capture, **kwargs)
    if check and result.returncode:
        raise Refused(f"{args[0]} failed (exit {result.returncode}): {(result.stderr or '').strip()[:1000]}")
    return result


def protected(path, *, directory=False, private=False):
    path = Path(path)
    info = path.lstat()
    require((stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            and info.st_uid == 0 and not info.st_mode & 0o022,
            f"Missing, aliased or unprotected path: {path}")
    if not directory:
        require(info.st_nlink == 1, f"Hard-linked control file: {path}")
    if private:
        require(stat.S_IMODE(info.st_mode) == 0o600, f"Expected mode 0600: {path}")
    return info


def plain_path(value, *, resolve=True):
    require(isinstance(value, str) and re.fullmatch(r"/[A-Za-z0-9_./-]+", value)
            and str(Path(value)) == value and ".." not in Path(value).parts,
            "Host paths must be canonical absolute paths without whitespace or traversal.")
    path = Path(value)
    require(not resolve or path.resolve() == path, f"Symlink/alias in host path: {path}")
    return path


def protected_parents(path):
    for parent in Path(path).parents:
        protected(parent, directory=True)


def read_json(path, *, private=True):
    protected(path, private=private)
    require(Path(path).stat().st_size <= 4 * 1024 * 1024, f"Oversized control file: {path}")
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (ValueError, UnicodeError) as error:
        raise Refused(f"Unreadable JSON control file: {path}") from error
    require(isinstance(value, dict), f"Expected a JSON object: {path}")
    return value


def atomic_json(path, value):
    path = Path(path)
    protected(path.parent, directory=True)
    if path.exists() or path.is_symlink():
        protected(path, private=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(value, indent=2, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temporary.unlink(missing_ok=True)


@contextlib.contextmanager
def locked(path, *, shared=False, blocking=True, private=True):
    protected(path, private=private)
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    try:
        flags = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        try:
            fcntl.flock(fd, flags | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError as error:
            raise Refused(f"A live operation holds {Path(path).name}; do not infer completion from a PID.") from error
        yield fd
    finally:
        os.close(fd)


def file_hash(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def database_rows(database, query, *, snapshot=False, run=command):
    database = Path(database)
    require(database.is_file() and not database.is_symlink(), "The restored database is missing or aliased.")
    if snapshot:
        # Adoption alone uses this after pinning the closed snapshot and excluding other producers.
        require(not any(Path(str(database) + suffix).exists() for suffix in ("-wal", "-shm")),
                "A closed snapshot cannot carry unrelated WAL/SHM files.")
        with contextlib.closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            return db.execute(query).fetchall()
    # Even a read-only WAL connection can create persistent sidecars. Read as the DB owner,
    # inside its directory, so root cannot leave files the application UID cannot open.
    script = """
import contextlib, json, os, sqlite3, sys
from pathlib import Path
from urllib.parse import quote
database, query = Path(sys.argv[1]), sys.argv[2]
info = database.stat()
os.chroot(database.parent)
os.chdir("/")
os.setgroups([])
os.setgid(info.st_gid)
os.setuid(info.st_uid)
with contextlib.closing(sqlite3.connect("file:" + quote("/" + database.name) + "?mode=ro", uri=True, timeout=1)) as db:
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA trusted_schema=OFF")
    rows = db.execute(query).fetchall()
print(json.dumps(rows))
"""
    result = run([sys.executable, "-I", "-B", "-c", script, database, query], timeout=30)
    return json.loads(result.stdout)


def schema_versions(database, *, snapshot=False, run=command):
    return {row[0] for row in database_rows(database, "SELECT version FROM schema_migrations", snapshot=snapshot, run=run)}


def known_versions(source):
    files = list((Path(source) / "contracts" / "migrations").glob("*.sql"))
    versions = {int(path.name.split("_", 1)[0]) for path in files}
    text = (Path(source) / "contracts" / "constants.py").read_text(encoding="utf-8")
    match = re.search(r"^SCHEMA_VERSION\s*=\s*(\d+)\s*$", text, re.M)
    require(match and versions and len(versions) == len(files) and max(versions) == int(match[1]),
            "Migration files and SCHEMA_VERSION disagree.")
    return versions


def native_compose(base, config):
    """Transform the complete rendered base, so no short bind or WSL restart default survives."""
    data = json.loads(json.dumps(base))
    require(isinstance(data, dict) and data.get("name") == "photohost"
            and isinstance(data.get("services"), dict) and set(data["services"]) == SERVICES,
            "Unqualified Compose project/service set; update the native adapter before starting.")
    root = config["runtime"]["path"]
    special = {
        "run/schema.lock": "/run/photohost-schema.lock",
        "run/health": "/run/photohost-status",
        "deploy.lock": "/run/deploy.lock",
        "run/routing": "/run/photohost-routing",
        "run/routing/api/socket": "/run/photohost-api",
        "run/routing/api-green/socket": "/run/photohost-api",
        "run/ingress/nginx.conf": "/etc/nginx/conf.d/default.conf",
        "run/ingress/tailscale/nginx.conf": "/etc/nginx/conf.d/default.conf",
        "run/ingress/unavailable": "/srv/photohost-unavailable",
        "tailscale": "/var/lib/tailscale",
        "run/ingress/tailscale": "/etc/photohost-tailscale",
    }
    for name, service in data["services"].items():
        require(isinstance(service, dict), f"{name}: invalid service configuration")
        service["restart"] = "no"
        labels = service.setdefault("labels", {})
        labels["io.photohost.native-host"] = config["host_id"]
        env = service.get("environment", {})
        if env.get("PHOTOHOST_REQUIRE_ORIGINALS_MARKER") == "1":
            env["PHOTOHOST_EXPECTED_ORIGINALS_ID"] = config["store_id"]
        for volume in service.get("volumes", []):
            require(volume.get("type") == "bind", f"{name}: unqualified volume type")
            old = volume.get("source", "")
            require(old.startswith("/srv/photohost/") and ".." not in Path(old).parts,
                    f"{name}: unqualified bind source")
            relative = old.removeprefix("/srv/photohost/")
            require(volume.get("target") == special.get(relative, old),
                    f"{name}: bind target no longer names its qualified data source.")
            volume["source"] = (config["originals"]["path"] if relative == "originals"
                                else f"{root}/{relative}")
            volume["bind"] = {"create_host_path": False, "selinux": "z"}
        # Set an app-only shared MCS level only if the owner has qualified one on the real host.
        if config["selinux_level"] and name in {"api", "api-green", "web"}:
            service["security_opt"] = [*service.get("security_opt", []),
                                       f"label=level:{config['selinux_level']}"]
    return data


class Host:
    def __init__(self, path="/etc/photohost/host.json", *, run=command):
        self.path = plain_path(str(path))
        protected_parents(self.path)
        self.config = read_json(self.path)
        self.config_hash = file_hash(self.path)
        self.run = run
        cfg = self.config
        require(set(cfg) == {"schema", "host_id", "runtime", "originals", "work", "store_id",
                             "work_marker_sha256", "engine_id", "selinux", "selinux_level", "agents"},
                "Unexpected or missing native host descriptor fields.")
        require(cfg["schema"] == "photohost-linux-host/1"
                and all(isinstance(cfg[key], str) for key in ("host_id", "store_id", "work_marker_sha256"))
                and ID.fullmatch(cfg["host_id"])
                and ID.fullmatch(cfg["store_id"]) and HEX64.fullmatch(cfg["work_marker_sha256"]),
                "Invalid native host identity.")
        require(cfg["agents"] == "paused", "Automatic native agents/bridges are not qualified; keep them paused.")
        require(type(cfg["selinux"]) is bool and isinstance(cfg["selinux_level"], str)
                and (not cfg["selinux_level"] or cfg["selinux"] and
                     re.fullmatch(r"s0:c\d{1,4},c\d{1,4}", cfg["selinux_level"])),
                "Invalid pinned Docker SELinux configuration.")
        require(isinstance(cfg["engine_id"], str) and re.fullmatch(r"[A-Za-z0-9:_-]{8,200}", cfg["engine_id"]),
                "Pin the actual native Docker engine ID.")
        for name in ("runtime", "originals", "work"):
            section = cfg[name]
            require(isinstance(section, dict) and set(section) == {"path", "mount"},
                    f"Invalid {name} descriptor.")
            path_ = plain_path(section["path"], resolve=False)
            mount = section["mount"]
            require(isinstance(mount, dict) and set(mount) == {"target", "uuid", "fstype", "fsroot"},
                    f"Invalid {name} mount descriptor.")
            target = plain_path(mount["target"], resolve=False)
            require(path_.is_relative_to(target) and isinstance(mount["fstype"], str)
                    and mount["fstype"] in {"ext4", "btrfs", "xfs"}
                    and isinstance(mount["uuid"], str) and isinstance(mount["fsroot"], str)
                    and re.fullmatch(r"[A-Za-z0-9-]{8,80}", mount["uuid"])
                    and re.fullmatch(r"/[A-Za-z0-9_./-]*", mount["fsroot"])
                    and ".." not in Path(mount["fsroot"]).parts,
                    f"Unqualified {name} filesystem.")
        self.root = Path(cfg["runtime"]["path"])
        self.originals = Path(cfg["originals"]["path"])
        self.work = Path(cfg["work"]["path"])
        require(self.work.name == "work" and len(self.work.parts) >= 4,
                "Use a named private work root such as /var/mnt/photohost/work.")
        require(self.root.is_relative_to("/var") and self.root != Path("/var"),
                "Use a canonical protected runtime directory below /var, not the Atomic /srv symlink.")
        for left, right in ((self.root, self.originals), (self.root, self.work), (self.work, self.originals)):
            require(not left.is_relative_to(right) and not right.is_relative_to(left),
                    "Runtime, originals and work directories must not overlap.")
        self.state = self.root / "run" / "native"
        self.database = self.root / "db" / "photos.sqlite"

    def check_mount(self, name):
        require(file_hash(self.path) == self.config_hash, "Host descriptor changed during the operation.")
        section = self.config[name]
        path = plain_path(section["path"], resolve=False)
        # Inspect the mount table before traversing a path that might trigger an automount.
        result = self.run(["findmnt", "--json", "--list", "--nocanonicalize",
                           "--output", "TARGET,UUID,FSTYPE,FSROOT,OPTIONS"])
        inventory = json.loads(result.stdout)
        require(isinstance(inventory, dict) and isinstance(inventory.get("filesystems"), list),
                "Unreadable mount inventory.")
        entries = [item for item in inventory["filesystems"]
                   if isinstance(item.get("target"), str) and path.is_relative_to(item["target"])]
        require(entries, f"No exact {name} filesystem identity.")
        found = max(entries, key=lambda item: len(Path(item["target"]).parts))
        expected = section["mount"]
        require(all(found.get(key) == value for key, value in expected.items()),
                f"Wrong {name} filesystem, mountpoint or Btrfs subvolume.")
        plain_path(section["path"])
        protected_parents(path)
        require(path.is_dir(), f"{name} directory is absent; no directories will be substituted.")
        if name != "originals":
            protected(path, directory=True)
        require("x-systemd.automount" not in found.get("options", "").split(",")
                and os.stat(path).st_dev == os.stat(expected["target"]).st_dev,
                f"{name} is an automount or crossed a filesystem boundary.")

    def mounts(self):
        for name in ("runtime", "originals", "work"):
            self.check_mount(name)
        require(self.config["runtime"]["mount"]["uuid"] != self.config["work"]["mount"]["uuid"]
                and self.root.stat().st_dev != self.work.stat().st_dev,
                "The work volume must be separate from runtime storage.")
        marker = self.work / ".photohost-work-root"
        require(marker.is_file() and not marker.is_symlink()
                and file_hash(marker) == self.config["work_marker_sha256"]
                and marker.stat().st_dev == self.work.stat().st_dev, "Wrong or missing work-root marker.")

    def store_marker(self):
        marker = self.originals / ".photohost-originals"
        require(marker.is_file() and not marker.is_symlink()
                and marker.stat().st_size <= 4096 and marker.stat().st_dev == self.originals.stat().st_dev,
                "Missing, aliased or wrong-device originals marker.")
        value = json.loads(marker.read_text(encoding="utf-8"))
        require(isinstance(value, dict) and value.get("store") == "photohost-originals"
                and value.get("id") == self.config["store_id"],
                "The originals marker belongs to another library.")

    def control_guard(self):
        # A missing work/originals volume must not prevent a graceful stop of recorded containers.
        self.check_mount("runtime")
        protected(self.root / "run", directory=True)
        protected(self.state, directory=True)
        require(self.state.stat().st_dev == self.root.stat().st_dev,
                "Native locks/state must remain on the runtime filesystem.")

    def guard(self, *, ready=True):
        self.mounts()
        self.store_marker()
        self.control_guard()
        adoption = read_json(self.state / "adoption.json")
        require(adoption.get("host_id") == self.config["host_id"], "Wrong adoption receipt.")
        require(not ready or adoption.get("phase") == "ready", "Originals are still being restored; normal sync is fenced.")
        require(adoption.get("phase") in {"rehydrating", "ready"}, "Invalid adoption phase.")
        info = self.database.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and [info.st_dev, info.st_ino] == adoption.get("database_identity"),
                "Restored database is absent, replaced or aliased; explicit adoption is required.")
        require(self.database.parent.stat().st_dev == self.root.stat().st_dev,
                "Database/locks must remain on the pinned runtime filesystem.")
        return adoption

    def environment(self):
        env = dict(os.environ)
        for key in list(env):
            if key.startswith(("COMPOSE_", "DOCKER_", "PHOTOHOST_", "BASH_FUNC_", "GIT_")) or key in {
                    "BASH_ENV", "ENV", "PYTHONPATH", "PYTHONHOME"}:
                del env[key]
        env.update(DOCKER_HOST="unix:///run/docker.sock", COMPOSE_PROJECT_NAME="photohost",
                   PATH="/usr/sbin:/usr/bin:/sbin:/bin", PYTHONDONTWRITEBYTECODE="1")
        return env

    def daemon(self):
        require(self.run(["systemctl", "is-active", "--quiet", "docker.service"],
                         check=False).returncode == 0,
                "The shared docker.service is not active; PhotoHost never starts/socket-activates it.")
        socket = Path("/run/docker.sock").lstat()
        require(stat.S_ISSOCK(socket.st_mode) and socket.st_uid == 0, "Untrusted Docker socket.")
        result = self.run(["docker", "info", "--format", "{{json .}}"], env=self.environment())
        info = json.loads(result.stdout)
        security = info.get("SecurityOptions", [])
        require(info.get("ID") == self.config["engine_id"] and info.get("OSType") == "linux"
                and not any("rootless" in item for item in security),
                "Docker engine identity/type changed; only the pinned rootful engine is qualified.")
        require(any("name=selinux" == item for item in security) == self.config["selinux"],
                "Docker SELinux mode changed; qualify it before starting PhotoHost.")

    def docker(self, *args, **kwargs):
        self.daemon()
        kwargs.setdefault("env", self.environment())
        return self.run(["docker", *args], **kwargs)

    def compose_path(self, commit):
        require(SHA.fullmatch(commit), "Invalid full release SHA.")
        return self.state / "compose" / f"{commit}.json"

    def render(self, commit):
        source = self.root / "releases" / commit
        protected(source, directory=True)
        env = self.environment()
        env.update(PHOTOHOST_RELEASE=commit, PHOTOHOST_IMAGE_TAG="candidate")
        hostname = self.root / "tailscale-hostname"
        if hostname.exists():
            protected(hostname)
            host = hostname.read_text(encoding="ascii").strip()
            require(re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.ts\.net", host), "Invalid Tailscale hostname.")
            env["PHOTOHOST_TAILSCALE_HOST"] = host
        self.run(["bash", "-c", 'source "$1"; validate_env "$2"', "_",
                  source / "deploy" / "canonical-env.sh", self.root / ".env"], env=self.environment())
        raw = self.docker("compose", "--project-name", "photohost", "--env-file", str(self.root / ".env"),
                          "-f", str(source / "compose.yml"), "--profile", "*", "config", "--format", "json",
                          cwd=source, env=env)
        output = native_compose(json.loads(raw.stdout), self.config)
        path = self.compose_path(commit)
        atomic_json(path, output)
        return path

    def inspect_service(self, service):
        require(service in SERVICES, "Unknown PhotoHost service.")
        result = self.docker("ps", "-aq", "--no-trunc", "--filter",
                             "label=com.docker.compose.project=photohost", "--filter",
                             f"label=com.docker.compose.service={service}", "--filter",
                             "label=com.docker.compose.oneoff=False")
        ids = result.stdout.split()
        require(len(ids) <= 1, f"More than one {service}; inspect before continuing.")
        return json.loads(self.docker("inspect", ids[0]).stdout)[0] if ids else None

    def validate_container(self, container, service, *, expected=None, rendered=None):
        labels = container["Config"].get("Labels") or {}
        require(labels.get("com.docker.compose.project") == "photohost"
                and labels.get("com.docker.compose.service") == service
                and labels.get("io.photohost.native-host") == self.config["host_id"]
                and container["HostConfig"]["RestartPolicy"]["Name"] == "no",
                f"{service}: foreign container or daemon-autostart policy.")
        binds = sorted((item["Source"], item["Destination"], item["RW"])
                       for item in container["Mounts"] if item["Type"] == "bind")
        require(all(item["Type"] in {"bind", "tmpfs"} for item in container["Mounts"]),
                f"{service}: unqualified anonymous/named volume.")
        for source, _, _ in binds:
            require(source == str(self.originals) or Path(source).is_relative_to(self.root),
                    f"{service}: unexpected host bind.")
        devices = container["HostConfig"].get("DeviceRequests") or []
        if service == "worker":
            require(any(item.get("Driver") == "nvidia" and item.get("Count") == 1
                        and ["gpu"] in item.get("Capabilities", []) for item in devices),
                    "Worker GPU reservation changed.")
        signature = {"id": container["Id"], "image": container["Image"], "binds": [list(x) for x in binds],
                     "devices": devices}
        if rendered is not None:
            volumes = rendered["services"][service].get("volumes", [])
            wanted = sorted((item["source"], item["target"], not item.get("read_only", False)) for item in volumes)
            require(binds == wanted, f"{service}: actual binds differ from the protected native configuration.")
        if expected is not None:
            require(signature == expected, f"{service}: container/image/bind/GPU identity changed.")
        return signature

    def ledger(self):
        value = read_json(self.state / "desired.json")
        require(value.get("host_id") == self.config["host_id"] and isinstance(value.get("services"), dict)
                and not set(value["services"]) - set(RESUME_ORDER), "Invalid desired-state ledger.")
        require(all(isinstance(entry, dict) and set(entry) == {"running", "container"}
                    and type(entry["running"]) is bool and isinstance(entry["container"], dict)
                    for entry in value["services"].values()), "Invalid desired-state service intent.")
        return value

    def intent(self, service, running):
        require(service in RESUME_ORDER, "One-off services cannot be recorded for boot.")
        ledger = self.ledger()
        previous = ledger["services"].get(service)
        container = self.inspect_service(service)
        if running:
            require(container and container["State"]["Running"], f"{service} did not start.")
            job = self.inherited_job()
            signature = self.validate_container(container, service, rendered=read_json(self.compose_path(job["release"])))
            ledger["services"][service] = {"running": True, "container": signature}
        elif container is not None:
            if previous and previous["container"]["id"] == container["Id"]:
                signature = self.validate_container(container, service, expected=previous["container"])
            else:
                # Only an explicit start after job reconciliation may drain a partially-created native container.
                job = self.inherited_job()
                signature = self.validate_container(container, service, rendered=read_json(self.compose_path(job["release"])))
            ledger["services"][service] = {"running": False, "container": signature}
        elif previous is not None:
            previous["running"] = False
        atomic_json(self.state / "desired.json", ledger)

    def outstanding(self):
        jobs = []
        for path in sorted((self.state / "jobs").glob("*.json")):
            job = read_json(path)
            require(job.get("id") == path.stem and job.get("host_id") == self.config["host_id"],
                    "Malformed native job; do not overwrite or guess.")
            if job.get("state") not in TERMINAL:
                jobs.append(job)
        return jobs

    def window(self):
        value = read_json(self.state / "window.json")
        require(value.get("host_id") == self.config["host_id"] and value.get("state") in {"OPEN", "HOLD"},
                "Native maintenance state is unavailable; not OPEN.")
        return value

    def inherited_job(self):
        job_id = os.environ.get("PHOTOHOST_NATIVE_JOB", "")
        require(ID.fullmatch(job_id), "No native admission job.")
        fd = int(os.environ.get("PHOTOHOST_NATIVE_LEASE_FD", "-1"))
        require(fd >= 20, "No inherited native lease.")
        actual = os.fstat(fd)
        expected = (self.state / "lease").stat()
        require((actual.st_dev, actual.st_ino) == (expected.st_dev, expected.st_ino),
                "Native lease no longer addresses the enrollment inode.")
        fdinfo = Path(f"/proc/self/fdinfo/{fd}").read_text(encoding="ascii")
        require(re.search(r"^lock:.*FLOCK\s+ADVISORY\s+(READ|WRITE)\s", fdinfo, re.M),
                "Native lease is no longer locked.")
        job = read_json(self.state / "jobs" / f"{job_id}.json")
        require(job.get("state") == "running" and job.get("host_id") == self.config["host_id"]
                and job.get("config_hash") == self.config_hash
                and job.get("operation") == os.environ.get("PHOTOHOST_NATIVE_OPERATION"),
                "Changed, finished or foreign native operation.")
        return job

    @contextlib.contextmanager
    def admit(self, operation, *, window_id=None, release=None, ready=True, control_only=False):
        if control_only:
            require(operation in {"stop", "shutdown", "resume"}, "Only stop/resume use control-only admission.")
            self.control_guard()
        else:
            self.guard(ready=ready)
        lease = None
        job = None
        try:
            with locked(self.state / "mutex"):
                state = self.window()
                require(not self.outstanding(), "An outstanding native operation needs reconciliation before another launch.")
                maintenance = window_id is not None
                stopping = operation in {"stop", "shutdown"}
                if maintenance:
                    require(state["state"] == "HOLD" and state.get("id") == window_id
                            and state.get("release") == release and operation in {"start", "stop", "shutdown"},
                            "Maintenance admission must name the exact held window and release.")
                elif not stopping:
                    require(state["state"] == "OPEN", "Maintenance HOLD; no new native operation admitted.")
                protected(self.state / "lease", private=True)
                fd = os.open(self.state / "lease", os.O_RDWR | os.O_NOFOLLOW)
                try:
                    fcntl.flock(fd, (fcntl.LOCK_EX if maintenance or control_only else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                    lease = fcntl.fcntl(fd, fcntl.F_DUPFD, 20)
                finally:
                    os.close(fd)
                job = {"id": uuid.uuid4().hex, "host_id": self.config["host_id"], "operation": operation,
                       "config_hash": self.config_hash, "state": "running", "pid": os.getpid(),
                       "since": now(), "release": release, "window": window_id}
                atomic_json(self.state / "jobs" / f"{job['id']}.json", job)
            yield Job(self, job, lease)
        finally:
            try:
                if job is not None and job["state"] == "running":
                    job.update(state="uncertain", ended_at=now())
                    atomic_json(self.state / "jobs" / f"{job['id']}.json", job)
            finally:
                if lease is not None:
                    os.close(lease)


class Job:
    def __init__(self, host, record, lease):
        self.host, self.record, self.lease = host, record, lease

    def environment(self):
        env = self.host.environment()
        env.update(PHOTOHOST_NATIVE_CONFIG=str(self.host.path), PHOTOHOST_NATIVE_JOB=self.record["id"],
                   PHOTOHOST_NATIVE_OPERATION=self.record["operation"], PHOTOHOST_NATIVE_LEASE_FD=str(self.lease),
                   PHOTOHOST_NATIVE_TOOL=str(Path(__file__).with_name("linux.py")),
                   PHOTOHOST_LOG_ARCHIVE=str(self.host.root / "logs" / "containers"),
                   PHOTOHOST_WORK_ROOT=str(self.host.work))
        return env

    def run(self, args, **kwargs):
        kwargs.setdefault("env", self.environment())
        kwargs["pass_fds"] = (self.lease,)
        return self.host.run(args, **kwargs)

    def finish(self, state="completed", **details):
        require(state in TERMINAL - {"reconciled"}, "Invalid completion outcome.")
        if self.record["operation"] in {"stop", "shutdown", "resume"}:
            self.host.control_guard()
        else:
            self.host.guard(ready=self.record["operation"] in {"start", "publish"})
        if self.record["operation"] in {"verify", "start", "rehydrate", "prepare-previews", "sign-in", "release"}:
            for prefix in ("photohost-native", "photohost-verify"):
                require(not self.host.docker("ps", "-aq", "--filter",
                                             f"name={prefix}-{self.record['id']}-").stdout.strip(),
                        "A named operation container remains; reconcile before recording completion.")
        self.record.update(state=state, ended_at=now(), result=details)
        atomic_json(self.host.state / "jobs" / f"{self.record['id']}.json", self.record)
