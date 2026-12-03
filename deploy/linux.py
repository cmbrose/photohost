#!/usr/bin/env python3
"""Operator-run native Linux adapter. It never installs services, mounts disks or starts Docker."""

import argparse
import contextlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.dont_write_bytecode = True

from linux_host import (HEX64, ID, RESUME_ORDER, SHA, STOP_ORDER, Host, Refused, atomic_json,
                        database_rows, file_hash, known_versions, locked, native_only, now, protected,
                        read_json, require, schema_versions)
from verify_inputs import configuration, suite_keys

REPO = Path(__file__).resolve().parent.parent


def git_command(host, *args, **kwargs):
    return host.run(["git", "-c", f"safe.directory={REPO}", "-C", REPO, *args],
                    env=host.environment(), **kwargs)


def git(host, *args):
    return git_command(host, *args).stdout.strip()


def resolve(host, value="HEAD", kind="commit"):
    value = git(host, "rev-parse", "--verify", f"{value}^{{{kind}}}")
    require(SHA.fullmatch(value), "Cannot resolve the requested Git object.")
    return value


def ancestor(host, before, after):
    result = git_command(host, "merge-base", "--is-ancestor", before, after, check=False)
    require(result.returncode in (0, 1), "Git could not determine ancestry.")
    return result.returncode == 0


def clean_main(host):
    require(git(host, "symbolic-ref", "--short", "HEAD") == "main", "Native sync/start runs only from main.")
    require(not git(host, "status", "--porcelain"), "Commit all changes before native sync/start.")
    return resolve(host)


def marker(host):
    path = host.root / "deployed-commit"
    require(path.resolve().is_relative_to(host.root), "Deployed marker escapes the runtime root.")
    lines = path.read_text(encoding="utf-8").splitlines()
    require(lines and SHA.fullmatch(lines[0]), "No established predecessor; adopt the selected snapshot explicitly.")
    return lines[0]


def reserve(host, name):
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", name), "Invalid private work directory name.")
    host.mounts()
    target = host.work / name
    target.mkdir(mode=0o700, exist_ok=True)
    protected(target, directory=True)
    require(not target.is_symlink() and target.stat().st_dev == host.work.stat().st_dev,
            "Private output is not on the pinned work volume.")
    return target


def mkdir(path, mode=0o700):
    path.mkdir(mode=mode, exist_ok=True)
    protected(path, directory=True)


def legacy_closed(host):
    parent = host.work / "release-coordination"
    pin = parent / "maintenance-enrollment.json"
    snapshot = parent / "maintenance" / "windows.json"
    require(pin.is_file() and not pin.is_symlink() and snapshot.is_file() and not snapshot.is_symlink(),
            "Restore the Windows enrollment/history before explicit native adoption.")
    enrollment = json.loads(pin.read_text(encoding="utf-8"))
    state = json.loads(snapshot.read_text(encoding="utf-8"))
    require(enrollment.get("schema") == "photohost-window-pin/1" and ID.fullmatch(enrollment.get("id", ""))
            and state.get("schema") == "photohost-windows/1" and state.get("enrollment") == enrollment["id"]
            and isinstance(state.get("windows"), list), "Malformed legacy maintenance history; reconcile, do not reset.")
    require(all(isinstance(window, dict) and window.get("phase") == "finished" for window in state["windows"]),
            "An unfinished Windows maintenance window must be reconciled by its owner first.")
    require(not list(snapshot.parent.glob("job-*.json")),
            "Outstanding Windows jobs must be reconciled, not cleared by native enrollment.")
    return {"enrollment": enrollment["id"], "windows_sha256": file_hash(snapshot)}


def adopt(host, args):
    host.mounts()
    require(args.old_producers_stopped, "Explicitly stop/disable the old producers before adoption.")
    require(HEX64.fullmatch(args.snapshot_sha256), "Pin the chosen snapshot's SHA-256.")
    source = resolve(host, args.source_commit)
    require(ancestor(host, source, resolve(host)), "This tree does not contain the saved Windows source.")
    receipt = host.state / "adoption.json"
    if receipt.exists():
        existing = host.guard(ready=False)
        require(existing["snapshot_sha256"] == args.snapshot_sha256 and existing["source_commit"] == source,
                "Another snapshot is already adopted; nothing was overwritten.")
        return existing
    host.daemon()
    require(not host.docker("ps", "-aq", "--filter", "label=com.docker.compose.project=photohost").stdout.strip(),
            "Adopt only on a new host with no PhotoHost containers.")
    legacy = legacy_closed(host)
    require(host.database.is_file() and not host.database.is_symlink()
            and file_hash(host.database) == args.snapshot_sha256, "The selected snapshot is missing or differs.")
    for suffix in ("-wal", "-shm"):
        require(not Path(str(host.database) + suffix).exists(), "Do not combine a snapshot with unrelated WAL/SHM files.")
    paths = git(host, "ls-tree", "-r", "--name-only", source, "--", "contracts/migrations").splitlines()
    versions = {int(Path(path).name.split("_", 1)[0]) for path in paths if path.endswith(".sql")}
    require(schema_versions(host.database, snapshot=True) == versions == known_versions(REPO),
            "Adoption requires the saved schema and current adapter schema to match; no implicit migration.")
    for name in ("models", "secrets"):
        path = host.root / name
        require(path.is_dir() and not path.is_symlink() and any(path.iterdir()), f"Restore the complete {name} directory first.")
    for name in ("token_cache.json", "account_id"):
        path = host.root / "secrets" / name
        require(path.is_file() and not path.is_symlink() and path.stat().st_size,
                "Restore the original account pin and token cache; do not silently select a new account.")
    host.run(["bash", "-c", 'source "$1"; validate_env "$2"', "_",
              REPO / "deploy" / "canonical-env.sh", host.root / ".env"], env=host.environment())
    require(not (host.root / "app").exists() and not (host.root / "app").is_symlink(),
            "Do not restore the old app symlink or running release layout.")
    mkdir(host.root / "run", 0o755)
    mkdir(host.state)
    initializing = {"host_id": host.config["host_id"], "source_commit": source,
                    "snapshot_sha256": args.snapshot_sha256}
    pending = host.state / "adopting.json"
    if pending.exists():
        require(read_json(pending) == initializing, "Interrupted adoption names another snapshot.")
    else:
        require(not list(host.state.iterdir()), "Unrecognized partial native state; inspect before retrying.")
        atomic_json(pending, initializing)
    for name in ("jobs", "compose"):
        mkdir(host.state / name)
    for name in ("mutex", "lease"):
        path = host.state / name
        if not path.exists():
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        protected(path, private=True)
    lock = host.root / "deploy.lock"
    if not lock.exists():
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o644)
        os.close(fd)
    protected(lock)
    store_marker = host.originals / ".photohost-originals"
    if not store_marker.exists():
        from storage_migrate import mark
        mark(host.originals, host.config["store_id"])
    host.store_marker()
    for path in (host.root / "db", host.database):
        os.chown(path, 1000, 1000)
    os.chmod(host.database, 0o600)
    for name in ("derived", "backups"):
        path = host.root / name
        if not path.exists():
            path.mkdir(mode=0o700)
        require(path.is_dir() and not path.is_symlink(), f"Unsafe {name} directory.")
        os.chown(path, 1000, 1000)
    for name in ("releases", "verified", "logs"):
        mkdir(host.root / name)
    atomic_json(host.state / "window.json", {"host_id": host.config["host_id"], "state": "OPEN",
                                            "id": None, "release": None, "history": []})
    atomic_json(host.state / "desired.json", {"host_id": host.config["host_id"], "services": {},
                                             "active_slot": None, "activation": None})
    provenance = host.root / "migration-predecessor.txt"
    if not provenance.exists():
        provenance.write_text(source + "\n", encoding="ascii")
        os.chmod(provenance, 0o600)
    deployed = host.root / "deployed-commit"
    if deployed.exists() or deployed.is_symlink():
        require(not deployed.is_symlink() and deployed.read_text().splitlines()[0] == source,
                "Restored predecessor does not name the snapshot's source.")
    else:
        deployed.write_text(f"{source}\nbranch=main\norigin=migration-not-yet-serving\n", encoding="ascii")
    os.chmod(deployed, 0o600)
    info = host.database.stat()
    result = {**initializing, "database_identity": [info.st_dev, info.st_ino], "phase": "rehydrating",
              "adopted_at": now(), "legacy": legacy, "old_producers_stopped": True}
    atomic_json(receipt, result)
    pending.unlink()
    return result


def keys(host, commit):
    config = configuration()
    names = list(dict.fromkeys(value for suite in config["suites"].values()
                              for key, value in suite.items() if key in {"Image", "CompilerImage"}))
    ids = host.docker("image", "inspect", "--format", "{{.Id}}", *names).stdout.splitlines()
    require(len(ids) == len(names) and all(re.fullmatch(r"sha256:[0-9a-f]{64}", item) for item in ids),
            "Build the verifier images before calculating gate keys.")
    return suite_keys(git(host, "ls-tree", "-r", "--full-tree", commit), dict(zip(names, ids)))


def passes(host, values):
    found = {}
    for suite, key in values.items():
        path = host.root / "verified" / suite / f"{key}.json"
        if not path.exists():
            continue
        value = json.loads(path.read_text(encoding="utf-8"))
        require(value.get("suite") == suite and value.get("key") == key
                and type(value.get("passed")) is int and value["passed"] > 0, "Corrupt recorded gate pass.")
        found[suite] = value
    return found


def export(host, commit, output):
    git_command(host, "archive", "--format=tar", f"--output={output}", commit)


def verify(host, args):
    commit = resolve(host, args.rev)
    with host.admit("verify", release=commit, ready=False) as job:
        values = keys(host, commit)
        recorded = passes(host, values)
        missing = [suite for suite in values if suite not in recorded]
        if missing and not args.check_only:
            output = reserve(host, f"verify-{job.record['id']}")
            archive = output / "source.tar"
            export(host, commit, archive)
            env = job.environment()
            env["PHOTOHOST_WINDOW_JOB_ID"] = job.record["id"]
            result = job.run(["bash", REPO / "deploy" / "verify.sh", commit,
                              resolve(host, commit, "tree"), archive,
                              *(f"{suite}={values[suite]}" for suite in missing)], env=env, check=False)
            (output / "verify.log").write_text(result.stdout + result.stderr, encoding="utf-8", newline="\n")
            print(result.stdout, end="")
            if result.returncode:
                raise Refused(f"Verification failed; inspect {output / 'verify.log'} and reconcile the native job.")
            recorded = passes(host, values)
            require(set(recorded) == set(values), "Runner did not record every requested pass.")
            archive.unlink()
        job.finish("failed" if len(recorded) != len(values) else "completed")
        return {"commit": commit, "tree": resolve(host, commit, "tree"), "keys": values,
                "cached_before": list(set(values) - set(missing)), "recorded": list(recorded),
                "missing": list(set(values) - set(recorded))}


def build_verifiers(host, args):
    require(args.allow_downloads, "Image preparation downloads dependencies; explicitly pass --allow-downloads.")
    commit = resolve(host, args.rev)
    with host.admit("build-verifiers", release=commit, ready=False) as job:
        output = reserve(host, f"build-verifiers-{job.record['id']}")
        archive, source = output / "source.tar", output / "source"
        export(host, commit, archive)
        source.mkdir()
        job.run(["tar", "-xf", archive, "-C", source])
        temporary = f"photohost-verifier-base:{job.record['id']}"
        config = configuration()
        commands = [
            ("compiler", ["docker", "pull", config["suites"]["python"]["CompilerImage"]]),
            ("base", ["docker", "build", "--progress=plain", "--target", "ml-runtime", "-t", temporary,
                      "-f", source / "Dockerfile", source]),
        ]
        base_id = None
        for target in ("python", "browser"):
            commands.append((target, ["docker", "build", "--progress=plain", "--target", target,
                                      "--build-arg", f"PHOTOHOST_VERIFY_BASE={temporary}",
                                      "-t", config["suites"][target]["Image"],
                                      "-f", source / "deploy" / "Dockerfile.verify", source]))
        for label, args_ in commands:
            host.guard(ready=False)
            host.daemon()
            if base_id:
                require(host.docker("image", "inspect", "--format", "{{.Id}}", temporary).stdout.strip() == base_id,
                        "The private build base changed; inspect before retrying.")
            result = job.run(args_, check=False)
            (output / f"{label}.log").write_text(result.stdout + result.stderr, encoding="utf-8", newline="\n")
            require(result.returncode == 0, f"Verifier image preparation failed; inspect {output / (label + '.log')}.")
            if label == "base":
                base_id = host.docker("image", "inspect", "--format", "{{.Id}}", temporary).stdout.strip()
                require(re.fullmatch(r"sha256:[0-9a-f]{64}", base_id), "No exact verifier base image ID.")
        host.docker("image", "rm", temporary)
        shutil.rmtree(source)
        archive.unlink()
        prepared_keys = keys(host, commit)
        job.finish()
        return {"prepared_for": commit, "keys": prepared_keys, "gate_passed": False, "evidence": str(output)}


def sync(host):
    commit = clean_main(host)
    with host.admit("stage", release=commit, ready=False) as job:
        current = marker(host)
        require(ancestor(host, current, commit), "Main must contain the migration/deployed predecessor.")
        values = keys(host, commit)
        require(set(passes(host, values)) == set(values), "Run the committed-tree gate before staging.")
        output = reserve(host, f"stage-{job.record['id']}")
        archive = output / "source.tar"
        export(host, commit, archive)
        env = job.environment()
        env.update(PHOTOHOST_SOURCE=str(REPO), PHOTOHOST_ARCHIVE=str(archive), PHOTOHOST_COMMIT=commit,
                   PHOTOHOST_EXPECTED_DEPLOYED=current, PHOTOHOST_BRANCH="main", PHOTOHOST_DIRTY="0", PHOTOHOST_FORCE="0")
        result = job.run(["bash", REPO / "deploy" / "copy-app.sh",
                          "sync" if (host.root / "app").exists() else "initialize"], env=env)
        print(result.stdout, end="")
        host.render(commit)
        archive.unlink()
        job.finish()
        return {"staged": commit, "serving_unchanged": True}


def stopped_writers(host):
    for service in ("api", "api-green", "worker", "sync"):
        container = host.inspect_service(service)
        if container:
            host.validate_container(container, service)
            require(not container["State"]["Running"], f"Stop {service} before restoring/sealing originals.")


@contextlib.contextmanager
def restore_task(host, operation, service):
    commit = clean_main(host)
    with host.admit(operation, release=commit, ready=False) as job, locked(host.root / "deploy.lock", private=False):
        require(host.guard(ready=False)["phase"] == "rehydrating", "Restore commands are only available before sealing.")
        stopped_writers(host)
        schema_lock = host.root / "run" / "schema.lock"
        if not schema_lock.exists():
            fd = os.open(schema_lock, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        with locked(schema_lock, blocking=False, private=False):
            compose = host.render(commit)
            host.guard(ready=False)
            host.docker("compose", "-f", str(compose), "build", service)
            host.guard(ready=False)
            host.daemon()
            prefix = ["docker", "compose", "-f", compose, "run", "--rm", "--no-deps", "-T",
                      "--name", f"photohost-native-{job.record['id']}-{operation}", service,
                      "python", "-m", service]
            yield job, prefix


def rehydrate(host):
    with restore_task(host, "rehydrate", "sync") as (job, prefix):
        result = job.run([*prefix, "--rehydrate-originals"], check=False)
        output = reserve(host, f"rehydrate-{job.record['id']}")
        (output / "restore.log").write_text(result.stdout + result.stderr, encoding="utf-8", newline="\n")
        require(result.returncode in (0, 1), f"Restore ended unexpectedly; inspect {output}.")
        lines = result.stdout.strip().splitlines()
        require(lines, f"No restore result; inspect {output}, reconcile the job, then use sign-in if needed.")
        summary = json.loads(lines[-1])
        if result.returncode == 1 and summary == {"error": "authentication_required"}:
            job.finish("partial", error="authentication_required")
            return {"ok": False, "error": "authentication_required", "sealed": False,
                    "next_action": "Run sign-in in a private terminal, then resume rehydrate.", "evidence": str(output)}
        require(isinstance(summary, dict) and set(summary) == {
            "restored", "failed_restores", "unrecoverable", "already_present", "remaining", "unrecoverable_total"}
            and all(type(value) is int and value >= 0 for value in summary.values()), "Invalid restore result.")
        job.finish("partial" if result.returncode else "completed", **summary)
        return {**summary, "evidence": str(output), "sealed": False}


def sign_in(host):
    with restore_task(host, "sign-in", "sync") as (job, prefix):
        # Show the public device code immediately, not in a log returned after it expires.
        result = job.run([*prefix, "--sign-in"], check=False, capture=False)
        require(result.returncode in (0, 1), "Sign-in was interrupted; reconcile this job before another attempt.")
        job.finish("completed" if result.returncode == 0 else "failed")
        return {"ok": result.returncode == 0, "sync_started": False}


def prepare_previews(host):
    with restore_task(host, "prepare-previews", "worker") as (job, prefix):
        result = job.run([*prefix, "--queue-missing-thumbnails"])
        summary = json.loads(result.stdout)
        require(isinstance(summary, dict) and set(summary) == {"missing_previews", "thumbnail_rows_requeued"}
                and all(type(value) is int and value >= 0 for value in summary.values()), "Invalid preview-queue result.")
        receipt = host.guard(ready=False)
        receipt["previews"] = {"commit": job.record["release"], "at": now(), **summary}
        atomic_json(host.state / "adoption.json", receipt)
        job.finish(**summary)
        return {**summary, "recognition_stages_reset": False}


def seal(host, args):
    from storage_migrate import verify as verify_store
    with host.admit("seal", ready=False) as job, locked(host.root / "deploy.lock", private=False), \
            locked(host.root / "run" / "schema.lock", blocking=False, private=False):
        stopped_writers(host)
        receipt = host.guard(ready=False)
        require(receipt["phase"] == "rehydrating", "This originals store is already sealed.")
        require(receipt.get("previews"), "Run prepare-previews before sealing; omitted derived files do not regenerate automatically.")
        # This is the actual restore's completeness guard, not a deep backup audit.
        read_rows = lambda path, query: database_rows(path, query, run=job.run)
        result = verify_store(host.originals, database=host.database, rehash=False, database_read_rows=read_rows)
        require(result["ok"], "Originals are incomplete or have wrong sizes; run/resume rehydration.")
        require(not result["extra_vs_database"],
                "Originals contain files absent from the selected snapshot. Preserve them outside the active store "
                "before sealing; normal sync would otherwise delete unreferenced bytes.")
        unavailable = read_rows(host.database, "SELECT count(*) FROM photos WHERE original_state='unrecoverable'")[0][0]
        require(not unavailable or args.ack_unrecoverable == unavailable,
                f"{unavailable} originals are unavailable; acknowledge that exact count before enabling sync.")
        receipt.update(phase="ready", sealed_at=now(), completeness=result, unrecoverable=unavailable,
                       hash_scope="downloaded bytes verified by sync; retained bytes checked by name/size only")
        atomic_json(host.state / "adoption.json", receipt)
        job.finish()
        return receipt


def start(host, args):
    commit = clean_main(host)
    with host.admit("start", release=commit, window_id=args.window) as job:
        values = keys(host, commit)
        require(set(passes(host, values)) == set(values), "Start requires all exact gate passes.")
        require(ancestor(host, marker(host), commit), "Main does not contain the predecessor.")
        require(bool(args.window) == args.maintenance, "Maintenance start requires the exact held window ID.")
        host.render(commit)
        result = job.run(["bash", host.root / "releases" / commit / "deploy" / "start.sh",
                          commit, "maintenance" if args.maintenance else "normal"])
        print(result.stdout, end="")
        require(marker(host) == commit, "Start did not activate the requested revision.")
        job.finish()
        return {"deployed": commit, "native_host_checks": "see host qualification evidence"}


def drain(host, *, keep_ingress=False, preserve_intent=False):
    ledger = host.ledger()
    trusted = []
    problems = []
    for service in STOP_ORDER:
        if keep_ingress and service in {"web", "tailscale", "tailscale-relay"}:
            continue
        try:
            entry = ledger["services"].get(service)
            container = host.inspect_service(service)
            if not container:
                require(entry is None or not entry["running"], f"{service}: intended container disappeared.")
                continue
            require(entry is not None, f"{service}: unrecorded container; inspect before stopping.")
            host.validate_container(container, service, expected=entry["container"])
            trusted.append((service, container))
        except Refused as error:
            problems.append(str(error))
    for service, container in trusted:
        host.control_guard()
        if not preserve_intent:
            host.intent(service, False)
        if container["State"]["Running"]:
            host.docker("stop", "--time", "-1", container["Id"], timeout=180)
            after = host.inspect_service(service)
            require(after is not None and after["Id"] == container["Id"] and not after["State"]["Running"],
                    f"{service}: graceful stop was not confirmed.")
    require(not problems, "Some containers could not be safely stopped: " + "; ".join(problems))


def stop(host, args, *, shutdown=False):
    with host.admit("shutdown" if shutdown else "stop", window_id=args.window, release=args.release,
                    control_only=True) as job:
        with locked(host.root / "deploy.lock", private=False):
            drain(host, keep_ingress=args.keep_ingress, preserve_intent=shutdown)
        job.finish()
        return {"stopped": True, "desired_state_preserved": shutdown}


def resume(host):
    # Never infer intentional stops from Docker's exit code/restart bookkeeping.
    with host.admit("resume", control_only=True) as job, locked(host.root / "deploy.lock", private=False):
        try:
            result = resume_checked(host, job)
        except (Refused, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
            drain(host, preserve_intent=True)
            job.finish("failed", reason=str(error))
            raise Refused(f"{error} Recorded containers were gracefully drained; resume intent is preserved.") from error
        job.finish()
        return result


def resume_checked(host, job):
    host.guard()
    require(not (host.root / "boot-hold").exists(), "boot-hold is present.")
    require(not (host.root / "pending").exists() and not (host.root / "run" / "maintenance-required").exists(),
            "An unfinished deployment requires operator recovery, not boot resume.")
    ledger = host.ledger()
    commit = marker(host)
    require((ledger.get("activation") or {}).get("commit") == commit
            and ledger.get("active_slot") in {"api", "api-green"}, "No completed native activation to resume.")
    require(schema_versions(host.database, run=job.run) == known_versions(host.root / "releases" / commit),
            "The saved release does not match the database; no containers started.")
    containers = {}
    for service in RESUME_ORDER:
        item = host.inspect_service(service)
        entry = ledger["services"].get(service)
        if item is None:
            require(not entry or not entry["running"], f"{service}: intended container/image was pruned.")
            continue
        require(entry is not None, f"{service}: running/stopped container has no desired-state record.")
        host.validate_container(item, service, expected=entry["container"])
        require(not item["State"]["Running"] or entry["running"],
                f"{service} is running despite a deliberate stop; inspect the bypass.")
        host.docker("image", "inspect", item["Image"])
        containers[service] = item
    for service, item in containers.items():
        if ledger["services"][service]["running"] and not item["State"]["Running"]:
            host.guard()
            host.docker("start", item["Id"])
            after = host.inspect_service(service)
            host.validate_container(after, service, expected=ledger["services"][service]["container"])
            require(after["State"]["Running"], f"{service} exited during resume.")
    wanted = [name for name, entry in ledger["services"].items() if entry["running"]]
    serving = ledger["active_slot"] in wanted
    if "web" in wanted:
        wait_ready(host, job, commit, serving=serving)
    require(not serving or "web" in wanted, "The active API is intended without its ingress.")
    return {"resumed": commit, "active_slot": ledger["active_slot"], "intended_services": wanted, "serving": serving}


def wait_ready(host, job, commit, *, serving=True):
    source = host.root / "releases" / commit
    url = local_url(host, commit)
    deadline = time.monotonic() + 120
    while True:
        host.guard()
        if serving:
            result = job.run(["bash", "-c", 'source "$1"; check_http "$2" "$3"', "_",
                              source / "deploy" / "handover.sh", url, commit], check=False)
            ready = result.returncode == 0
        else:
            result = job.run(["curl", "-s", "--noproxy", "*", "--max-time", "3", "-o", "/dev/null",
                              "-w", "%{http_code}", "-H", "Host: localhost", url + "/photos/api/ready"],
                             check=False)
            ready = result.returncode == 0 and result.stdout == "503"
        if ready:
            return
        require(time.monotonic() < deadline, "Native readiness did not match the intended serving/maintenance state.")
        time.sleep(2)


def local_url(host, commit):
    config = read_json(host.compose_path(commit))
    ports = config["services"]["web"].get("ports", [])
    require(len(ports) == 1 and str(ports[0].get("target")) == "8080", "Unexpected ingress port mapping.")
    return f"http://127.0.0.1:{ports[0]['published']}"


def window(host, args):
    host.guard(ready=False)
    with locked(host.state / "mutex"):
        state = host.window()
        if args.action == "status":
            return {**state, "outstanding": host.outstanding(), "agents": "paused"}
        if args.action == "hold":
            require(state["state"] == "OPEN" and SHA.fullmatch(args.release or "") and args.reason,
                    "Hold needs OPEN, an exact release SHA and a reason.")
            state.update(state="HOLD", id=os.urandom(16).hex(), release=args.release, reason=args.reason, closed_at=now())
            state["history"].append({key: value for key, value in state.items() if key != "history"})
            atomic_json(host.state / "window.json", state)
            return {**state, "outstanding": host.outstanding(), "drained": False}
        require(args.id == state["id"], "Name the exact current window ID.")
        with locked(host.state / "lease", blocking=False):
            require(not host.outstanding(), "Live/uncertain operations block reopening.")
            require(state["state"] == "HOLD" and args.reason, "Reopen needs HOLD and an evidence/reconciliation reason.")
            state["history"].append({"id": state["id"], "state": "reopened", "at": now(), "reason": args.reason})
            state.update(state="OPEN", id=None, release=None)
            atomic_json(host.state / "window.json", state)
        return state


def reconcile(host, args):
    host.guard(ready=False)
    require(ID.fullmatch(args.job) and args.reason and args.evidence, "Reconciliation needs exact job, reason and evidence.")
    evidence = Path(args.evidence)
    require(evidence.is_file() and evidence.resolve().is_relative_to(host.work), "Evidence must exist on the pinned work volume.")
    with locked(host.state / "mutex"), locked(host.state / "lease", blocking=False):
        path = host.state / "jobs" / f"{args.job}.json"
        value = read_json(path)
        require(value["state"] in {"running", "uncertain"}, "This job is already terminal.")
        require(not host.docker("ps", "-q", "--filter", f"name=photohost-native-{args.job}-").stdout.strip()
                and not host.docker("ps", "-q", "--filter", f"name=photohost-verify-{args.job}-").stdout.strip(),
                "A named operation container is still running.")
        require(args.effects_accounted, "Independent process/container/build/send accounting is required, not just a lost PID.")
        value.update(state="reconciled", ended_at=now(), reason=args.reason, evidence=str(evidence))
        atomic_json(path, value)
        return value


def inherited(host, args):
    operation = host.inherited_job()["operation"]
    require(operation in {"start", "stage", "verify"}, "This operation cannot invoke a shared deployment helper.")
    host.guard(ready=operation == "start")
    if args.command == "_root":
        print(host.root)
        return None
    if args.command == "_guard":
        host.daemon()
    elif args.command == "_intent":
        require(operation == "start", "Only start writes deployment intent.")
        host.intent(args.service, args.running == "yes")
    elif args.command == "_finish-start":
        require(operation == "start" and marker(host) == args.commit, "Wrong native activation.")
        ledger = host.ledger()
        active = os.readlink(host.root / "run" / "routing" / "active")
        require(active in {"api", "api-green"}, "Invalid active API slot.")
        ledger.update(active_slot=active, activation={"commit": args.commit, "at": now()})
        atomic_json(host.state / "desired.json", ledger)
    return None


def release(host, args):
    import release_record
    require(args.action in release_record.ROLES[args.role], "The selected role cannot run this release command.")
    data = json.loads(args.data)
    require(isinstance(data, dict), "--data must be a JSON object.")
    with host.admit("release", ready=False) as job:
        facts = None
        if args.action != "list":
            commit = resolve(host, args.rev)
            require(not data.get("commit") or resolve(host, data["commit"]) == commit, "Conflicting candidate selectors.")
            if data.get("commit"):
                data["commit"] = commit
            facts = {"commit": commit}
            if args.action in {"open", "ready"}:
                require(args.action != "ready" or not git(host, "status", "--porcelain"), "Ready requires a clean committed tree.")
                main = resolve(host, "refs/heads/main")
                facts.update(tree=resolve(host, commit, "tree"), base=git(host, "merge-base", main, commit),
                             branch=git(host, "symbolic-ref", "--short", "HEAD"), main_head=main, gate_keys=keys(host, commit))
            if args.action == "confirm-deployed":
                live = marker(host)
                require((host.ledger().get("activation") or {}).get("commit") == live,
                        "Migration provenance is not a native serving confirmation.")
                facts["ancestry"] = {"candidate": commit, "live": live, "candidate_in_live": ancestor(host, commit, live)}
        request = {"command": args.action, "role": args.role, "actor": args.actor, "facts": facts, "input": data}
        if args.request_key:
            request["request_key"] = args.request_key
        records = reserve(host, "release-coordination")
        result = host.docker("run", "--rm", "-i", "--name", f"photohost-native-{job.record['id']}-release",
                             "--network", "none", "--read-only", "--cap-drop", "ALL",
                             "--security-opt", "no-new-privileges", "--user", "0:0", "--cpus", "1",
                             "--memory", "256m", "--pids-limit", "64", "--log-driver", "none",
                             "-e", "PYTHONDONTWRITEBYTECODE=1",
                             "-v", f"{records}:/records:z", "-v", f"{host.root / 'verified'}:/verified:ro,z",
                             "-v", f"{host.root / 'deployed-commit'}:/deployed-commit:ro,z",
                             "-v", f"{REPO / 'deploy' / 'release_record.py'}:/release_record.py:ro,z",
                             "--entrypoint", "python", configuration()["suites"]["python"]["Image"],
                             "/release_record.py", "--work-root", str(host.work), input=json.dumps(request), check=False)
        response = json.loads(result.stdout)
        job.finish("completed" if result.returncode == 0 else "failed")
        return response


def publish(host, args):
    from linux_publish import publish_tree
    head = clean_main(host)
    with host.admit("publish") as job, locked(host.root / "deploy.lock", private=False):
        source = marker(host)
        require(source == resolve(host, args.rev or source) == head,
                "Publish only the healthy serving HEAD of clean main; no undeployed revision is allowed.")
        require((host.ledger().get("activation") or {}).get("commit") == source,
                "Migration provenance is not a native serving confirmation.")
        approval_path, denylist = Path(args.approval), Path(args.denylist)
        require(all(path.resolve().is_relative_to(host.work) for path in (approval_path, denylist)),
                "Restore publication approval/denylist on the pinned private work volume.")
        approval = read_json(approval_path)
        protected(denylist, private=True)
        wait_ready(host, job, source)
        output = reserve(host, f"publish-{job.record['id']}")
        response = publish_tree(job.run, REPO, source, approval, denylist, output,
                                dry_run=args.dry_run, environment=host.environment())
        host.guard()
        require(marker(host) == source, "The serving marker moved; publication receipt needs reconciliation, not a resend.")
        atomic_json(output / "receipt.json", {"serving_commit": source, **response})
        job.finish(**response)
        return response


def unit(host, args):
    host.guard()
    tool = host.root / "app" / "deploy" / "linux.py"
    require(tool.is_file() and host.ledger().get("activation"), "Complete a manual native activation before installing autostart.")
    evidence = Path(args.qualification_evidence)
    require(evidence.resolve().is_relative_to(host.work), "Native qualification evidence belongs on the private work volume.")
    qualification = read_json(evidence)
    require(qualification.get("host_id") == host.config["host_id"]
            and qualification.get("config_hash") == host.config_hash
            and qualification.get("commit") == marker(host)
            and qualification.get("observed_at")
            and qualification.get("checks") == {
                name: "passed" for name in ("mount_identity", "selinux_sockets", "gpu", "serving_and_tailscale",
                                           "deliberate_stop", "shutdown_resume", "daemon_restart", "failure_recovery")},
            "Autostart requires actual target-host observations for this configuration and serving revision, not source review.")
    return (f"[Unit]\nDescription=PhotoHost guarded native resume\nAfter=docker.service\n"
            f"RequiresMountsFor={host.root} {host.work} {host.originals}\n\n"
            f"[Service]\nType=oneshot\nRemainAfterExit=yes\nEnvironment=PYTHONDONTWRITEBYTECODE=1\n"
            f"ExecStart=/usr/bin/python3 {tool} --config {host.path} resume\n"
            f"ExecStop=/usr/bin/python3 {tool} --config {host.path} shutdown\n"
            "TimeoutStartSec=1800\nTimeoutStopSec=1800\nSendSIGKILL=no\n\n"
            "[Install]\nWantedBy=multi-user.target\n")


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--config", default=os.environ.get("PHOTOHOST_NATIVE_CONFIG", "/etc/photohost/host.json"))
    commands = result.add_subparsers(dest="command", required=True)
    one = commands.add_parser("adopt")
    one.add_argument("--source-commit", required=True)
    one.add_argument("--snapshot-sha256", required=True)
    one.add_argument("--old-producers-stopped", action="store_true")
    commands.add_parser("preflight")
    one = commands.add_parser("work-dir")
    one.add_argument("name")
    one = commands.add_parser("verify")
    one.add_argument("--rev", default="HEAD")
    one.add_argument("--check-only", action="store_true")
    one = commands.add_parser("build-verifiers")
    one.add_argument("--rev", default="HEAD")
    one.add_argument("--allow-downloads", action="store_true")
    commands.add_parser("sync")
    one = commands.add_parser("start")
    one.add_argument("--maintenance", action="store_true")
    one.add_argument("--window")
    for name in ("stop", "shutdown"):
        one = commands.add_parser(name)
        one.add_argument("--keep-ingress", action="store_true")
        one.add_argument("--window")
        one.add_argument("--release")
    commands.add_parser("resume")
    commands.add_parser("rehydrate")
    commands.add_parser("sign-in")
    commands.add_parser("prepare-previews")
    one = commands.add_parser("seal-originals")
    one.add_argument("--ack-unrecoverable", type=int)
    one = commands.add_parser("window")
    one.add_argument("action", choices=("status", "hold", "reopen"))
    one.add_argument("--id")
    one.add_argument("--release")
    one.add_argument("--reason")
    one = commands.add_parser("reconcile")
    one.add_argument("--job", required=True)
    one.add_argument("--reason", required=True)
    one.add_argument("--evidence", required=True)
    one.add_argument("--effects-accounted", action="store_true")
    one = commands.add_parser("release")
    one.add_argument("action")
    one.add_argument("--role", choices=("owner", "main"), required=True)
    one.add_argument("--actor", required=True)
    one.add_argument("--rev", default="HEAD")
    one.add_argument("--data", default="{}")
    one.add_argument("--request-key")
    one = commands.add_parser("publish")
    one.add_argument("--approval", required=True)
    one.add_argument("--denylist", required=True)
    one.add_argument("--rev")
    one.add_argument("--dry-run", action="store_true")
    one = commands.add_parser("unit")
    one.add_argument("--qualification-evidence", required=True)
    for name in ("_root", "_guard", "_finish-start"):
        one = commands.add_parser(name)
        if name == "_finish-start":
            one.add_argument("commit")
    one = commands.add_parser("_intent")
    one.add_argument("service")
    one.add_argument("running", choices=("yes", "no"))
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        native_only()
        host = Host(args.config)
        if args.command.startswith("_"):
            return inherited(host, args) or 0
        if args.command == "adopt":
            output = adopt(host, args)
        elif args.command == "preflight":
            host.mounts()
            host.daemon()
            output = {"host_id": host.config["host_id"], "config_hash": host.config_hash,
                      "engine_id": host.config["engine_id"], "identity": "matched",
                      "native_qualification": "not established by preflight"}
        elif args.command == "work-dir":
            output = {"path": str(reserve(host, args.name))}
        elif args.command == "verify":
            output = verify(host, args)
        elif args.command == "build-verifiers":
            output = build_verifiers(host, args)
        elif args.command == "sync":
            output = sync(host)
        elif args.command == "start":
            output = start(host, args)
        elif args.command in {"stop", "shutdown"}:
            output = stop(host, args, shutdown=args.command == "shutdown")
        elif args.command == "resume":
            output = resume(host)
        elif args.command == "rehydrate":
            output = rehydrate(host)
        elif args.command == "sign-in":
            output = sign_in(host)
        elif args.command == "prepare-previews":
            output = prepare_previews(host)
        elif args.command == "seal-originals":
            output = seal(host, args)
        elif args.command == "window":
            output = window(host, args)
        elif args.command == "reconcile":
            output = reconcile(host, args)
        elif args.command == "release":
            output = release(host, args)
        elif args.command == "unit":
            print(unit(host, args), end="")
            return 0
        elif args.command == "publish":
            output = publish(host, args)
        else:
            raise Refused("Unsupported native command.")
        print(json.dumps(output, indent=2, sort_keys=True))
        return 1 if output.get("ok") is False or output.get("missing") or output.get("remaining") else 0
    except (Refused, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"PhotoHost native operation refused: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
