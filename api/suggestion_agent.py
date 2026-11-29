"""Local-only suggestion metadata commands; JSON stdin, no public agent-write route."""

import argparse
import fcntl
import json
import os
import sqlite3
import sys
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Literal

from fastapi import HTTPException
from pydantic import Field, ValidationError

from contracts import connect, transaction, utcnow
from contracts.store import data_root
from .suggestions import Input, Text, OWNERS, STAGES, TERMINAL, detail, event, find, now_plus, previous, wake_signal

class Run(Input):
    token: str = Field(min_length=16, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")


class Publish(Text, Run):
    suggestion_id: int = Field(gt=0)
    generation: int = Field(gt=0)
    input_revision: int = Field(gt=0)
    expected_version: int = Field(ge=0)
    request_key: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    assignment_key: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    stage: str
    owner_name: str | None = None
    request_kind: Literal["implementation", "review", "diagnosis", "coordination"]
    next_action: str = Field(min_length=1, max_length=1600)
    next_check_at: str | None = None
    result_kind: Literal["implemented", "answered", "reviewed", "no_change", "declined", "duplicate"] | None = None
    duplicate_of: int | None = Field(default=None, gt=0)
    handoff_commit: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    gate_tree: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    deployed_commit: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    main_confirmed: bool = False
    behavior_verified: bool = False
    reassign: bool = False


class Dispatch(Run):
    suggestion_id: int = Field(gt=0)
    generation: int = Field(gt=0)
    assignment_key: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    input_revision: int = Field(gt=0)
    operation_key: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    kind: Literal["assignment", "create_thread", "update", "cancel", "escalate", "status_query"]


class Receipt(Run):
    operation_key: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    state: Literal["sending", "accepted", "uncertain", "confirmed", "failed"]
    error_code: Literal["definitely_unsent", "unavailable", "uncertain", "rejected"] | None = None
    confirmed_not_delivered: bool = False


def require_run(db, token):
    row = db.execute("SELECT * FROM suggestion_dispatches WHERE operation_key='router-run'").fetchone()
    if not row or row["lease_token"] != token or not row["lease_until"] or row["lease_until"] <= utcnow():
        raise HTTPException(409, "Router lease expired or belongs to another run. Reconcile before proceeding.")
    db.execute("UPDATE suggestion_dispatches SET lease_until=?,updated_at=? WHERE operation_key='router-run'",
               (now_plus(900), utcnow()))


def begin(db, token):
    with transaction(db):
        row = db.execute("SELECT * FROM suggestion_dispatches WHERE operation_key='router-run'").fetchone()
        if row and row["lease_until"] and row["lease_until"] > utcnow() and row["lease_token"] != token:
            raise HTTPException(409, "Another router run holds the lease.")
        if row:
            db.execute("UPDATE suggestion_dispatches SET state='sending',lease_token=?,lease_until=?,updated_at=? "
                       "WHERE operation_key='router-run'", (token, now_plus(900), utcnow()))
        else:
            db.execute("INSERT INTO suggestion_dispatches(operation_key,kind,state,lease_token,lease_until,created_at,updated_at) "
                       "VALUES ('router-run','run','sending',?,?,?,?)", (token, now_plus(900), utcnow(), utcnow()))
    return {"token": token, "lease_until": now_plus(900)}


def finish(db, token):
    with transaction(db):
        require_run(db, token)
        db.execute("UPDATE suggestion_dispatches SET state='confirmed',lease_until=NULL,updated_at=? "
                   "WHERE operation_key='router-run'", (utcnow(),))
        db.execute("UPDATE suggestion_dispatches SET state='confirmed',updated_at=? "
                   "WHERE kind='wake' AND state IN ('sending','accepted','uncertain')", (utcnow(),))
    return {"finished": True}


def inbox(db, owner, after=0, dispatch_after=0):
    items = db.execute(
        "SELECT s.* FROM v_suggestions s LEFT JOIN suggestion_work w "
        "ON w.suggestion_id=s.id AND w.generation=s.generation WHERE s.owner_id=? AND s.id>? AND "
        "(w.suggestion_id IS NULL OR s.owner_revision>w.input_revision OR "
        "(s.status NOT IN ('closed','withdrawn','completed','not_planned','duplicate','needs_you') AND w.next_check_at<=?)) "
        "ORDER BY s.id LIMIT 26", (owner, after, utcnow())).fetchall()
    pending = db.execute(
        "SELECT d.* FROM suggestion_dispatches d JOIN suggestions s ON s.id=d.suggestion_id "
        "WHERE s.owner_id=? AND d.state<>'confirmed' AND d.id>? ORDER BY d.id LIMIT 101", (owner, dispatch_after)).fetchall()
    return {"items": [dict(r) for r in items[:25]], "next_cursor": items[24]["id"] if len(items) > 25 else None,
            "dispatches": [dict(r) for r in pending[:100]],
            "dispatch_next_cursor": pending[99]["id"] if len(pending) > 100 else None}


def publish(db, owner, value):
    payload = value.model_dump(exclude={"token"})
    with transaction(db):
        require_run(db, value.token)
        row = find(db, owner, value.suggestion_id)
        if previous(db, row["id"], "agent", value.request_key, payload):
            return detail(db, owner, row["id"], limit=10)
        if value.generation != row["generation"] or value.input_revision != row["owner_revision"]:
            raise HTTPException(409, "Owner context changed. Read the current request before publishing.")
        if (row["work_version"] or 0) != value.expected_version:
            raise HTTPException(409, "Work changed. Read the current assignment before publishing.")
        if row["assignment_key"] and row["assignment_key"] != value.assignment_key and not (
            value.reassign and value.stage in ("routing", "waiting_owner")
        ):
            raise HTTPException(409, "A different assignment requires explicit rerouting, not an old callback.")
        if row["work_version"] and (
            row["owner_name"] != value.owner_name or row["request_kind"] != value.request_kind
        ) and not (value.reassign and value.assignment_key != row["assignment_key"] and value.stage in ("routing", "waiting_owner")):
            raise HTTPException(409, "Changing an owner or expected outcome requires a new routing assignment.")
        if value.stage not in STAGES or value.owner_name is not None and value.owner_name not in OWNERS:
            raise HTTPException(422, "Choose a supported stage and logical owner; never route suggestions to incident triage.")
        if row["disposition"] != "open" and value.stage != "blocked":
            raise HTTPException(409, "The owner closed or withdrew this request. Only record its stop/reconciliation outcome.")
        if row["disposition"] == "open" and row["status"] in TERMINAL and value.stage not in TERMINAL:
            raise HTTPException(409, "Only an explicit owner reopen can start another generation of work.")
        if value.stage not in TERMINAL and value.next_check_at is not None:
            try:
                parsed = datetime.fromisoformat(value.next_check_at.replace("Z", "+00:00"))
            except ValueError:
                raise HTTPException(422, "next_check_at must be an aware UTC timestamp.") from None
            if parsed.utcoffset() is None or parsed.utcoffset().total_seconds() != 0:
                raise HTTPException(422, "next_check_at must be an aware UTC timestamp.")
            if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") <= utcnow():
                raise HTTPException(422, "The next check must be in the future.")
        if value.stage in ("not_planned", "duplicate", "completed") and not value.result_kind:
            raise HTTPException(422, "A terminal state needs an explicit outcome and explanation.")
        if value.stage == "duplicate" or value.duplicate_of is not None or value.result_kind == "duplicate":
            if value.stage != "duplicate" or value.result_kind != "duplicate" or value.duplicate_of == row["id"] or value.duplicate_of is None:
                raise HTTPException(422, "A duplicate needs a different canonical suggestion.")
            find(db, owner, value.duplicate_of)
        if value.stage == "completed" and value.request_kind == "implementation" and not (
            value.result_kind == "implemented" and value.handoff_commit and value.gate_tree and value.deployed_commit
            and value.main_confirmed and value.behavior_verified
        ):
            raise HTTPException(422, "Implementation completion requires main's deployment confirmation and verified behavior, not a handoff.")
        if value.stage == "needs_you" and db.execute(
            "SELECT 1 FROM suggestion_events q JOIN suggestion_events a ON a.question_id=q.id "
            "WHERE q.suggestion_id=? AND q.generation=? AND q.body=? AND a.kind='answer'",
            (row["id"], row["generation"], value.text)).fetchone():
            raise HTTPException(409, "This question was already answered. Use the answer or explain a different blocker.")
        metadata = {key: payload[key] for key in ("stage", "owner_name", "request_kind", "next_action",
                    "result_kind", "duplicate_of", "handoff_commit", "gate_tree", "deployed_commit",
                    "main_confirmed", "behavior_verified")}
        eid = event(db, row, "agent", "reply", value.text, value.request_key, payload, metadata=metadata)
        next_check = None if value.stage in TERMINAL else (
            parsed.strftime("%Y-%m-%dT%H:%M:%SZ") if value.next_check_at else now_plus(3600))
        question = eid if value.stage == "needs_you" else None
        values = (
            row["id"], row["generation"], value.assignment_key, value.input_revision, value.expected_version + 1,
            value.stage, value.owner_name, value.request_kind, value.next_action, next_check, question,
            value.result_kind, value.duplicate_of, value.handoff_commit, value.gate_tree, value.deployed_commit, utcnow())
        db.execute(
            "INSERT INTO suggestion_work(suggestion_id,generation,assignment_key,input_revision,version,stage,owner_name,"
            "request_kind,next_action,next_check_at,question_id,result_kind,duplicate_of,handoff_commit,gate_tree,deployed_commit,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(suggestion_id,generation) DO UPDATE SET "
            "assignment_key=excluded.assignment_key,input_revision=excluded.input_revision,version=excluded.version,"
            "stage=excluded.stage,owner_name=excluded.owner_name,request_kind=excluded.request_kind,"
            "next_action=excluded.next_action,next_check_at=excluded.next_check_at,question_id=excluded.question_id,"
            "result_kind=excluded.result_kind,duplicate_of=excluded.duplicate_of,handoff_commit=excluded.handoff_commit,"
            "gate_tree=excluded.gate_tree,deployed_commit=excluded.deployed_commit,updated_at=excluded.updated_at", values)
    return detail(db, owner, row["id"], limit=10)


def prepare_dispatch(db, owner, value):
    with transaction(db):
        require_run(db, value.token)
        row = find(db, owner, value.suggestion_id)
        work = db.execute("SELECT * FROM suggestion_work WHERE suggestion_id=? AND generation=?",
                          (row["id"], value.generation)).fetchone()
        if not work or work["assignment_key"] != value.assignment_key:
            raise HTTPException(409, "Unknown or replaced assignment.")
        if value.kind != "cancel" and (
            row["status"] in TERMINAL or value.generation != row["generation"] or value.input_revision != row["owner_revision"]
        ):
            raise HTTPException(409, "Owner context changed or this request is no longer active.")
        existing = db.execute("SELECT * FROM suggestion_dispatches WHERE operation_key=?", (value.operation_key,)).fetchone()
        if existing:
            fields = ("suggestion_id", "generation", "assignment_key", "input_revision", "kind")
            if any(existing[k] != getattr(value, k) for k in fields):
                raise HTTPException(409, "Operation key already belongs to a different dispatch.")
            return dict(existing)
        same_effect = db.execute(
            "SELECT * FROM suggestion_dispatches WHERE suggestion_id=? AND generation=? AND assignment_key=? "
            "AND input_revision=? AND kind=?",
            (row["id"], value.generation, value.assignment_key, value.input_revision, value.kind)).fetchone()
        if same_effect:
            return dict(same_effect)
        db.execute("INSERT INTO suggestion_dispatches(operation_key,suggestion_id,generation,assignment_key,input_revision,"
                   "kind,state,created_at,updated_at) VALUES (?,?,?,?,?,?,'prepared',?,?)",
                   (value.operation_key, row["id"], value.generation, value.assignment_key, value.input_revision, value.kind, utcnow(), utcnow()))
        return dict(db.execute("SELECT * FROM suggestion_dispatches WHERE operation_key=?", (value.operation_key,)).fetchone())


def record_receipt(db, owner, value):
    with transaction(db):
        require_run(db, value.token)
        row = db.execute("SELECT d.* FROM suggestion_dispatches d JOIN suggestions s ON s.id=d.suggestion_id "
                         "WHERE d.operation_key=? AND s.owner_id=?", (value.operation_key, owner)).fetchone()
        if row is None:
            raise HTTPException(404, "Dispatch not found.")
        if row["state"] == value.state:
            # A repeated sending receipt is not permission to repeat the external effect.
            return {"dispatch": dict(row), "send_permitted": False}
        allowed = {
            "prepared": {"sending"},
            "sending": {"accepted", "uncertain", "failed", "confirmed"},
            "accepted": {"confirmed", "uncertain"},
            "uncertain": {"confirmed", "failed"},
            "failed": {"sending", "confirmed"},
            "confirmed": set(),
        }
        if value.state not in allowed[row["state"]]:
            raise HTTPException(409, "Unsafe dispatch transition; reconcile the prior attempt.")
        if value.state == "failed" and (value.error_code not in ("definitely_unsent", "unavailable", "rejected") or
                                      row["state"] == "uncertain" and not value.confirmed_not_delivered):
            raise HTTPException(409, "An uncertain send cannot be retried without evidence it was not delivered.")
        attempts = row["attempts"]
        if value.state == "sending":
            current = find(db, owner, row["suggestion_id"])
            if row["kind"] != "cancel" and (current["status"] in TERMINAL or
                current["generation"] != row["generation"] or current["owner_revision"] != row["input_revision"] or
                current["assignment_key"] != row["assignment_key"]):
                raise HTTPException(409, "The request changed after dispatch preparation.")
            if attempts >= 3 or row["next_attempt_at"] and row["next_attempt_at"] > utcnow():
                raise HTTPException(409, "Dispatch backoff or attempt limit reached. Escalate rather than duplicate work.")
            attempts += 1
        next_attempt = now_plus((30, 120, 600)[min(max(attempts - 1, 0), 2)]) if value.state == "failed" and attempts < 3 else None
        db.execute("UPDATE suggestion_dispatches SET state=?,attempts=?,next_attempt_at=?,error_code=?,updated_at=? "
                   "WHERE operation_key=?", (value.state, attempts, next_attempt, value.error_code, utcnow(), value.operation_key))
        return {"dispatch": dict(db.execute("SELECT * FROM suggestion_dispatches WHERE operation_key=?", (value.operation_key,)).fetchone()),
                "send_permitted": value.state == "sending"}


def wake(db, owner):
    with transaction(db):
        run = db.execute("SELECT lease_until FROM suggestion_dispatches WHERE operation_key='router-run'").fetchone()
        if run and run["lease_until"] and run["lease_until"] > utcnow():
            return {"send_permitted": False}
        if db.execute("SELECT 1 FROM suggestion_dispatches WHERE kind='wake' AND state IN ('sending','accepted','uncertain') LIMIT 1").fetchone():
            return {"send_permitted": False}
        level, revision, due = wake_signal(db, owner)
        if not revision and not due:
            return {"send_permitted": False}
        key = f"wake-{level}-{uuid.uuid4().hex}"
        db.execute("INSERT INTO suggestion_dispatches(operation_key,input_revision,kind,state,attempts,created_at,updated_at) "
                   "VALUES (?,?,'wake','sending',1,?,?)", (key, level, utcnow(), utcnow()))
        return {"send_permitted": True, "operation_key": key}


def wake_receipt(db, key, state):
    if state not in ("accepted", "uncertain"):
        raise HTTPException(422, "Wake acceptance is not execution.")
    with transaction(db):
        row = db.execute("SELECT state FROM suggestion_dispatches WHERE operation_key=? AND kind='wake'", (key,)).fetchone()
        if not row:
            raise HTTPException(404, "Wake claim not found.")
        if row["state"] == "sending":
            db.execute("UPDATE suggestion_dispatches SET state=?,updated_at=? WHERE operation_key=?", (state, utcnow(), key))
    return {"recorded": True}


@contextmanager
def registry(root):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / "registry.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = root / "registry.json"
        value = json.loads(path.read_text()) if path.exists() else {"version": 1, "assignments": {}}
        yield value
        descriptor, temporary = tempfile.mkstemp(prefix=".registry-", dir=root)
        try:
            with os.fdopen(descriptor, "w") as output:
                json.dump(value, output)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


class Binding(Run):
    assignment_key: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    owner_name: str
    session_id: str = Field(min_length=1, max_length=160, pattern=r"^[A-Za-z0-9:_-]+$")
    project_id: str = Field(min_length=1, max_length=160, pattern=r"^[A-Za-z0-9:_-]+$")


def execute(db, owner, command, payload, run_root):
    if command == "begin":
        return begin(db, Run.model_validate(payload).token)
    if command == "finish":
        return finish(db, Run.model_validate(payload).token)
    if command == "inbox":
        if set(payload) - {"after", "dispatch_after"} or any(
            type(v) is not int or v < 0 for v in payload.values()
        ):
            raise HTTPException(422, "Only nonnegative inbox and dispatch cursors are accepted.")
        return inbox(db, owner, payload.get("after", 0), payload.get("dispatch_after", 0))
    if command == "show":
        if set(payload) - {"suggestion_id", "before"} or type(payload.get("suggestion_id")) is not int or (
            "before" in payload and (type(payload["before"]) is not int or payload["before"] < 1)
        ):
            raise HTTPException(422, "Provide a suggestion ID.")
        row = find(db, owner, payload["suggestion_id"])
        original = db.execute("SELECT body FROM suggestion_events WHERE suggestion_id=? AND kind='submitted' ORDER BY id LIMIT 1",
                              (row["id"],)).fetchone()
        return {"record": row, "original_text": original["body"],
                **detail(db, owner, row["id"], payload.get("before"), limit=10)}
    if command == "publish":
        return publish(db, owner, Publish.model_validate(payload))
    if command == "prepare":
        return prepare_dispatch(db, owner, Dispatch.model_validate(payload))
    if command == "receipt":
        return record_receipt(db, owner, Receipt.model_validate(payload))
    if command == "wake":
        if set(payload) != {"revision"} or type(payload["revision"]) is not int or payload["revision"] < 0:
            raise HTTPException(422, "Provide a nonnegative wake revision.")
        return wake(db, owner)
    if command == "wake_receipt":
        if set(payload) != {"operation_key", "state"}:
            raise HTTPException(422, "Provide the exact wake operation key and state.")
        return wake_receipt(db, payload["operation_key"], payload["state"])
    if command == "bind":
        value = Binding.model_validate(payload)
        if value.owner_name not in OWNERS:
            raise HTTPException(422, "Unknown logical owner.")
        with transaction(db):
            require_run(db, value.token)
            if not db.execute(
                "SELECT 1 FROM suggestion_work w JOIN suggestions s ON s.id=w.suggestion_id "
                "WHERE s.owner_id=? AND w.assignment_key=? AND w.owner_name=?",
                (owner, value.assignment_key, value.owner_name)).fetchone():
                raise HTTPException(409, "Bind only a recorded assignment for this owner.")
        with registry(run_root) as data:
            binding = value.model_dump(exclude={"token"})
            old = data["assignments"].get(value.assignment_key)
            if old and old != binding:
                raise HTTPException(409, "Assignment identity already bound. Create a new assignment epoch after reconciliation.")
            data["assignments"][value.assignment_key] = binding
        return {"bound": True}
    if command == "registry":
        if payload:
            raise HTTPException(422, "Registry reads take no payload.")
        path = run_root / "registry.json"
        return json.loads(path.read_text()) if path.exists() else {"version": 1, "assignments": {}}
    raise HTTPException(422, "Unknown suggestion metadata command.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("begin", "finish", "inbox", "show", "publish", "prepare", "receipt",
                                           "wake", "wake_receipt", "bind", "registry"))
    parser.add_argument("--database", type=Path)
    parser.add_argument("--owner", type=int, default=1)
    parser.add_argument("--run-root", type=Path, default=data_root() / "run" / "suggestion-router")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        raw = sys.stdin.read(100001)
        if len(raw) > 100000:
            raise HTTPException(422, "Command payload is too large.")
        payload = json.loads(raw or "{}")
        if not isinstance(payload, dict) or args.owner < 1:
            raise HTTPException(422, "Provide a JSON object and a valid owner.")
        db = connect("suggestion_agent", args.database)
        try:
            result = execute(db, args.owner, args.command, payload, args.run_root)
        finally:
            db.close()
        print(json.dumps(result, ensure_ascii=False))
    except HTTPException as exc:
        print(json.dumps({"error": exc.detail, "status": exc.status_code}), file=sys.stderr)
        return 1
    except ValidationError as exc:
        print(json.dumps({"error": "Invalid metadata command.", "fields": [list(e["loc"]) for e in exc.errors(include_input=False)]}), file=sys.stderr)
        return 1
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"error": "Suggestion metadata command failed; inspect local state before retrying.",
                          "type": type(exc).__name__, "code": getattr(exc, "sqlite_errorname", None)}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
