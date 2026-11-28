import hashlib
import os
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path

from contracts import original_path, require_originals_marker

# No supported photo format comes close; bounds disk use from a hostile or broken response.
MAX_ORIGINAL_BYTES = 256 * 1024 * 1024


class TooLarge(ValueError):
    pass


def sync_directory(path):
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class BandwidthLimiter:
    def __init__(self, megabits=20, *, sleep=time.sleep, clock=time.monotonic):
        self.rate = max(0, float(megabits)) * 1_000_000 / 8
        self.sleep, self.clock = sleep, clock
        self.lock = threading.Lock()
        self.next_at = 0.0

    def consume(self, size):
        if not self.rate:
            return
        with self.lock:
            now = self.clock()
            start = max(now, self.next_at)
            self.next_at = start + size / self.rate
            delay = self.next_at - now
        if delay > 0:
            self.sleep(delay)


class Store:
    def __init__(self, root, limiter=None):
        self.root = Path(root)
        require_originals_marker(self.root)
        self.staging = self.root / "originals" / ".staging"
        self.staging.mkdir(parents=True, exist_ok=True)
        self.limiter = limiter or BandwidthLimiter()

    def download(self, source, drive_id, item_id):
        path = self.staging / (uuid.uuid4().hex + ".part")
        digest, size = hashlib.sha256(), 0
        try:
            with closing(source.fetch(drive_id, item_id)) as response, path.open("xb") as file:
                for chunk in response.iter_bytes(64 * 1024):
                    size += len(chunk)
                    if size > MAX_ORIGINAL_BYTES:
                        raise TooLarge("OneDrive returned more data than any supported photo")
                    self.limiter.consume(len(chunk))
                    digest.update(chunk)
                    file.write(chunk)
                file.flush()
                os.fsync(file.fileno())
            if not size:
                raise ValueError("OneDrive returned an empty image")
            return path, digest.hexdigest(), size
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    def install(self, temporary, digest, ext):
        target = original_path(digest, ext, self.root)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            if self.hash_file(target) != digest:
                raise RuntimeError("Content-addressed original failed integrity verification")
            temporary.unlink()
        else:
            os.replace(temporary, target)
            sync_directory(target.parent)
            sync_directory(target.parent.parent)
            sync_directory(target.parent.parent.parent)
            sync_directory(self.root)
        return target

    @staticmethod
    def hash_file(path):
        digest = hashlib.sha256()
        with Path(path).open("rb") as file:
            for chunk in iter(lambda: file.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def cleanup_staging(self):
        for path in self.staging.glob("*.part"):
            path.unlink(missing_ok=True)
