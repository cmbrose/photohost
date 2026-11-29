import importlib.util
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"


def load_shard_plugin():
    spec = importlib.util.spec_from_file_location("pytest_shard", DEPLOY / "pytest_shard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_verification_images_match_between_key_and_runner():
    # The images are part of each suite's cache key, so the key and the runner must name the same ones.
    keyed = re.findall(r"^\s*Image = '([^']+)'", (DEPLOY / "PhotoHostVerify.ps1").read_text(), re.M)
    runner = (DEPLOY / "verify.sh").read_text()
    assert keyed == [re.search(rf"^{name}_image=(\S+)$", runner, re.M).group(1) for name in ("python", "browser", "python")]


def test_native_compiler_identity_matches_packaging_runner_and_cache_key():
    keyed = re.search(r"CompilerImage = '([^']+)'", (DEPLOY / "PhotoHostVerify.ps1").read_text()).group(1)
    runner = re.search(r"^compiler_image=(\S+)$", (DEPLOY / "verify.sh").read_text(), re.M).group(1)
    packaging = re.search(r"^FROM (\S+) AS schema-preflight$", (DEPLOY.parent / "Dockerfile").read_text(), re.M).group(1)
    assert keyed == runner == packaging


@pytest.mark.parametrize("path, keyed", [
    ("deploy/nginx.conf", True), ("deploy/maintenance/public/index.html", True), ("deploy/maintenance/public/sw.js", True),
    ("api/tests/browser_server.py", True), ("deploy/start.sh", False), ("deploy/unavailable.sh", False),
    ("deploy/bridge-admission.mjs", True), ("deploy/bridge-admission.test.mjs", True),
])
def test_browser_suite_key_covers_the_files_the_browser_tests_serve(path, keyed):
    # browser_server.py reads the proxy configuration and maintenance page from disk; editing them must rerun the suite.
    exclude = re.search(r"browser = @\{.*?Exclude = '([^']+)'", (DEPLOY / "PhotoHostVerify.ps1").read_text(), re.S).group(1)
    assert (re.search(exclude, path) is None) is keyed


@pytest.mark.parametrize("path, keyed", [
    ("deploy/Stop-PhotoHost.ps1", True), ("deploy/Set-PhotoHostMaintenance.ps1", True),
    ("deploy/Start-PhotoHost.ps1", True), ("deploy/Start-PhotoHostOnBoot.ps1", True),
    ("deploy/Register-PhotoHostStartup.ps1", False), ("deploy/Test-PhotoHostTree.ps1", False),
])
def test_python_suite_key_covers_the_operator_scripts_its_tests_execute(path, keyed):
    # test_maintenance_page.py extracts and runs the shell in the first two; the startup tests read the readiness probe
    # from the next two. Editing one must not reuse a stale pass.
    exclude = re.search(r"python = @\{.*?Exclude = '([^']+)'", (DEPLOY / "PhotoHostVerify.ps1").read_text(), re.S).group(1)
    assert (re.search(exclude, path) is None) is keyed


@pytest.mark.parametrize("count", [1, 3, 4])
def test_shards_partition_the_collected_tests(monkeypatch, count):
    plugin = load_shard_plugin()
    seen = []
    for index in range(count):
        monkeypatch.setenv("PHOTOHOST_SHARD", f"{index}/{count}")
        items, deselected = list(range(10)), []
        config = SimpleNamespace(hook=SimpleNamespace(pytest_deselected=lambda items, bucket=deselected: bucket.extend(items)))
        plugin.pytest_collection_modifyitems(config, items)
        assert sorted(items + deselected) == list(range(10))
        seen += items
    assert sorted(seen) == list(range(10))


def test_shard_spec_must_name_a_valid_index(monkeypatch):
    monkeypatch.setenv("PHOTOHOST_SHARD", "4/4")
    with pytest.raises(ValueError):
        load_shard_plugin().pytest_collection_modifyitems(SimpleNamespace(), [])
