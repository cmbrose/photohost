"""Deterministic round-robin test sharding for deploy/verify.sh.

PHOTOHOST_SHARD=<index>/<count> (0-based) keeps every count-th collected test.
Fixtures in this repository are function-scoped, so tests are independent of their shard.
"""

import os


def pytest_collection_modifyitems(config, items):
    spec = os.environ.get("PHOTOHOST_SHARD")
    if not spec:
        return
    index, count = (int(part) for part in spec.split("/"))
    if not 0 <= index < count:
        raise ValueError(f"PHOTOHOST_SHARD must be <index>/<count> with 0 <= index < count, got {spec!r}")
    kept = items[index::count]
    kept_ids = {id(item) for item in kept}
    config.hook.pytest_deselected(items=[item for item in items if id(item) not in kept_ids])
    items[:] = kept
