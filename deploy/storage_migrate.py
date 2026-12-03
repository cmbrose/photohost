#!/usr/bin/env python3
"""Copy, verify and mark the content-addressed originals store (standard library only).

Originals are named ``<hh>/<hh>/<sha256>.<ext>``: the file name is the SHA-256 of the
bytes, so a copy can be verified without the source and any file can be re-copied or
skipped safely. Nothing here deletes from the source; ``copy`` never overwrites a
destination file that already has the right size.

    copy    SRC DST   throttled, resumable, atomic (staging file + rename); safe to repeat.
                      --manifest FILE lists every file this run wrote.
    verify  SRC DST   counts, sizes and SHA-256 of every destination file, optionally vs the DB.
                      --names FILE re-hashes only the files a copy run listed.
    mark    DST       create the marker that tells services this directory is the real store

Copied bytes are hashed on the way in (and must equal the file name), then read back from
the destination by ``verify``. Reads ask the kernel to drop the pages they touched, so a
verify is not just a re-read of the page cache.
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# Keep in sync with contracts.store.ORIGINALS_MARKER and deploy/storage.sh.
MARKER = ".photohost-originals"
STAGING = ".staging"
MIGRATION_ID = ".photohost-migration-id"
NAME = re.compile(r"^([0-9a-f]{64})\.(jpg|heic|png|webp)$")
CHUNK = 1024 * 1024


class SourceCorrupt(Exception):
    pass


class Limiter:
    """Shared token bucket so several copy threads stay under one byte rate."""

    def __init__(self, megabytes_per_second, *, sleep=time.sleep, clock=time.monotonic):
        self.rate = max(0.0, float(megabytes_per_second)) * 1_000_000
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


def scan(root, *, unexpected=None, external=False):
    """Inventory canonical originals. Strict audits also account for every other entry."""
    found = {}
    root = Path(root)
    with os.scandir(root) as tops:
        for top in sorted(tops, key=lambda e: e.name):
            if not re.fullmatch("[0-9a-f]{2}", top.name) or not top.is_dir(follow_symlinks=False):
                if unexpected is not None:
                    if top.name == STAGING and top.is_dir(follow_symlinks=False):
                        with os.scandir(top.path) as parts:
                            unexpected.extend(f"{STAGING}/{part.name}" for part in parts)
                    elif top.name == MARKER and top.is_file(follow_symlinks=False):
                        marker = json.loads(Path(top.path).read_text())
                        if not (marker.get("store") == "photohost-originals" and
                                (external or marker.get("layout") == "distro")):
                            unexpected.append(top.name)
                    elif not (external and top.name == MIGRATION_ID and top.is_file(follow_symlinks=False)
                              and re.fullmatch("[0-9a-f]{32}\n", Path(top.path).read_text())):
                        unexpected.append(top.name)
                continue
            with os.scandir(top.path) as mids:
                for mid in sorted(mids, key=lambda e: e.name):
                    if not re.fullmatch("[0-9a-f]{2}", mid.name) or not mid.is_dir(follow_symlinks=False):
                        if unexpected is not None:
                            unexpected.append(f"{top.name}/{mid.name}")
                        continue
                    with os.scandir(mid.path) as files:
                        for entry in files:
                            match = NAME.fullmatch(entry.name)
                            if (match and entry.name[:2] == top.name and entry.name[2:4] == mid.name
                                    and entry.is_file(follow_symlinks=False)):
                                found[entry.name] = entry.stat(follow_symlinks=False).st_size
                            elif unexpected is not None:
                                unexpected.append(f"{top.name}/{mid.name}/{entry.name}")
    return found


def location(root, name):
    return Path(root) / name[:2] / name[2:4] / name


def drop_cache(descriptor):
    try:
        os.posix_fadvise(descriptor, 0, 0, os.POSIX_FADV_DONTNEED)
    except (AttributeError, OSError):
        pass


def read_names(path):
    """Names listed one per line by ``copy --manifest``; anything else is an error."""
    names = []
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            if not NAME.fullmatch(line):
                raise ValueError(f"{path}:{number}: not an original file name")
            names.append(line)
    return sorted(set(names))


def copy_one(source, destination, name, size, limiter):
    target = location(destination, name)
    try:
        if target.stat().st_size == size:
            return "skipped", 0
    except FileNotFoundError:
        pass
    staging = Path(destination) / STAGING
    staging.mkdir(parents=True, exist_ok=True)
    part = staging / f"migrate-{uuid.uuid4().hex}.part"
    digest = hashlib.sha256()
    try:
        with location(source, name).open("rb") as reader, part.open("xb") as writer:
            while chunk := reader.read(CHUNK):
                limiter.consume(len(chunk))
                digest.update(chunk)
                writer.write(chunk)
            writer.flush()
            os.fsync(writer.fileno())
            drop_cache(writer.fileno())
            drop_cache(reader.fileno())
        if digest.hexdigest() != name[:64]:
            raise SourceCorrupt(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(part, target)
    finally:
        part.unlink(missing_ok=True)
    return "copied", size


def wait_for_headroom(max_load, sleep=time.sleep, load=os.getloadavg):
    waited = 0.0
    while max_load and load()[0] > max_load:
        sleep(5)
        waited += 5
    return waited


def copy(source, destination, *, megabytes_per_second=60, workers=2, max_load=0.0,
         report=lambda line: None, sleep=time.sleep, limit=None, progress_seconds=30, manifest=None):
    started = time.monotonic()
    limiter = Limiter(megabytes_per_second, sleep=sleep)
    listing = scan(source)
    names = sorted(listing)[:limit]
    Path(destination).mkdir(parents=True, exist_ok=True)
    result = {"source_files": len(listing), "source_bytes": sum(listing.values()),
              "copied": 0, "skipped": 0, "copied_bytes": 0, "corrupt_source": [], "errors": []}
    lock = threading.Lock()
    last = [started]
    # Appended as each file lands, so an interrupted run still leaves a usable list.
    listed = open(manifest, "a", encoding="utf-8") if manifest else None

    def work(name):
        wait_for_headroom(max_load, sleep)
        try:
            state, written = copy_one(source, destination, name, listing[name], limiter)
        except SourceCorrupt:
            with lock:
                result["corrupt_source"].append(name)
            return
        except FileNotFoundError:
            # Removed from the source (purged) after the scan; nothing to preserve.
            with lock:
                result["skipped"] += 1
            return
        except OSError as error:
            with lock:
                result["errors"].append(f"{name}: {error}")
            return
        with lock:
            result[state] += 1
            result["copied_bytes"] += written
            if state == "copied" and listed:
                listed.write(name + "\n")
                listed.flush()
            now = time.monotonic()
            if now - last[0] >= progress_seconds:
                last[0] = now
                done = result["copied"] + result["skipped"]
                report(f"{done}/{len(names)} files, {result['copied_bytes'] / 1e9:.1f} GB copied, "
                       f"{result['copied_bytes'] / 1e6 / max(now - started, 1e-9):.1f} MB/s")

    try:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            list(pool.map(work, names))
    finally:
        if listed:
            listed.flush()
            os.fsync(listed.fileno())
            listed.close()
    os.sync()
    result["seconds"] = round(time.monotonic() - started, 1)
    return result


def hash_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as file:
        while chunk := file.read(CHUNK):
            digest.update(chunk)
        drop_cache(file.fileno())
    return digest.hexdigest()


def database_originals(path, *, read_rows=None):
    query = "SELECT sha256, ext, bytes FROM photos WHERE original_state = 'present'"
    db = None
    try:
        if read_rows is None:
            db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
            rows = db.execute(query)
        else:
            rows = read_rows(path, query)
        return {f"{sha}.{ext}": size for sha, ext, size in rows}
    finally:
        if db is not None:
            db.close()


def verify(destination, *, source=None, database=None, workers=4, rehash=True, names=None,
           capture=None, retained=None, report=lambda line: None, progress_seconds=30,
           database_read_rows=None):
    """``names`` (from ``copy --manifest``) limits the re-hash to files written since the last full one."""
    started = time.monotonic()
    audit = capture is not None or retained is not None
    if audit and (not source or not database or os.path.samefile(source, destination)):
        raise ValueError("A retained inventory needs distinct source and destination stores and a database")
    if retained is not None and (not rehash or names is not None or capture is not None):
        raise ValueError("Retained-copy verification requires a full checksum pass")
    unknown_live, unknown_source = [], []
    found = scan(destination, unexpected=unknown_live if audit else None, external=True)
    problems = {"missing_from_destination": [], "size_differs_from_source": [],
                "hash_mismatch": [], "unreadable": [], "database_missing": [],
                "database_size_differs": []}
    to_hash = sorted(found)
    if names is not None:
        listed = read_names(names)
        problems["missing_from_destination"] += [n for n in listed if n not in found]
        to_hash = [n for n in listed if n in found]
    notes = {"extra_vs_source": [], "extra_vs_database": []}
    if source is not None:
        origin = scan(source, unexpected=unknown_source if audit else None)
        problems["missing_from_destination"] += sorted(set(origin) - set(found))
        problems["size_differs_from_source"] += sorted(n for n in set(origin) & set(found) if origin[n] != found[n])
        notes["extra_vs_source"] = sorted(set(found) - set(origin))
    if database is not None:
        wanted = database_originals(database, read_rows=database_read_rows)
        problems["database_missing"] = sorted(set(wanted) - set(found))
        problems["database_size_differs"] = sorted(n for n in set(wanted) & set(found) if wanted[n] != found[n])
        notes["extra_vs_database"] = sorted(set(found) - set(wanted))
    if audit:
        problems.update(unrecognized_destination=unknown_live, unrecognized_source=unknown_source,
                        not_in_database=notes["extra_vs_database"])
        if capture is not None:
            problems["not_in_original_store"] = notes["extra_vs_source"]
        else:
            saved = set(read_names(retained))
            problems["retained_inventory_changed"] = sorted(saved.symmetric_difference(origin))
    hashed = [0]
    lock = threading.Lock()
    last = [started]

    def check(name):
        try:
            ok = hash_file(location(destination, name)) == name[:64]
            if retained is not None and name in origin:
                ok = hash_file(location(source, name)) == name[:64] and ok
        except OSError:
            with lock:
                problems["unreadable"].append(name)
            return
        with lock:
            hashed[0] += 1
            if not ok:
                problems["hash_mismatch"].append(name)
            now = time.monotonic()
            if now - last[0] >= progress_seconds:
                last[0] = now
                report(f"hashed {hashed[0]}/{len(to_hash)} files")

    if rehash:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            list(pool.map(check, to_hash))
    if retained is not None:
        # A concurrent ingest/purge can make a correct comparison stale during a long hash pass.
        unknown_after = []
        if (scan(destination, unexpected=unknown_after, external=True) != found
                or scan(source, unexpected=unknown_after) != origin or unknown_after
                or database_originals(database, read_rows=database_read_rows) != wanted):
            problems["inventory_changed_during_hash"] = ["retry"]
    if capture is not None and not any(problems.values()):
        Path(capture).write_text("".join(n + "\n" for n in sorted(origin)), encoding="ascii")
    summary = {
        "destination_files": len(found), "destination_bytes": sum(found.values()),
        "hashed": hashed[0], "hash_scope": "none" if not rehash else "listed" if names is not None else "all",
        "seconds": round(time.monotonic() - started, 1),
        **{key: len(value) for key, value in problems.items()},
        **{key: len(value) for key, value in notes.items()},
        "examples": {key: value[:5] for key, value in {**problems, **notes}.items() if value},
    }
    if source is not None:
        summary["source_files"], summary["source_bytes"] = len(origin), sum(origin.values())
    if database is not None:
        summary["database_files"], summary["database_bytes"] = len(wanted), sum(wanted.values())
    summary["ok"] = not any(problems.values())
    return summary


def mark(destination, store_id=None):
    path = Path(destination) / MARKER
    payload = {"store": "photohost-originals", "id": store_id or uuid.uuid4().hex,
               "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        with path.open("x", encoding="utf-8") as file:
            file.write(json.dumps(payload) + "\n")
            file.flush()
            os.fsync(file.fileno())
    except FileExistsError:
        return {"marker": "exists", "path": str(path)}
    return {"marker": "created", "path": str(path), **payload}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("copy")
    one.add_argument("--src", required=True)
    one.add_argument("--dst", required=True)
    one.add_argument("--max-mbps", type=float, default=60, help="aggregate MB/s cap (0 = unlimited)")
    one.add_argument("--workers", type=int, default=2)
    one.add_argument("--max-load", type=float, default=0, help="pause while the 1-minute load exceeds this")
    one.add_argument("--limit", type=int, default=None, help="copy only the first N files (testing)")
    one.add_argument("--manifest", help="append the name of every file this run writes to FILE")
    two = commands.add_parser("verify")
    two.add_argument("--dst", required=True)
    two.add_argument("--src")
    two.add_argument("--db", help="SQLite database to compare against (opened read-only)")
    two.add_argument("--workers", type=int, default=4)
    two.add_argument("--no-hash", action="store_true", help="counts and sizes only")
    two.add_argument("--names", help="re-hash only the files listed in this copy --manifest file")
    two.add_argument("--capture", help="save the exact quiesced source inventory after successful cutover checks")
    two.add_argument("--retained", help="audit both stores against this cutover inventory and the current database")
    three = commands.add_parser("mark")
    three.add_argument("--dst", required=True)
    three.add_argument("--store-id")
    args = parser.parse_args(argv)

    def report(line):
        print(line, flush=True)

    if args.command == "copy":
        result = copy(args.src, args.dst, megabytes_per_second=args.max_mbps, workers=args.workers,
                      max_load=args.max_load, report=report, limit=args.limit, manifest=args.manifest)
        failed = bool(result["errors"] or result["corrupt_source"])
    elif args.command == "verify":
        result = verify(args.dst, source=args.src, database=args.db, workers=args.workers,
                        rehash=not args.no_hash, names=args.names, capture=args.capture, retained=args.retained,
                        report=report)
        failed = not result["ok"]
    else:
        result = mark(args.dst, args.store_id)
        failed = False
    print(json.dumps(result, indent=2, sort_keys=True))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
