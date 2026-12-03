"""Private release records: one JSON file per immutable candidate commit, shared by every session.

A record states what main needs in order to decide: the exact commit/base/tree, the gate keys and whether a
pass is recorded for each, the maintenance requirement, risk, rollback, an evidence pointer, who performs the
post-deploy check, and a disposition. Records live outside Git in the reserved D: directory
(`sh deploy/work-dir.sh release-coordination`); `Invoke-PhotoHostRelease.ps1` runs this module in an offline
container with that directory mounted. Nothing here touches the suggestion database: Suggestion v1 keys are only
carried so an owner or main can send the router one keyed, idempotent message.

Request (JSON on stdin, or base64 with --b64):
  {"command": ..., "role": "owner"|"main", "actor": "<session name>", "request_key": "<optional idempotency key>",
   "facts": {"commit", "tree", "base", "branch", "main_head", "gate_keys": {suite: key},
             "ancestry": {"candidate": sha, "live": sha, "candidate_in_live": bool}}, "input": {...}}
Response (stdout): {"ok": true, "status": ..., ...} exit 0; {"ok": false, "error": ...} exit 1 (refused, nothing
changed) or 2 (malformed request).

`facts.commit` is the only selector of the candidate; `input.commit`, when present, must equal it. `ancestry` is
supplied only for `confirm-deployed` and is bound to the exact candidate it was computed for and the exact live
commit it was checked against: the tool rereads the marker under its lock and refuses when it has moved.

A candidate's disposition never carries over: a revised commit gets its own record that starts as `draft`, and
opening it supersedes any earlier unfinished record with the same correlation key.
"""

import argparse
import base64
import fcntl
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

SCHEMA = "photohost-release-record/1"
HEX = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
GATE_KEY = re.compile(r"^[0-9a-f]{16,64}$")
SUITE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
KEY = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
EVIDENCE = re.compile(
    r"^(?:[Dd]:\\PhotoHost\\work\\\S+|/mnt/d/PhotoHost/work/\S+|git:[0-9a-f]{7,64}|repo:[A-Za-z0-9_./-]+)$")
STATES = ("draft", "ready", "accepted", "deployed", "rejected", "withdrawn", "superseded")
LIVE = ("draft", "ready", "accepted")
# After main accepts a candidate only main changes its disposition, so a deploy in progress never acts on a stale answer.
OWNER_CLOSABLE = ("draft", "ready")
ASK_MAIN = ("main has accepted {}; only main can stop it now. Record finding -Data @{{to='main'; severity='decision'; "
            "...}} asking main to reject it; nothing changed")
SEVERITIES = ("info", "risk", "decision")
V1_KEYS = ("suggestion_id", "generation", "assignment_key", "input_revision")
REQUEST_KINDS = ("implementation", "review", "diagnosis", "coordination")
# Router status spellings are the suggestion router's own stages (api/suggestions.py STAGES), never invented here.
STAGES = {"ready": "ready_for_main", "deployed": "awaiting_verification", "verified": "completed"}
# kind -> (sender role, recipients)
NOTICES = {"ready": ("owner", ("main", "router")), "deployed": ("main", ("router",)), "verified": ("main", ("router",))}
MAX_ATTEMPTS = 3
ROLES = {
    "owner": {"open", "update", "ready", "withdraw", "finding", "resolve-finding", "observe", "notify",
              "notify-receipt", "show", "list"},
    "main": {"accept", "reject", "confirm-deployed", "finding", "resolve-finding", "observe", "notify",
             "notify-receipt", "show", "list"},
}
MUTABLE = ("owner", "contributors", "maintenance", "risk", "rollback", "evidence", "post_check", "reply")


class Refused(Exception):
    def __init__(self, message, **extra):
        super().__init__(message)
        self.extra = extra


def refuse(message, **extra):
    raise Refused(message, **extra)


def now():
    return os.environ.get("PHOTOHOST_RELEASE_NOW") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def text(value, name, limit=600, required=True):
    if value is None or value == "":
        if required:
            refuse(f"{name} is required")
        return ""
    if not isinstance(value, str) or len(value.strip()) == 0 and required:
        refuse(f"{name} must be a non-empty string")
    value = value.strip()
    if len(value) > limit or any(ord(c) < 32 and c not in "\n\t" for c in value):
        refuse(f"{name} must be plain text of at most {limit} characters")
    return value


def digest(value, name):
    if not isinstance(value, str) or not HEX.match(value):
        refuse(f"{name} must be a full lowercase git object id")
    return value


def key(value, name):
    if not isinstance(value, str) or not KEY.match(value):
        refuse(f"{name} must be 1-100 letters, digits, underscores or hyphens")
    return value


def evidence(value, work_root=None):
    value = text(value, "evidence", 300)
    native = False
    if work_root is not None:
        root = PurePosixPath(work_root)
        if (not root.is_absolute() or len(root.parts) < 4 or root.name != "work"
                or str(root) != work_root or ".." in root.parts):
            refuse("invalid native work-root context")
        path = PurePosixPath(value)
        native = (path != root and path.is_relative_to(root) and str(path) == value
                  and not re.search(r"\s|\\", value))
    if ".." in re.split(r"[\\/]", value) or not (native or EVIDENCE.match(value)):
        refuse("evidence must point into the validated native work root, D:\\PhotoHost\\work "
               "(or /mnt/d/PhotoHost/work), git:<sha> or repo:<path>; "
               "agent data never goes on C:")
    return value


def maintenance(value):
    if not isinstance(value, dict) or set(value) - {"required", "reason"}:
        refuse("maintenance must be {required: no|yes, reason}")
    if value.get("required") not in ("no", "yes"):
        refuse("maintenance.required must be 'no' or 'yes' (decide; 'unknown' cannot be handed off)")
    return {"required": value["required"], "reason": text(value.get("reason"), "maintenance.reason", 300,
                                                           required=value["required"] == "yes")}


def post_check(value):
    if not isinstance(value, dict) or set(value) - {"owner", "action"}:
        refuse("post_check must be {owner, action}")
    return {"owner": text(value.get("owner"), "post_check.owner", 100), "action": text(value.get("action"), "post_check.action")}


def contributors(value):
    if not isinstance(value, list) or len(value) > 10:
        refuse("contributors must be a list of at most 10 session names")
    return [text(item, "contributor", 100) for item in value]


def suggestion(value):
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {"protocol", *V1_KEYS, "request_kind"}:
        refuse("suggestion must carry exactly the Suggestion v1 keys")
    if value.get("protocol") != 1 or value.get("request_kind") not in REQUEST_KINDS:
        refuse("suggestion needs protocol 1 and a valid request_kind")
    out = {"protocol": 1}
    for name in ("suggestion_id", "generation", "input_revision"):
        if not isinstance(value.get(name), int) or isinstance(value[name], bool) or value[name] <= 0:
            refuse(f"suggestion.{name} must be a positive integer")
        out[name] = value[name]
    out["assignment_key"] = key(value.get("assignment_key"), "suggestion.assignment_key")
    out["request_kind"] = value["request_kind"]
    return out


class Store:
    def __init__(self, root, verified, marker, work_root=None):
        self.root, self.verified, self.marker = Path(root), Path(verified), Path(marker)
        self.dir = self.root / "candidates"
        self.work_root = work_root

    def evidence(self, value):
        return evidence(value, self.work_root)

    def path(self, commit):
        return self.dir / f"{digest(commit, 'commit')}.json"

    def read(self, commit):
        path = self.path(commit)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            refuse(f"{path.name} is unreadable or corrupt; fix or restore it, it is never overwritten")
        if data.get("schema") != SCHEMA or data.get("candidate", {}).get("commit") != commit:
            refuse(f"{path.name} is not a {SCHEMA} record for that commit")
        return data

    def write(self, record):
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.path(record["candidate"]["commit"])
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(record, indent=2) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                tmp.unlink()

    def all(self, corrupt=None):
        """Every record. Without `corrupt`, one unreadable file refuses the whole read (writers must not guess);
        a listing passes a list to collect the names it could not read instead."""
        if not self.dir.is_dir():
            return []
        found = []
        for path in sorted(self.dir.glob("*.json")):
            if not HEX.match(path.stem):
                continue
            try:
                found.append(self.read(path.stem))
            except Refused:
                if corrupt is None:
                    raise
                corrupt.append(path.name)
        return found

    def gate(self, suite, gate_key):
        try:
            data = json.loads((self.verified / suite / f"{gate_key}.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            refuse(f"the recorded pass for {suite} is unreadable")
        if data.get("suite") != suite or data.get("key") != gate_key or not isinstance(data.get("passed"), int) or data["passed"] <= 0:
            return None
        return {"key": gate_key, "recorded": True, "commit": data.get("commit"), "tree": data.get("tree"),
                "passed": data["passed"], "finished_at": data.get("finished_at")}

    def deployed_commit(self):
        try:
            first = self.marker.read_text(encoding="utf-8").splitlines()[0].strip()
        except (OSError, IndexError):
            refuse("the deployed-commit marker is unreadable; nothing can be confirmed")
        return digest(first, "deployed-commit marker")


def lock(root, timeout):
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(root / ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(fd)
                refuse("another update holds the release-record lock; nothing changed, retry shortly", retryable=True)
            time.sleep(0.05)


def touch(record, req, action, **detail):
    record["revision"] += 1
    record["updated_at"] = now()
    event = {"seq": len(record["events"]) + 1, "at": record["updated_at"], "actor": req["actor"], "role": req["role"],
             "command": req["command"], "action": action, **detail}
    if req.get("request_key"):
        event["request_key"] = req["request_key"]
    record["events"].append(event)


def require(record, states, what):
    if record["disposition"]["state"] not in states:
        refuse(f"cannot {what}: the candidate is {record['disposition']['state']}; "
               "a revised commit needs its own record and a fresh disposition", state=record["disposition"]["state"])


def set_state(record, req, state, reason=None):
    previous = record["disposition"]["state"]
    record["disposition"] = {"state": state, "at": now(), "by": req["actor"], "reason": reason}
    touch(record, req, state, previous=previous)


def facts_for(req):
    facts = req.get("facts")
    if not isinstance(facts, dict):
        refuse("facts are required (the wrapper supplies the commit, tree, base and gate keys)")
    out = {name: digest(facts.get(name), name) for name in ("commit", "tree", "base")}
    out["branch"] = text(facts.get("branch"), "branch", 200)
    keys = facts.get("gate_keys")
    if not isinstance(keys, dict) or not keys:
        refuse("facts.gate_keys must map each suite to its key")
    out["gate_keys"] = {}
    for suite, value in keys.items():
        if not SUITE.match(suite) or not isinstance(value, str) or not GATE_KEY.match(value):
            refuse(f"invalid gate key for {suite!r}")
        out["gate_keys"][suite] = value
    out["main_head"] = digest(facts["main_head"], "main_head") if facts.get("main_head") else None
    return out


def target_commit(req):
    """The one candidate a request acts on. Two different answers are a defect in the caller, so nothing changes."""
    given = (req.get("facts") or {}).get("commit")
    named = (req.get("input") or {}).get("commit")
    if given is not None and named is not None and given != named:
        refuse("the request names two different candidates (facts.commit and input.commit); name the candidate once",
               facts_commit=given, input_commit=named)
    return digest(given if given is not None else named, "commit")


def needs_record(store, req):
    commit = target_commit(req)
    record = store.read(commit)
    if record is None:
        refuse(f"no release record for {commit[:12]}; open one first")
    return record


def replay(store, req):
    """A request_key that already produced an event is a retry, never a second change. Keys are bound to one command."""
    request_key = req.get("request_key")
    if request_key is None or req["command"] in ("open", "show", "list", "notify"):
        return None
    key(request_key, "request_key")
    record = needs_record(store, req)
    for event in record["events"]:
        if event.get("request_key") == request_key:
            if event.get("command") != req["command"]:
                refuse(f"request_key {request_key} was already used for {event.get('command')}")
            return result("duplicate", record)
    return None


def result(status, record=None, **extra):
    out = {"ok": True, "status": status, **extra}
    if record is not None:
        out["record"] = record
    return out


def cmd_open(store, req):
    facts, data = facts_for(req), req.get("input") or {}
    existing = store.read(facts["commit"])
    if existing:
        if existing["candidate"]["tree"] != facts["tree"]:
            refuse("a record for this commit names a different tree; refusing to merge them")
        repair_supersession(store, existing, req)
        return result("exists", existing)
    inherited = store.read(digest(data["inherit_from"], "inherit_from")) if data.get("inherit_from") else None
    if data.get("inherit_from") and inherited is None:
        refuse("inherit_from names a candidate with no record")
    # Only identity carries over; claims (maintenance, rollback, risk, evidence) and every disposition must be restated.
    source = {"owner": inherited["owner"], "contributors": inherited["contributors"],
              "correlation": inherited["correlation"]} if inherited else {}
    correlation_key = key(data.get("correlation_key") or source.get("correlation", {}).get("key"), "correlation_key")
    sug = suggestion(data["suggestion"]) if "suggestion" in data else source.get("correlation", {}).get("suggestion")
    siblings = [r for r in store.all() if r["correlation"]["key"] == correlation_key]
    for sibling in siblings:
        if sibling["correlation"]["suggestion"] != sug:
            refuse("another candidate with this correlation key carries different Suggestion v1 keys")
    accepted = sorted({r["candidate"]["commit"] for r in [*siblings, *([inherited] if inherited else [])]
                       if r["disposition"]["state"] == "accepted"})
    if accepted:
        refuse(ASK_MAIN.format(", ".join(c[:12] for c in accepted)) + "; open the revision after main rejects or deploys it",
               accepted=accepted)
    stamp = now()
    record = {
        "schema": SCHEMA, "revision": 0, "created_at": stamp, "updated_at": stamp,
        "candidate": {k: facts[k] for k in ("commit", "base", "tree", "branch")},
        "owner": text(data.get("owner") or source.get("owner"), "owner", 100),
        "contributors": contributors(data.get("contributors", source.get("contributors", []))),
        "correlation": {"key": correlation_key, "suggestion": sug},
        "supersedes": [r["candidate"]["commit"] for r in siblings if r["disposition"]["state"] in OWNER_CLOSABLE],
        "superseded_by": None,
        "revises": inherited["candidate"]["commit"] if inherited else None,
        "gates": {suite: {"key": value, "recorded": False} for suite, value in facts["gate_keys"].items()},
        "maintenance": None, "risk": None, "rollback": None, "evidence": None, "post_check": None, "reply": None,
        "disposition": {"state": "draft", "at": stamp, "by": req["actor"], "reason": None},
        "findings": {}, "verification": [], "notifications": {}, "events": [],
    }
    touch(record, req, "open", inherited_from=inherited["candidate"]["commit"] if inherited else None)
    apply_fields(record, data, store.evidence)
    store.write(record)
    repair_supersession(store, record, req)
    return result("created", record)


def repair_supersession(store, record, req):
    # The new record is written first, so a crash before this pass leaves it discoverable and a repeated open finishes it.
    for commit in record["supersedes"]:
        older = store.read(commit)
        if older and older["disposition"]["state"] in OWNER_CLOSABLE and older["superseded_by"] is None:
            older["superseded_by"] = record["candidate"]["commit"]
            set_state(older, req, "superseded", f"revised by {record['candidate']['commit'][:12]}")
            store.write(older)
    # A record main already rejected is not reopened or relabeled, but it points at its replacement.
    older = store.read(record["revises"]) if record.get("revises") else None
    if older and older["superseded_by"] is None and older["disposition"]["state"] != "accepted":
        older["superseded_by"] = record["candidate"]["commit"]
        touch(older, req, "revised", revised_by=record["candidate"]["commit"])
        store.write(older)


def apply_fields(record, data, evidence_parser=evidence):
    parsers = {"owner": lambda v: text(v, "owner", 100), "contributors": contributors, "maintenance": maintenance,
               "risk": lambda v: text(v, "risk"), "rollback": lambda v: text(v, "rollback"), "evidence": evidence_parser,
               "post_check": post_check, "reply": lambda v: text(v, "reply", 800)}
    for name in MUTABLE:
        if name in data and data[name] is not None:
            record[name] = parsers[name](data[name])


def cmd_update(store, req):
    record = needs_record(store, req)
    require(record, ("draft",), "update")
    data = req.get("input") or {}
    unknown = set(data) - {*MUTABLE, "commit", "expected_revision"}
    if unknown:
        refuse(f"cannot update {sorted(unknown)}; identity, gates and Suggestion keys are fixed by the commit")
    if "expected_revision" in data and data["expected_revision"] != record["revision"]:
        refuse("the record changed since it was read; reread and retry", revision=record["revision"])
    apply_fields(record, data, store.evidence)
    touch(record, req, "update", fields=sorted(set(data) & set(MUTABLE)))
    store.write(record)
    return result("updated", record)


def verify_gates(store, record):
    gates, missing = {}, []
    for suite, gate in record["gates"].items():
        found = store.gate(suite, gate["key"])
        if found:
            gates[suite] = found
        else:
            missing.append(suite)
            gates[suite] = {"key": gate["key"], "recorded": False}
    return gates, missing


def cmd_ready(store, req):
    record = needs_record(store, req)
    if record["disposition"]["state"] in ("ready", "accepted", "deployed"):
        return result("unchanged", record)
    require(record, ("draft",), "mark ready")
    accepted = sorted(r["candidate"]["commit"] for r in store.all()
                      if r["correlation"]["key"] == record["correlation"]["key"]
                      and r["candidate"]["commit"] != record["candidate"]["commit"] and r["disposition"]["state"] == "accepted")
    if accepted:
        refuse(ASK_MAIN.format(", ".join(c[:12] for c in accepted)) + "; mark this revision ready after main rejects or "
               "deploys it", accepted=accepted)
    facts = facts_for(req)
    if (facts["commit"], facts["tree"]) != (record["candidate"]["commit"], record["candidate"]["tree"]):
        refuse("the checkout is not this candidate's commit and tree; run from the candidate checkout")
    if facts["gate_keys"] != {s: g["key"] for s, g in record["gates"].items()}:
        refuse("the gate keys no longer match this commit; the record and the tree disagree")
    required = ["maintenance", "risk", "rollback", "evidence", "post_check"]
    if record["correlation"]["suggestion"]:
        required.append("reply")
    lacking = [name for name in required if not record[name]]
    if lacking:
        refuse(f"complete the record before handoff: missing {', '.join(lacking)}", missing=lacking)
    # Findings addressed to main (risk/decision) or marked unresolved travel with the handoff; any other open finding still has an owner to answer it.
    open_findings = sorted(k for k, f in record["findings"].items() if f["state"] == "open" and f["to"] not in ("main", "unresolved"))
    if open_findings:
        refuse("resolve the open findings addressed to the owning session before handoff", findings=open_findings)
    if not facts["main_head"] or facts["main_head"] != record["candidate"]["base"]:
        refuse("main moved or the base is not main's head: merge the latest main, rerun the gate and open the "
               "revised commit", base=record["candidate"]["base"], main_head=facts["main_head"])
    gates, missing = verify_gates(store, record)
    if missing:
        refuse(f"no recorded pass for {', '.join(missing)}; run .\\deploy\\Test-PhotoHostTree.ps1 on the committed tree", missing=missing)
    record["gates"] = gates
    set_state(record, req, "ready")
    store.write(record)
    return result("ready", record)


def cmd_accept(store, req):
    record = needs_record(store, req)
    if record["disposition"]["state"] in ("accepted", "deployed"):
        return result("unchanged", record)
    require(record, ("ready",), "accept")
    gates, missing = verify_gates(store, record)
    if missing:
        refuse(f"the recorded pass for {', '.join(missing)} is gone; rerun the gate", missing=missing)
    record["gates"] = gates
    set_state(record, req, "accepted", (req.get("input") or {}).get("note"))
    store.write(record)
    return result("accepted", record)


def end_state(state, previous_states, what):
    def run(store, req):
        record = needs_record(store, req)
        if record["disposition"]["state"] == state:
            return result("unchanged", record)
        if record["disposition"]["state"] == "accepted" and "accepted" not in previous_states:
            refuse(ASK_MAIN.format(record["candidate"]["commit"][:12]), state="accepted")
        require(record, previous_states, what)
        set_state(record, req, state, text((req.get("input") or {}).get("reason"), "reason", 300))
        store.write(record)
        return result(state, record)
    return run


def ancestry_claim(req, commit):
    """The wrapper's ancestry answer, accepted only for exactly this candidate. Returns (live commit it checked, answer)."""
    claim = (req.get("facts") or {}).get("ancestry")
    if not isinstance(claim, dict) or set(claim) != {"candidate", "live", "candidate_in_live"} \
            or not isinstance(claim["candidate_in_live"], bool):
        refuse("confirm-deployed needs facts.ancestry {candidate, live, candidate_in_live} from the wrapper")
    checked = digest(claim["candidate"], "ancestry.candidate")
    if checked != commit:
        refuse(f"ancestry was checked for {checked[:12]}, not for this record's {commit[:12]}; nothing was confirmed",
               checked_candidate=checked, record_candidate=commit)
    return digest(claim["live"], "ancestry.live"), claim["candidate_in_live"]


def cmd_confirm_deployed(store, req):
    record = needs_record(store, req)
    state = record["disposition"]["state"]
    if state == "deployed":
        return result("unchanged", record)
    commit = record["candidate"]["commit"]
    checked_live, included = ancestry_claim(req, commit)
    live = store.deployed_commit()
    if live != checked_live:
        refuse(f"the live marker is {live[:12]} but ancestry was checked against {checked_live[:12]}: the marker moved; "
               "rerun confirm-deployed", live=live, checked_live=checked_live, retryable=True)
    exact = live == commit
    if exact and not included:
        refuse("the ancestry answer contradicts an exact match; nothing was confirmed")
    if not exact and not included:
        refuse(f"the live marker {live[:12]} does not contain candidate {commit[:12]}", live=live)
    if not exact and state != "accepted":
        refuse(f"a later live commit confirms only an accepted candidate; this one is {state}", live=live, state=state)
    # An exact match is a physical fact, so it is recorded even when a disposition was already closed out.
    record["deployed"] = {"commit": live, "candidate": commit, "relation": "exact" if exact else "descendant",
                          "exact": exact, "state_before": state, "confirmed_at": now()}
    set_state(record, req, "deployed", "marker equals candidate" if exact else "marker contains the accepted candidate")
    store.write(record)
    return result("deployed", record)


def cmd_finding(store, req):
    record = needs_record(store, req)
    data = req.get("input") or {}
    finding_key = key(data.get("key"), "key")
    to = text(data.get("to"), "to", 100)
    severity = data.get("severity", "info")
    if severity not in SEVERITIES:
        refuse(f"severity must be one of {SEVERITIES}")
    if to == "main" and severity == "info":
        refuse("routine findings go to the owning session, not main; main takes deploy-ready, unresolved ownership, risks and decisions")
    entry = {"to": to, "from": req["actor"], "severity": severity, "summary": text(data.get("summary"), "summary"),
             "state": "open", "created_at": now()}
    previous = record["findings"].get(finding_key)
    if previous:
        if {k: previous[k] for k in ("to", "from", "severity", "summary")} != {k: entry[k] for k in ("to", "from", "severity", "summary")}:
            refuse(f"finding {finding_key} already exists with different content")
        return result("unchanged", record)
    record["findings"][finding_key] = entry
    touch(record, req, "finding", finding=finding_key)
    store.write(record)
    return result("recorded", record)


def cmd_resolve_finding(store, req):
    record = needs_record(store, req)
    data = req.get("input") or {}
    finding_key = key(data.get("key"), "key")
    found = record["findings"].get(finding_key)
    if not found:
        refuse(f"no finding {finding_key}")
    if found["state"] == "resolved":
        return result("unchanged", record)
    found.update(state="resolved", resolution=text(data.get("resolution"), "resolution", 300), resolved_by=req["actor"], resolved_at=now())
    touch(record, req, "resolve-finding", finding=finding_key)
    store.write(record)
    return result("resolved", record)


def cmd_observe(store, req):
    record = needs_record(store, req)
    data = req.get("input") or {}
    entry = {"key": key(data.get("key"), "key"), "kind": data.get("kind"), "result": data.get("result"),
             "evidence": store.evidence(data.get("evidence")), "by": req["actor"]}
    if entry["kind"] not in ("candidate", "deployed", "natural") or entry["result"] not in ("passed", "failed", "inconclusive"):
        refuse("observation kind must be candidate|deployed|natural and result passed|failed|inconclusive")
    if entry["kind"] != "candidate" and not record.get("deployed"):
        refuse("deployed and natural observations need a confirmed deployment first")
    for old in record["verification"]:
        if old["key"] == entry["key"]:
            if {k: old[k] for k in entry} != entry:
                refuse(f"observation {entry['key']} already exists with different content")
            return result("unchanged", record)
    record["verification"].append({**entry, "at": now()})
    touch(record, req, "observe", observation=entry["key"])
    store.write(record)
    return result("recorded", record)


def clip(value, limit):
    return value if len(value) <= limit else value[: limit - 3].rstrip() + "..."


def live_evidence(record):
    """What main's confirmation established: the live tree contains the commit. It says nothing about behavior."""
    deployed = record.get("deployed")
    if not deployed:
        return None
    return {"relation": deployed["relation"], "candidate": record["candidate"]["commit"], "live": deployed["commit"],
            "confirmed_at": deployed["confirmed_at"], "scope": "the live tree contains the candidate; not a behavior check"}


def behavior_evidence(record):
    """Behavior only counts from checks on the live app (deployed or natural); a gate or candidate check never does."""
    def pick(v):
        return {"key": v["key"], "kind": v["kind"], "result": v["result"], "evidence": v["evidence"]}
    live = [pick(v) for v in record["verification"] if v["kind"] in ("deployed", "natural")]
    results = {v["result"] for v in live}
    state = "failed" if "failed" in results else "verified" if "passed" in results else "inconclusive" if live else "not_verified"
    return {"state": state, "live_observations": live,
            "candidate_observations": [pick(v) for v in record["verification"] if v["kind"] == "candidate"]}


def notification_key(record, kind, to):
    commit = record["candidate"]["commit"]
    if to == "router":
        sug = record["correlation"]["suggestion"]
        return f"s{sug['suggestion_id']}-g{sug['generation']}-{kind}-{commit[:8]}"
    return f"{record['correlation']['key'][:70]}-main-{kind}-{commit[:8]}"


def replaced_notices(store, record, kind, to):
    older = []
    for commit_id in record["supersedes"]:
        previous = store.read(commit_id)
        older += [k for k, n in (previous["notifications"].items() if previous else [])
                  if n["kind"] == kind and n.get("to", "router") == to]
    return older


def router_message(store, record, kind, result_key):
    """The keyed message for the suggestion router: exact v1 keys, router stage spelling, an owner-readable reply, the
    next action, and live ancestry kept apart from behavior. The router establishes main_confirmed/behavior_verified from
    this evidence; the tool never supplies those booleans."""
    sug, commit = record["correlation"]["suggestion"], record["candidate"]["commit"]
    short, post = commit[:12], record["post_check"]
    live, behavior = live_evidence(record), behavior_evidence(record)
    if kind == "ready":
        body = f"{record['reply']} It is handed to the coordinator for review and deployment and is not live yet."
        action = f"Main reviews and deploys candidate {short}. Afterwards {post['owner']} checks the live app: {post['action']}"
    else:
        where = "exactly" if live["relation"] == "exact" else "as part of a later live version"
        if kind == "deployed":
            said = {"not_verified": "Behavior has not been verified on the live app yet.",
                    "verified": "Behavior checks on the live app have passed (see the evidence).",
                    "failed": "A behavior check on the live app failed.",
                    "inconclusive": "The behavior checks on the live app were inconclusive."}[behavior["state"]]
            body = f"{record['reply']} It is now live {where} (live commit {live['live'][:12]} contains {short}). {said}"
            action = (f"Main and {record['owner']} decide the fix for the failed live check; a fix is a new candidate."
                      if behavior["state"] == "failed" else f"{post['owner']} verifies on the live app: {post['action']}")
        else:
            keys = ", ".join(v["key"] for v in behavior["live_observations"] if v["result"] == "passed")
            body = f"{record['reply']} It is live {where} and verified on the live app by: {keys}."
            action = "No further action unless the owner reopens the request."
    message = {**sug, "result_key": result_key, "stage": STAGES[kind], "text": clip(body, 16000),
               "next_action": clip(action, 1600), "handoff_commit": commit, "gate_tree": record["candidate"]["tree"],
               "evidence": {"live_ancestry": live, "behavior": behavior}}
    if live:
        message["deployed_commit"] = live["live"]
    if kind == "verified":
        message["result_kind"] = "implemented"
    return message


def main_message(store, record, result_key):
    """One line and a pointer: main reads the record for the rest, so nothing here repeats history or test logs."""
    commit, revises = record["candidate"]["commit"], record["revises"]
    show = (f"python3 deploy/linux.py release show --role main --actor main --rev {commit}" if store.work_root
            else f".\\deploy\\Invoke-PhotoHostRelease.ps1 show -Role main -Actor main -Rev {commit}")
    text_ = (f"{record['owner']}: candidate {commit} (tree {record['candidate']['tree'][:12]}) is deploy-ready, "
             f"maintenance {record['maintenance']['required']}. Record: {show}")
    if revises:
        text_ += f" It revises {revises[:12]}."
    message = {"to": "main", "result_key": result_key, "commit": commit, "tree": record["candidate"]["tree"],
               "correlation": record["correlation"]["key"], "text": clip(text_, 1000)}
    older = replaced_notices(store, record, "ready", "main")
    if older:
        message["supersedes"] = older
    return message


def build_message(store, record, kind, to, result_key):
    message = main_message(store, record, result_key) if to == "main" else router_message(store, record, kind, result_key)
    if to == "router":
        older = replaced_notices(store, record, kind, "router")
        if older:
            message["supersedes"] = older
    return message


def cmd_notify(store, req):
    record = needs_record(store, req)
    data = req.get("input") or {}
    kind, to = data.get("kind"), data.get("to")
    if kind not in NOTICES:
        refuse("kind must be 'ready', 'deployed' or 'verified'")
    sender, recipients = NOTICES[kind]
    if req["role"] != sender:
        refuse(f"the {sender} sends '{kind}'")
    if to not in recipients:
        refuse(f"'{kind}' goes to {' or '.join(recipients)}; name the recipient with to=")
    if to == "router" and not record["correlation"]["suggestion"]:
        return result("not_applicable", record, router=False, reason="no Suggestion v1 correlation on this record")
    result_key = notification_key(record, kind, to)
    entry = record["notifications"].get(result_key)
    retry = entry and entry["state"] == "failed" and entry["error_code"] == "definitely_unsent" and entry["attempts"] < MAX_ATTEMPTS
    if entry and not retry:
        # The first call authorized the one send; later states of the record never reopen it.
        return result("unchanged", record, to=to, send_permitted=False, state=entry["state"], message=entry["message"])
    if not entry:
        if to == "main":
            require(record, ("ready",), "notify main that this candidate is ready")
        elif kind == "ready":
            require(record, ("ready", "accepted", "deployed"), "notify the router that this candidate is ready")
        else:
            require(record, ("deployed",), f"notify the router that this candidate is {kind}")
        if kind == "verified" and behavior_evidence(record)["state"] != "verified":
            refuse("'verified' needs a passed check on the live app (observe kind deployed or natural); a gate or "
                   "candidate check is not behavior evidence")
        entry = record["notifications"][result_key] = {
            "kind": kind, "to": to, "state": "sending", "attempts": 1, "error_code": None, "created_at": now(),
            "updated_at": now(), "message": build_message(store, record, kind, to, result_key)}
    else:
        entry.update(state="sending", attempts=entry["attempts"] + 1, error_code=None, updated_at=now())
    touch(record, req, "notify", notification=result_key, attempt=entry["attempts"])
    store.write(record)
    # Only this response authorizes one send; a repeat returns send_permitted=false until a receipt says it is safe.
    return result("prepared", record, to=to, send_permitted=True, state="sending", message=entry["message"])


TRANSITIONS = {"sending": ("accepted", "uncertain", "failed"), "accepted": ("confirmed", "uncertain"),
               "uncertain": ("confirmed", "failed")}


def cmd_notify_receipt(store, req):
    record = needs_record(store, req)
    data = req.get("input") or {}
    entry = record["notifications"].get(key(data.get("key"), "key"))
    if not entry:
        refuse("no such notification; use 'notify' first")
    if (entry["kind"] == "ready") != (req["role"] == "owner"):
        refuse("only the sender of this notification can record its receipt")
    state, error = data.get("state"), data.get("error_code")
    if state == entry["state"] and error == entry["error_code"]:
        return result("unchanged", record)
    if state not in TRANSITIONS.get(entry["state"], ()):
        refuse(f"cannot move a {entry['state']} notification to {state}")
    if state == "failed":
        if error not in ("definitely_unsent", "unavailable", "rejected"):
            refuse("a failed receipt needs error_code definitely_unsent, unavailable or rejected")
        if entry["state"] == "uncertain" and data.get("confirmed_not_delivered") is not True:
            refuse("an uncertain send can fail only with evidenced confirmed_not_delivered=true")
    entry.update(state=state, error_code=error if state == "failed" else None, updated_at=now())
    touch(record, req, "notify-receipt", notification=data["key"], state=state)
    store.write(record)
    return result("recorded", record)


def attention(record):
    reasons = []
    if record["disposition"]["state"] == "ready":
        reasons.append("deploy_ready")
    for name, finding in record["findings"].items():
        if finding["state"] != "open":
            continue
        if finding["to"] == "unresolved":
            reasons.append(f"unresolved_owner:{name}")
        elif finding["to"] == "main":
            reasons.append(f"{finding['severity']}:{name}")
    return reasons


def summary(record):
    ready_at = next((e["at"] for e in record["events"] if e.get("action") == "ready"), None)
    return {"commit": record["candidate"]["commit"], "owner": record["owner"], "correlation": record["correlation"]["key"],
            "state": record["disposition"]["state"], "at": record["disposition"]["at"], "ready_at": ready_at,
            "deployed_at": (record.get("deployed") or {}).get("confirmed_at"),
            "maintenance": (record["maintenance"] or {}).get("required"), "attention": attention(record),
            "open_findings": sum(f["state"] == "open" for f in record["findings"].values())}


def cmd_show(store, req):
    return result("ok", needs_record(store, req))


def cmd_list(store, req):
    data = req.get("input") or {}
    corrupt = []
    rows = [summary(r) for r in store.all(corrupt)]
    for name in ("state", "owner"):
        if data.get(name):
            rows = [r for r in rows if r[name] == data[name]]
    if data.get("correlation"):
        rows = [r for r in rows if r["correlation"] == data["correlation"]]
    if data.get("attention"):
        rows = [r for r in rows if r["attention"]]
    return result("ok", records=sorted(rows, key=lambda r: (r["at"], r["commit"])), unreadable=corrupt)


COMMANDS = {
    "open": cmd_open, "update": cmd_update, "ready": cmd_ready, "accept": cmd_accept,
    "reject": end_state("rejected", ("draft", "ready", "accepted"), "reject"),
    "withdraw": end_state("withdrawn", OWNER_CLOSABLE, "withdraw"),
    "confirm-deployed": cmd_confirm_deployed, "finding": cmd_finding, "resolve-finding": cmd_resolve_finding,
    "observe": cmd_observe, "notify": cmd_notify, "notify-receipt": cmd_notify_receipt, "show": cmd_show, "list": cmd_list,
}
READ_ONLY = {"show", "list"}


def execute(root, request, verified="/verified", marker="/deployed-commit", timeout=30, *, work_root=None):
    command, role = request.get("command"), request.get("role")
    if command not in COMMANDS:
        return 2, {"ok": False, "error": f"unknown command {command!r}"}
    if role not in ROLES or command not in ROLES[role]:
        return 2, {"ok": False, "error": f"the {role!r} role cannot run {command!r}"}
    # Even reads take the lock so a listing never sees a half-finished multi-file update.
    try:
        request["actor"] = text(request.get("actor"), "actor", 100)
        fd = lock(Path(root), timeout)
        try:
            store = Store(root, verified, marker, work_root)
            return 0, replay(store, request) or COMMANDS[command](store, request)
        finally:
            os.close(fd)
    except Refused as error:
        return 1, {"ok": False, "error": str(error), **error.extra}
    except OSError as error:
        return 1, {"ok": False, "error": f"storage error ({error}); reread the record before retrying"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default="/records")
    parser.add_argument("--verified-root", default="/verified")
    parser.add_argument("--deployed-marker", default="/deployed-commit")
    parser.add_argument("--work-root", help="native wrapper's validated host work root (evidence context only)")
    parser.add_argument("--b64", action="store_true", help="the request on stdin is base64 (the PowerShell wrapper uses this)")
    args = parser.parse_args(argv)
    raw = sys.stdin.read()
    try:
        request = json.loads(base64.b64decode("".join(raw.split())) if args.b64 else raw)
        if not isinstance(request, dict):
            raise ValueError
    except ValueError:
        print(json.dumps({"ok": False, "error": "the request must be a JSON object"}))
        return 2
    try:
        timeout = float(os.environ.get("PHOTOHOST_RELEASE_LOCK_TIMEOUT", "30"))
        code, response = execute(args.root, request, args.verified_root, args.deployed_marker, timeout,
                                 work_root=args.work_root)
    except Refused as error:
        code, response = 1, {"ok": False, "error": str(error), **error.extra}
    sys.stdout.write(json.dumps(response, indent=2) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
