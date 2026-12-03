import argparse
import contextlib
import json
import logging
import os
import signal
import threading
from pathlib import Path

from contracts import connect, data_root, require_originals_marker, transaction, utcnow

from .governor import low_priority
from .pipeline import Worker, queue_missing_thumbnails


@contextlib.contextmanager
def worker_lock(root):
    directory = Path(root) / "derived"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "worker.lock").open("a+b") as lock:
        lock.seek(0, os.SEEK_END)
        if lock.tell() == 0:
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("Another worker already holds the store lock") from exc
        try:
            yield
        finally:
            lock.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def pulse(stop, db_path):
    db = connect("worker", db_path)
    try:
        while not stop.wait(15):
            try:
                with transaction(db):
                    db.execute("UPDATE service_status SET heartbeat_at=? WHERE service='worker'", (utcnow(),))
            except Exception:
                logging.getLogger(__name__).exception("Worker heartbeat update failed")
    finally:
        db.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Offline versioned photo processing worker")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Perform one bounded stage-first pass, then exit")
    mode.add_argument("--queue-missing-thumbnails", action="store_true",
                      help="With writers stopped, requeue omitted previews only; do not process any stages")
    parser.add_argument("--retry-failed", action="store_true", help="Reset exhausted/backed-off failures before processing")
    parser.add_argument("--root", type=Path, default=data_root())
    parser.add_argument("--db", type=Path)
    parser.add_argument("--device", default=os.environ.get("PHOTOHOST_DEVICE", "cpu"), choices=("cpu", "cuda"))
    parser.add_argument("--batch-size", type=int, default=100)
    args = parser.parse_args(argv)
    if args.batch_size <= 0:
        parser.error("--batch-size must be positive")
    if args.queue_missing_thumbnails and args.retry_failed:
        parser.error("--queue-missing-thumbnails cannot reset unrelated failures")
    db_path = args.db or args.root / "db" / "photos.sqlite"
    require_originals_marker(args.root)
    low_priority()
    stop = threading.Event()
    def shutdown(signum, frame):
        stop.set()
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    with worker_lock(args.root):
        db = connect("worker", db_path)
        if args.queue_missing_thumbnails:
            try:
                print(json.dumps(queue_missing_thumbnails(db, args.root)))
                return 0
            finally:
                db.close()
        worker = Worker(db=db, root=args.root, device=args.device, batch_size=args.batch_size,
                        tolerate_heartbeat_contention=not args.once)
        worker.recover()
        if args.retry_failed:
            worker.retry_failed()
        heartbeat = threading.Thread(target=pulse, args=(stop, db_path), daemon=True)
        heartbeat.start()
        try:
            while not stop.is_set():
                outcome = worker.cycle()
                if args.once:
                    print(json.dumps(outcome))
                    return 1 if outcome["failed"] or outcome.get("shadow_errors") or outcome.get("replay_errors") else 0
                # Yielded work is sampled again in one minute; newly available work is checked promptly.
                status = db.execute("SELECT state FROM service_status WHERE service='worker'").fetchone()
                stop.wait(60 if status and status[0] == "paused" else 1 if any(outcome.values()) else 15)
        finally:
            stop.set()
            heartbeat.join(timeout=20)
            worker.models.release()
            db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
