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
    keyed = re.findall(r"Image = '([^']+)'", (DEPLOY / "PhotoHostVerify.ps1").read_text())
    runner = (DEPLOY / "verify.sh").read_text()
    assert keyed == [re.search(rf"^{name}_image=(\S+)$", runner, re.M).group(1) for name in ("python", "browser", "python")]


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
