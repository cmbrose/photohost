"""Exercise the actual collector against isolated command fixtures; never contact a Docker daemon."""
import os
import subprocess
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "window-inventory.sh"
CID = "a" * 64
OTHER = "b" * 64


def collect(tmp_path, mode):
    root = tmp_path / "host"
    root.mkdir()
    (root / "deployed-commit").write_text("1" * 40 + "\n")
    docker = tmp_path / "commands.bash"
    docker.write_text("""docker() (
set -eu
case "$1" in
    compose) [[ ${!#} != worker ]] || echo "$CID" ;;
    ps) echo "$CID running"
        case "$MODE" in raw) echo "$OTHER running";; late) [[ ! -f "$SEEN" ]] || echo "$OTHER created"; touch "$SEEN";; esac ;;
    inspect) [[ $MODE != broken ]] || exit 7
        if [[ $3 == *oneoff* ]]; then [[ $MODE == impostor ]] && echo True || echo False
        else echo '[{"Source":"/fixture/db","RW":true}]'; fi ;;
    top) echo '123 1 S python' ;;
    *) exit 99 ;;
esac
)
ps() { [[ $* == '-eo pid,ppid,stat,comm' ]] && echo '12 1 S dockerd'; }
findmnt() { echo '/fixture ext4'; }
""")
    env = dict(os.environ, BASH_ENV=str(docker), WSL_DISTRO_NAME="photohost",
               MODE=mode, CID=CID, OTHER=OTHER, SEEN=str(tmp_path / "seen"))
    for subdir in ("db", "originals", "derived", "models"):
        (root / subdir).mkdir()
    script = SCRIPT.read_text().replace("root=/srv/photohost\n", f"root='{root}'\n")
    return subprocess.run(["bash", "-s"], input=script, env=env, text=True, capture_output=True, timeout=15)


@pytest.mark.parametrize("mode,block", [("normal", None), ("raw", "is running (unowned)"),
                                         ("late", "inventory changed during inspection")])
def test_snapshot_classifies_runtime_not_future_admission(tmp_path, mode, block):
    result = collect(tmp_path, mode)
    assert result.returncode == 0, result.stderr
    assert f"CONTAINER {CID} running worker" in result.stdout
    assert "123 1 S python" in result.stdout and "/fixture/db" in result.stdout
    assert "STORE originals" in result.stdout and result.stdout.endswith("END runtime inventory\n")
    if block:
        assert "BLOCK " in result.stdout and block in result.stdout
    else:
        assert "BLOCK " not in result.stdout


def test_uninspectable_container_is_not_an_empty_inventory(tmp_path):
    result = collect(tmp_path, "broken")
    assert result.returncode == 7 and "END runtime inventory" not in result.stdout


def test_oneoff_returned_by_compose_is_not_a_serving_singleton(tmp_path):
    result = collect(tmp_path, "impostor")
    assert result.returncode == 0 and f"BLOCK container {CID} is running (unowned)" in result.stdout
