"""Owner conversations and their separate, constrained agent state."""

import hashlib
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator

from contracts import transaction, utcnow

PAGES = {"library", "people", "places", "categories", "albums", "memories", "triage", "contribute", "changelog",
         "sources", "status", "settings", "face-backlog", "face-check", "face-proposals", "blind-faces", "duplicate-preview",
         "additional-groups"}
TERMINAL = {"closed", "withdrawn", "completed", "not_planned", "duplicate"}
STAGES = {"routing", "waiting_owner", "working", "needs_you", "blocked", "ready_for_main",
          "awaiting_verification", "completed", "not_planned", "duplicate"}
OWNERS = {"PhotoHost app optimization", "Recognition improvement", "Mobile experience review",
          "Daily job health and efficiency", "Photo viewer app", "New task"}


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Text(Input):
    text: str = Field(min_length=1, max_length=16000)

    @field_validator("text")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("Write a message before sending.")
        return value


class Submit(Text):
    request_key: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    title: str | None = Field(default=None, max_length=160)
    context_page: str | None = None

    @field_validator("context_page")
    @classmethod
    def page(cls, value):
        if value is not None and value not in PAGES:
            raise ValueError("Choose a recognized app page without search text or filters.")
        return value


class Versioned(Input):
    request_key: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    expected_revision: int = Field(ge=0)
    question_id: int | None = Field(default=None, gt=0)


class Message(Text, Versioned):
    pass


class Action(Versioned):
    action: Literal["withdraw", "close", "reopen", "request_retry", "answer_use_judgment", "answer_unknown"]
    text: str | None = Field(default=None, max_length=16000)


class Read(Input):
    through_event_id: int = Field(ge=0)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def now_plus(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def find(db, owner, identifier):
    row = db.execute("SELECT * FROM v_suggestions WHERE id=? AND owner_id=?", (identifier, owner)).fetchone()
    if row is None:
        raise HTTPException(404, "Suggestion not found.")
    return dict(row)


def public(row):
    hidden = {"owner_id", "submission_key", "owner_revision", "assignment_key", "work_version"}
    result = {key: value for key, value in row.items() if key not in hidden}
    owner_steps = {
        "received": "Saved; waiting for the suggestion router.",
        "reply_received": "Your answer is saved; waiting for the router to continue.",
        "withdrawn": "No new work will be dispatched. Work already in flight may finish while the stop request is delivered.",
        "closed": "Closed by you. Reopen with details if you want more work.",
    }
    if row["status"] in owner_steps:
        result["next_action"] = owner_steps[row["status"]]
    return result


def router_status(db):
    row = db.execute("SELECT updated_at FROM suggestion_dispatches WHERE operation_key='router-run' AND kind='run'").fetchone()
    last = row["updated_at"] if row else None
    return {"state": "not_connected" if last is None else "ready" if last > now_plus(-7200) else "delayed",
            "last_run_at": last}


@contextmanager
def read_transaction(db):
    outer = db.in_transaction
    if not outer:
        db.execute("BEGIN")
    try:
        yield
    finally:
        if not outer:
            db.execute("ROLLBACK")


def wake_signal(db, owner):
    """Return (unprocessed revision, revision new since the last wake claim, newly due).

    A wake can only be claimed between runs, so the run it starts reads everything
    pending at the claim. Only owner input, checks and retries that arrive later wake
    the router again; a pending question waits on the owner, whose answer is input.
    """
    with read_transaction(db):
        last = db.execute("SELECT input_revision,created_at FROM suggestion_dispatches WHERE kind='wake' "
                          "ORDER BY id DESC LIMIT 1").fetchone()
        seen, since = (last["input_revision"], last["created_at"]) if last else (0, "")
        level = db.execute(
            "SELECT COALESCE(max(s.owner_revision),0) FROM suggestions s "
            "LEFT JOIN suggestion_work w ON w.suggestion_id=s.id AND w.generation=s.generation "
            "WHERE s.owner_id=? AND (w.suggestion_id IS NULL OR s.owner_revision>w.input_revision)",
            (owner,)).fetchone()[0]
        now = utcnow()
        due = db.execute(
            "SELECT EXISTS(SELECT 1 FROM suggestion_work w JOIN suggestions s ON s.id=w.suggestion_id "
            "WHERE s.owner_id=? AND s.disposition='open' AND w.generation=s.generation "
            "AND (w.stage<>'needs_you' OR s.owner_revision>w.input_revision) "
            "AND w.next_check_at>? AND w.next_check_at<=?) OR EXISTS(SELECT 1 FROM suggestion_dispatches d "
            "JOIN suggestions s ON s.id=d.suggestion_id WHERE s.owner_id=? AND d.state='failed' "
            "AND d.next_attempt_at>? AND d.next_attempt_at<=?)", (owner, since, now, owner, since, now)).fetchone()[0]
    return level, level if level > seen else 0, bool(due)


def detail(db, owner, identifier, before=None, limit=50):
    with read_transaction(db):
        row = find(db, owner, identifier)
        events = db.execute(
            "SELECT id,generation,actor,kind,body,question_id,metadata,created_at FROM suggestion_events "
            "WHERE suggestion_id=? AND (? IS NULL OR id<?) ORDER BY id DESC LIMIT ?",
            (identifier, before, before, limit + 1)).fetchall()
        cursor = events[limit - 1]["id"] if len(events) > limit else None
        return {"suggestion": public(row),
                "events": [{**dict(e), "metadata": json.loads(e["metadata"])} for e in reversed(events[:limit])],
                "next_cursor": cursor, "router": router_status(db)}


def previous(db, identifier, actor, key, payload):
    row = db.execute("SELECT id,request_digest FROM suggestion_events WHERE suggestion_id=? AND actor=? AND request_key=?",
                     (identifier, actor, key)).fetchone()
    if row and row["request_digest"] != digest(payload):
        raise HTTPException(409, "This request key was already used for different content.")
    return row


def event(db, row, actor, kind, body, key, payload, question_id=None, metadata=None):
    return db.execute(
        "INSERT INTO suggestion_events(suggestion_id,generation,actor,kind,body,request_key,request_digest,question_id,metadata,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (row["id"], row["generation"], actor, kind, body, key, digest(payload), question_id,
         json.dumps(metadata or ({"source": "trusted_network"} if actor == "owner" else {})), utcnow())).lastrowid


def check_revision(row, expected):
    if row["revision"] != expected:
        raise HTTPException(409, "This conversation changed. Refresh before sending; your draft is preserved.")


def submit(db, owner, value):
    payload = value.model_dump()
    with transaction(db):
        existing = db.execute("SELECT id FROM suggestions WHERE owner_id=? AND submission_key=?",
                              (owner, value.request_key)).fetchone()
        if existing:
            previous(db, existing["id"], "owner", value.request_key, payload)
            identifier = existing["id"]
        else:
            title = (value.title or "").strip() or value.text.strip().splitlines()[0][:160]
            identifier = db.execute(
                "INSERT INTO suggestions(owner_id,submission_key,title,context_page,created_at) VALUES (?,?,?,?,?)",
                (owner, value.request_key, title, value.context_page, utcnow())).lastrowid
            row = find(db, owner, identifier)
            eid = event(db, row, "owner", "submitted", value.text, value.request_key, payload)
            db.execute("UPDATE suggestions SET owner_revision=? WHERE id=?", (eid, identifier))
    return detail(db, owner, identifier)


def owner_change(db, owner, identifier, value):
    payload = value.model_dump()
    with transaction(db):
        row = find(db, owner, identifier)
        if not previous(db, identifier, "owner", value.request_key, payload):
            check_revision(row, value.expected_revision)
            action = value.action if isinstance(value, Action) else "message"
            if action == "reopen":
                if row["status"] not in TERMINAL:
                    raise HTTPException(409, "This suggestion is already active.")
                if not value.text or not value.text.strip():
                    raise HTTPException(422, "Explain what you would like reconsidered.")
                db.execute("UPDATE suggestions SET disposition='open',generation=generation+1 WHERE id=?", (identifier,))
                row = find(db, owner, identifier)
            elif row["status"] in TERMINAL:
                raise HTTPException(409, "Reopen this suggestion before requesting more work.")
            body = value.text
            kind = action
            question_id = None
            if action in ("answer_use_judgment", "answer_unknown") or (action == "message" and value.question_id is not None):
                if row["status"] != "needs_you" or row["question_id"] != value.question_id:
                    raise HTTPException(409, "That question is no longer awaiting an answer.")
                question_id = value.question_id
                kind = "answer"
                if action == "answer_use_judgment":
                    body = "Use your judgment within the existing project rules."
                elif action == "answer_unknown":
                    body = "I don't know. Please proceed where possible or explain the remaining blocker."
            elif action == "message" and row["status"] == "needs_you":
                raise HTTPException(409, "Reply to the current question or choose an alternative answer.")
            elif action == "withdraw":
                db.execute("UPDATE suggestions SET disposition='withdrawn' WHERE id=?", (identifier,))
                body = "Withdrawn. Stop queued work and request a stop for work already in flight."
            elif action == "close":
                db.execute("UPDATE suggestions SET disposition='closed' WHERE id=?", (identifier,))
                body = "Closed by the owner."
            elif action == "request_retry":
                if row["status"] == "needs_you":
                    raise HTTPException(409, "Answer the pending question, choose an alternative answer, or close the request before retrying.")
                kind = "retry"
                body = "Please reconcile this request and retry where safe; do not duplicate uncertain work."
            eid = event(db, row, "owner", kind, body, value.request_key, payload, question_id)
            db.execute("UPDATE suggestions SET owner_revision=? WHERE id=?", (eid, identifier))
    return detail(db, owner, identifier)


def register(app, database, current_user):
    DB = Annotated[object, Depends(database, scope="function")]
    Owner = Annotated[int, Depends(current_user)]
    base = "/photos/api/suggestions"

    @app.post(base, status_code=201)
    def create(value: Submit, db: DB, owner: Owner):
        return submit(db, owner, value)

    @app.get(base)
    def listing(db: DB, owner: Owner, view: Literal["active", "needs_you", "closed", "all"] = "active",
                unread: bool = False, after: int | None = Query(None, gt=0),
                limit: int = Query(25, ge=1, le=100)):
        clauses, args = ["owner_id=?"], [owner]
        if view == "active":
            clauses.append("status NOT IN ('closed','withdrawn','completed','not_planned','duplicate')")
        elif view == "closed":
            clauses.append("status IN ('closed','withdrawn','completed','not_planned','duplicate')")
        elif view == "needs_you":
            clauses.append("status='needs_you'")
        if unread:
            clauses.append("unread")
        if after is not None:
            clauses.append("id<?")
            args.append(after)
        records = db.execute("SELECT * FROM v_suggestions WHERE " + " AND ".join(clauses) + " ORDER BY id DESC LIMIT ?",
                             (*args, limit + 1)).fetchall()
        return {"items": [public(dict(r)) for r in records[:limit]],
                "next_cursor": records[limit - 1]["id"] if len(records) > limit else None,
                "router": router_status(db)}

    @app.get(base + "/attention")
    def attention(db: DB, owner: Owner):
        _, revision, due = wake_signal(db, owner)
        return {"revision": revision, "due": due, "router": router_status(db)}

    @app.get(base + "/{identifier}")
    def read(identifier: int, db: DB, owner: Owner, before: int | None = Query(None, gt=0),
             limit: int = Query(50, ge=1, le=100)):
        return detail(db, owner, identifier, before, limit)

    @app.post(base + "/{identifier}/messages")
    def reply(identifier: int, value: Message, db: DB, owner: Owner):
        return owner_change(db, owner, identifier, value)

    @app.post(base + "/{identifier}/actions")
    def act(identifier: int, value: Action, db: DB, owner: Owner):
        return owner_change(db, owner, identifier, value)

    @app.post(base + "/{identifier}/read")
    def mark_read(identifier: int, value: Read, db: DB, owner: Owner):
        with transaction(db):
            find(db, owner, identifier)
            if value.through_event_id and not db.execute(
                "SELECT 1 FROM suggestion_events WHERE id=? AND suggestion_id=?",
                (value.through_event_id, identifier)).fetchone():
                raise HTTPException(409, "That event does not belong to this conversation.")
            db.execute("UPDATE suggestions SET read_through=max(read_through,?) WHERE id=?",
                       (value.through_event_id, identifier))
        return {"read_through": find(db, owner, identifier)["read_through"]}
