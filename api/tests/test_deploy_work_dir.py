"""deploy/work-dir.sh hands out D: directories for experiment data and never falls back to the distro disk."""
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt" or shutil.which("sh") is None, reason="requires sh on Linux")

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "work-dir.sh"


def run(root, name):
    return subprocess.run(["sh", str(SCRIPT), name], env={**os.environ, "PHOTOHOST_WORK_ROOT": str(root)},
                          capture_output=True, text=True)


def marked(root):
    root.mkdir(parents=True, exist_ok=True)
    (root / ".photohost-work-root").write_text("")
    return root


def other_device_dir():
    root_device = os.stat("/").st_dev
    for base in ("/dev/shm", "/run", tempfile.gettempdir()):
        if os.path.isdir(base) and os.access(base, os.W_OK) and os.stat(base).st_dev != root_device:
            return Path(tempfile.mkdtemp(dir=base))
    pytest.skip("no writable directory on a device other than /")


def test_returns_and_creates_a_named_directory_on_the_marked_root():
    base = other_device_dir()
    try:
        root = marked(base / "work")
        result = run(root, "recognition-improvement")
        assert result.returncode == 0, result.stderr
        assert result.stdout == f"{root}/recognition-improvement\n"
        assert (root / "recognition-improvement").is_dir()
    finally:
        shutil.rmtree(base)


def test_refuses_an_unmounted_root_without_creating_anything(tmp_path):
    root = tmp_path / "mnt" / "d" / "PhotoHost" / "work"
    result = run(root, "app-optimization")
    assert result.returncode == 1
    assert "not writing experiment data to C:" in result.stderr
    assert not root.exists()


def test_refuses_a_marked_root_on_the_system_disk():
    if os.stat("/").st_dev != os.stat(tempfile.gettempdir()).st_dev:
        pytest.skip("the temporary directory is not on the root device")
    root = marked(Path(tempfile.mkdtemp()) / "work")
    try:
        result = run(root, "app-optimization")
        assert result.returncode == 1
        assert not (root / "app-optimization").exists()
    finally:
        shutil.rmtree(root.parent)


@pytest.mark.parametrize("name", ["", "..", ".hidden", "a/b", "../originals", "a b"])
def test_rejects_names_that_are_not_a_single_plain_directory(tmp_path, name):
    result = run(marked(tmp_path / "work"), name)
    assert result.returncode == 2
    assert list((tmp_path / "work").iterdir()) == [tmp_path / "work" / ".photohost-work-root"]
