import os
import subprocess
import time
from datetime import datetime

import psutil


def low_priority():
    process = psutil.Process()
    try:
        process.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10)
        if hasattr(process, "ionice"):
            if os.name == "nt":
                process.ionice(psutil.IOPRIO_LOW)
            else:
                process.ionice(psutil.IOPRIO_CLASS_IDLE)
    except (psutil.Error, OSError):
        pass


def probe(gpu=False):
    cpu = psutil.cpu_percent(interval=0.1) / 100
    usage = 0.0
    if gpu:
        try:
            output = subprocess.run(
                ["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=5, check=True)
            usage = max(float(line) for line in output.stdout.splitlines()) / 100
        except (OSError, ValueError, subprocess.SubprocessError):
            usage = 1.0  # Unknown GPU load yields rather than starving another process.
    return cpu, usage


def fraction(value):
    value = float(value)
    return min(1.0, max(0.0, value / 100 if value > 1 else value))


class Governor:
    def __init__(self, *, load_probe=probe, sleep=time.sleep, monotonic=time.monotonic):
        self.probe, self.sleep, self.monotonic = load_probe, sleep, monotonic

    def full_speed(self, settings):
        hours = settings.get("limits.full_speed_hours")
        if not hours:
            return False
        try:
            if isinstance(hours, str):
                start, end = [int(v.split(":")[0]) for v in hours.split("-")]
            elif isinstance(hours, dict):
                start, end = int(str(hours["start"]).split(":")[0]), int(str(hours["end"]).split(":")[0])
            else:
                start, end = hours
            start, end = int(start), int(end)
            if not (0 <= start <= 23 and 0 <= end <= 23):
                return False
            if start == end:
                return True
            hour = datetime.now().hour
            return start <= hour < end if start <= end else hour >= start or hour < end
        except (ValueError, KeyError, TypeError):
            return False

    def allowed(self, stage, settings, device):
        if self.full_speed(settings):
            return True
        gpu = stage in ("embed", "faces") and device.startswith("cuda")
        cpu_load, gpu_load = self.probe(gpu)
        return (cpu_load < fraction(settings.get("limits.yield_cpu_load", .7))
                and (not gpu or gpu_load < fraction(settings.get("limits.yield_gpu_util", .3))))

    def rest(self, stage, settings, device, elapsed, heartbeat):
        if self.full_speed(settings):
            return
        key = "limits.gpu_duty_cycle" if stage in ("embed", "faces") and device.startswith("cuda") else "limits.cpu_duty_cycle"
        duty = max(.01, fraction(settings.get(key, .5 if "gpu" in key else .8)))
        remaining = max(0, elapsed * (1 / duty - 1))
        while remaining > 0:
            heartbeat("throttled", {"stage": stage, "sleep_seconds": remaining})
            delay = min(remaining, 30)
            self.sleep(delay)
            remaining -= delay
