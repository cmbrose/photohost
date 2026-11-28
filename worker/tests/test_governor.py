from worker.__main__ import worker_lock
from worker.governor import Governor

import pytest


def test_load_yield_and_duty_cycle():
    slept = []
    statuses = []
    governor = Governor(load_probe=lambda gpu: (.9, .8), sleep=slept.append)
    assert not governor.allowed("metadata", {}, "cpu")
    assert not governor.allowed("embed", {}, "cuda")
    governor.probe = lambda gpu: (.1, .1)
    assert governor.allowed("embed", {}, "cuda")
    governor.rest("embed", {"limits.gpu_duty_cycle": .5}, "cuda", 3, lambda *args: statuses.append(args))
    assert slept == [3]
    assert statuses[0][0] == "throttled"
    governor.rest("metadata", {"limits.cpu_duty_cycle": .8}, "cpu", 4, lambda *args: None)
    assert slept[-1] == pytest.approx(1)
    assert governor.full_speed({"limits.full_speed_hours": "00-00"})
    assert not governor.full_speed({"limits.full_speed_hours": "35-39"})


def test_store_lock_prevents_second_worker(store):
    root, *_ = store
    with worker_lock(root):
        with pytest.raises(RuntimeError, match="Another worker"):
            with worker_lock(root):
                pass
    with worker_lock(root):
        pass
