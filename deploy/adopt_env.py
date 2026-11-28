"""Reconstruct the narrowly supported legacy config from running services, not legacy text."""
import json
import os
import re
import stat
import sys

DEFAULT_HOSTS = "localhost,127.0.0.1,::1"


def attest(containers, project, tailnet, legacy):
    observed = {}
    for row in containers:
        labels = row["Config"]["Labels"]
        service = labels["com.docker.compose.service"]
        if (service in observed or row["Name"] != f"/{project}-{service}-1" or not row["State"]["Running"]
                or labels.get("com.docker.compose.project") != project
                or labels.get("com.docker.compose.oneoff") != "False"):
            raise ValueError
        observed[service] = row
    if set(observed) != {"api", "worker", "sync", "web"}:
        raise ValueError

    def effective(service, key):
        found = [s.partition("=")[2] for s in observed[service]["Config"]["Env"] if s.startswith(key + "=")]
        if len(found) != 1:
            raise ValueError
        return found[0]

    hosts = effective("worker", "PHOTOHOST_ALLOWED_HOSTS")
    zone = effective("worker", "TZ")
    if (not re.fullmatch(r"[a-zA-Z0-9.,:\[\]_-]+", hosts) or not re.fullmatch(r"[A-Za-z0-9_+/-]+", zone)
            or effective("sync", "PHOTOHOST_ALLOWED_HOSTS") != hosts
            or effective("api", "PHOTOHOST_ALLOWED_HOSTS") != hosts + ("," + tailnet if tailnet else "")
            or any(effective(s, "PHOTOHOST_CLIENT_ID") for s in ("api", "sync", "worker"))
            or observed["worker"]["HostConfig"]["NanoCpus"] != 2_000_000_000
            or observed["worker"]["HostConfig"]["Memory"] != 6 * 1024**3
            or observed["web"]["HostConfig"]["PortBindings"] != {
                "8080/tcp": [{"HostIp": "0.0.0.0", "HostPort": "80"}]}):
        raise ValueError
    values = {}
    for line in legacy.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or key not in {"PHOTOHOST_ALLOWED_HOSTS", "PHOTOHOST_TZ"} or key in values:
            raise ValueError
        values[key] = value
    if values.get("PHOTOHOST_ALLOWED_HOSTS", DEFAULT_HOSTS) != hosts or values.get("PHOTOHOST_TZ", "UTC") != zone:
        raise ValueError
    return f"PHOTOHOST_ALLOWED_HOSTS={hosts}\nPHOTOHOST_TZ={zone}\n"


def read_legacy(path):
    # Open only the entry in the read-only directory bind, never a link or FIFO.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid or st.st_nlink != 1 or stat.S_IMODE(st.st_mode) != 0o600):
            raise ValueError
        raw = file.read(8193)
        if len(raw) > 8192:
            raise ValueError
        return raw.decode("ascii")


if __name__ == "__main__":
    try:
        print(attest(json.load(sys.stdin), sys.argv[1], sys.argv[2], read_legacy("/legacy/.env")), end="")
    except (ValueError, KeyError, TypeError, OSError):
        sys.exit("Cannot attest legacy settings. Supply a protected canonical .env from a trusted source; values not logged.")
