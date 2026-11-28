import os
import subprocess
from pathlib import Path

import pytest

from deploy.adopt_env import attest, read_legacy

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"


def services():
    rows = []
    for service in ("api", "worker", "sync", "web"):
        hosts = "localhost,127.0.0.1,::1,10.0.0.1" + (",fixture.ts.net" if service == "api" else "")
        rows.append({"Name": f"/fixture-{service}-1", "State": {"Running": True},
                     "Config": {"Labels": {"com.docker.compose.service": service, "com.docker.compose.project": "fixture",
                                           "com.docker.compose.oneoff": "False"},
                                "Env": [f"PHOTOHOST_ALLOWED_HOSTS={hosts}", "TZ=Europe/Lisbon", "PHOTOHOST_CLIENT_ID="]},
                     "HostConfig": {"NanoCpus": 2_000_000_000, "Memory": 6 * 1024**3,
                                    "PortBindings": {"8080/tcp": [{"HostIp": "0.0.0.0", "HostPort": "80"}]}}})
    return rows


LEGACY = "PHOTOHOST_TZ=Europe/Lisbon\nPHOTOHOST_ALLOWED_HOSTS=localhost,127.0.0.1,::1,10.0.0.1\n"


def test_legacy_config_reconstructed_from_matching_services_only():
    assert sorted(attest(services(), "fixture", "fixture.ts.net", LEGACY).splitlines()) == sorted(LEGACY.splitlines())
    for text in (LEGACY + "OTHER=value\n", LEGACY + LEGACY, LEGACY.replace("10.0.0.1", "127.0.0.1")):
        with pytest.raises(ValueError):
            attest(services(), "fixture", "fixture.ts.net", text)
    rows = services()
    rows[1]["Config"]["Env"].append("TZ=UTC")
    with pytest.raises(ValueError):
        attest(rows, "fixture", "fixture.ts.net", LEGACY)
    with pytest.raises(ValueError):
        attest(services()[:-1], "fixture", "fixture.ts.net", LEGACY)


@pytest.mark.skipif(os.name == "nt" or os.getuid() != 0, reason="Linux root-owned fixture")
def test_protected_canonical_wins_and_links_are_not_interpreted(tmp_path):
    legacy = tmp_path / "app"
    legacy.mkdir()
    legacy.chmod(0o777)
    entry = legacy / ".env"
    canonical = tmp_path / ".env"
    canonical.write_text("PHOTOHOST_PORT=8181\n")
    canonical.chmod(0o600)
    entry.symlink_to(canonical)
    with pytest.raises(OSError):
        read_legacy(entry)
    env = {**os.environ, "WSL_DISTRO_NAME": "photohost"}
    script = (DEPLOY / "canonical-env.sh").read_text().replace("root=/srv/photohost", f'root="{tmp_path}"')
    helper = tmp_path / "canonical-env.sh"
    helper.write_text(script)
    subprocess.run(["bash", "-c", 'set -eu; root=$1; source "$2"; prepare_env', "_", str(tmp_path), str(helper)],
                   env=env, check=True)
    assert canonical.read_text() == "PHOTOHOST_PORT=8181\n"
    subprocess.run(["bash", str(helper), "add-lan-host", "10.0.0.2"], env=env, check=True)
    assert canonical.read_text().splitlines()[-1].endswith("localhost,127.0.0.1,::1,10.0.0.2")
    canonical.unlink()
    entry.unlink()
    entry.write_text("PHOTOHOST_PORT=80\n")
    entry.chmod(0o600)
    canonical.symlink_to(entry)
    assert subprocess.run(["bash", str(helper), "add-lan-host", "10.0.0.2"], env=env).returncode != 0
    assert entry.read_text() == "PHOTOHOST_PORT=80\n"
