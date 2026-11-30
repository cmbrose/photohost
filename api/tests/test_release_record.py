import ast
import base64
import fcntl
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
spec = importlib.util.spec_from_file_location("release_record", DEPLOY / "release_record.py")
rr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rr)

COMMIT_A, COMMIT_B, COMMIT_C = "a" * 40, "b" * 40, "c" * 40
TREE_A, TREE_B = "1" * 40, "2" * 40
MAIN = "9" * 40
KEYS = {"python": "1" * 32, "browser": "2" * 32, "changelog": "3" * 32}
SUGGESTION = {"protocol": 1, "suggestion_id": 22, "generation": 2, "assignment_key": "assign-22-g2",
              "input_revision": 5, "request_kind": "implementation"}
EVIDENCE = "D:\\PhotoHost\\work\\release-coordination\\evidence\\a"


class Env:
    def __init__(self, tmp_path):
        self.root, self.verified, self.marker = tmp_path / "records", tmp_path / "verified", tmp_path / "deployed-commit"
        self.marker.write_text(MAIN + "\nbranch=main\n")

    def pass_gate(self, suite, key, passed=10):
        folder = self.verified / suite
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{key}.json").write_text(json.dumps({"suite": suite, "key": key, "commit": COMMIT_A, "tree": TREE_A,
                                                         "passed": passed, "finished_at": "2026-12-01T00:00:00Z"}))

    def pass_all(self, keys=KEYS):
        for suite, key in keys.items():
            self.pass_gate(suite, key)

    def run(self, command, role="owner", actor="owner-session", facts=None, input=None, request_key=None, timeout=1):
        request = {"command": command, "role": role, "actor": actor, "facts": facts, "input": input or {}}
        if request_key:
            request["request_key"] = request_key
        return rr.execute(self.root, request, self.verified, self.marker, timeout)

    def ok(self, *args, **kwargs):
        code, out = self.run(*args, **kwargs)
        assert code == 0 and out["ok"], out
        return out

    def refused(self, *args, **kwargs):
        code, out = self.run(*args, **kwargs)
        assert code == 1 and not out["ok"], out
        return out


@pytest.fixture
def env(tmp_path):
    pytest.importorskip("fcntl")
    return Env(tmp_path)


def facts(commit=COMMIT_A, tree=TREE_A, base=MAIN, main_head=MAIN, keys=KEYS, live=None, in_live=True, checked=None):
    out = {"commit": commit, "tree": tree, "base": base, "branch": "feature", "main_head": main_head,
           "gate_keys": dict(keys)}
    if live is not None:
        out["ancestry"] = {"candidate": checked or commit, "live": live, "candidate_in_live": in_live}
    return out


def complete(**overrides):
    data = {"maintenance": {"required": "no"}, "risk": "Adds a private tool; no live path imports it.",
            "rollback": "Revert the commit; records are private files outside Git.", "evidence": EVIDENCE,
            "post_check": {"owner": "main", "action": "Run list --attention and confirm the record shows deployed."},
            "reply": "Records for each release now live in one private file, so you will not be asked twice."}
    data.update(overrides)
    return data


def open_record(env, commit=COMMIT_A, tree=TREE_A, correlation="trial-1", **extra):
    data = {"correlation_key": correlation, "owner": "owner-session", **complete(), **extra}
    return env.ok("open", facts=facts(commit, tree), input=data)["record"]


def make_ready(env, commit=COMMIT_A, tree=TREE_A):
    env.pass_all()
    return env.ok("ready", facts=facts(commit, tree), input={"commit": commit})["record"]


def test_open_creates_a_draft_and_repeating_it_is_idempotent(env):
    first = env.ok("open", facts=facts(), input={"correlation_key": "trial-1", "owner": "owner-session", **complete()})
    assert first["status"] == "created"
    record = first["record"]
    assert record["disposition"]["state"] == "draft"
    assert record["candidate"] == {"commit": COMMIT_A, "base": MAIN, "tree": TREE_A, "branch": "feature"}
    assert record["gates"] == {suite: {"key": key, "recorded": False} for suite, key in KEYS.items()}
    again = env.ok("open", facts=facts(), input={"correlation_key": "trial-1", "owner": "owner-session"})
    assert again["status"] == "exists" and again["record"]["revision"] == record["revision"]
    assert [p.name for p in (env.root / "candidates").iterdir()] == [f"{COMMIT_A}.json"]
    assert (env.root / "candidates" / f"{COMMIT_A}.json").read_bytes().endswith(b"\n")
    assert b"\r" not in (env.root / "candidates" / f"{COMMIT_A}.json").read_bytes()


def test_one_commit_cannot_be_recorded_with_two_trees(env):
    open_record(env)
    out = env.refused("open", facts=facts(tree=TREE_B), input={"correlation_key": "trial-1", "owner": "x"})
    assert "different tree" in out["error"]


def test_a_revised_commit_gets_a_fresh_disposition_and_supersedes_the_unaccepted_one(env):
    open_record(env, suggestion=SUGGESTION)
    make_ready(env)
    revised = env.ok("open", facts=facts(COMMIT_B, TREE_B), input={"inherit_from": COMMIT_A})["record"]
    assert revised["disposition"]["state"] == "draft"
    assert revised["owner"] == "owner-session" and revised["correlation"]["key"] == "trial-1"
    # Identity carries over; every claim must be restated for the new commit.
    for claim in ("maintenance", "risk", "rollback", "evidence", "post_check", "reply"):
        assert revised[claim] is None
    assert all(not gate["recorded"] for gate in revised["gates"].values())
    assert revised["supersedes"] == [COMMIT_A] and revised["revises"] == COMMIT_A
    assert revised["correlation"]["suggestion"] == SUGGESTION
    old = env.ok("show", facts=facts(), input={"commit": COMMIT_A})["record"]
    assert old["disposition"]["state"] == "superseded" and old["superseded_by"] == COMMIT_B
    out = env.refused("accept", role="main", actor="main", facts=facts(COMMIT_B, TREE_B), input={"commit": COMMIT_B})
    assert out["state"] == "draft"
    env.refused("accept", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A})
    env.refused("notify", facts=facts(), input={"commit": COMMIT_A, "kind": "ready", "to": "router"})


def test_a_rejected_record_keeps_main_s_decision_but_points_at_its_replacement(env):
    open_record(env, suggestion=SUGGESTION)
    make_ready(env)
    env.ok("reject", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A, "reason": "hold"})
    revised = env.ok("open", facts=facts(COMMIT_B, TREE_B), input={"inherit_from": COMMIT_A})["record"]
    assert revised["revises"] == COMMIT_A and revised["supersedes"] == []
    old = env.ok("show", facts=facts(), input={"commit": COMMIT_A})["record"]
    assert old["disposition"]["state"] == "rejected" and old["disposition"]["by"] == "main"
    assert old["superseded_by"] == COMMIT_B and old["events"][-1]["action"] == "revised"
    revision = old["revision"]
    assert env.ok("open", facts=facts(COMMIT_B, TREE_B), input={"inherit_from": COMMIT_A})["status"] == "exists"
    assert env.ok("show", facts=facts(), input={"commit": COMMIT_A})["record"]["revision"] == revision


def test_a_crash_between_the_two_supersession_writes_is_repaired_by_repeating_open(env, monkeypatch):
    open_record(env, **{"suggestion": SUGGESTION})
    real, calls = rr.Store.write, []

    def flaky(self, record):
        calls.append(record["candidate"]["commit"])
        if len(calls) == 2:
            raise OSError("power loss")
        return real(self, record)

    monkeypatch.setattr(rr.Store, "write", flaky)
    code, out = env.run("open", facts=facts(COMMIT_B, TREE_B), input={"inherit_from": COMMIT_A})
    assert code == 1 and "storage error" in out["error"]
    monkeypatch.setattr(rr.Store, "write", real)
    assert env.ok("show", facts=facts(), input={"commit": COMMIT_A})["record"]["disposition"]["state"] == "draft"
    assert env.ok("open", facts=facts(COMMIT_B, TREE_B), input={"inherit_from": COMMIT_A})["status"] == "exists"
    assert env.ok("show", facts=facts(), input={"commit": COMMIT_A})["record"]["disposition"]["state"] == "superseded"


def test_conflicting_suggestion_keys_for_one_correlation_are_refused(env):
    open_record(env, suggestion=SUGGESTION)
    other = {**SUGGESTION, "generation": 3}
    out = env.refused("open", facts=facts(COMMIT_B, TREE_B), input={"correlation_key": "trial-1", "owner": "x", "suggestion": other})
    assert "different Suggestion v1 keys" in out["error"]


@pytest.mark.parametrize("bad", [
    {"suggestion_id": 0}, {"assignment_key": "has space"}, {"request_kind": "deploy"}, {"protocol": 2}, {"extra": 1},
])
def test_suggestion_keys_must_be_exactly_the_v1_keys(env, bad):
    env.refused("open", facts=facts(), input={"correlation_key": "t", "owner": "x", "suggestion": {**SUGGESTION, **bad}})


@pytest.mark.parametrize("field, value, message", [
    ("maintenance", None, "missing maintenance"), ("risk", None, "missing risk"), ("rollback", None, "missing rollback"),
    ("evidence", None, "missing evidence"), ("post_check", None, "missing post_check"),
])
def test_ready_needs_every_decision_field(env, field, value, message):
    env.run("open", facts=facts(), input={"correlation_key": "t", "owner": "x", **complete(**{field: value})})
    env.pass_all()
    assert message in env.refused("ready", facts=facts(), input={"commit": COMMIT_A})["error"]


def test_a_suggestion_handoff_needs_an_owner_readable_reply_but_an_ordinary_one_does_not(env):
    open_record(env, COMMIT_A, TREE_A, correlation="plain", reply=None)
    env.pass_all()
    assert env.ok("ready", facts=facts(), input={"commit": COMMIT_A})["status"] == "ready"
    env.ok("open", facts=facts(COMMIT_B, TREE_B), input={"correlation_key": "sug", "owner": "x", "suggestion": SUGGESTION,
                                                         **complete(reply=None)})
    assert "missing reply" in env.refused("ready", facts=facts(COMMIT_B, TREE_B), input={"commit": COMMIT_B})["error"]


@pytest.mark.parametrize("path", [
    "C:\\fixtures\\evidence.txt", "/tmp/evidence", "D:\\PhotoHost\\work\\..\\originals\\x", "D:\\Other\\work\\x",
    "/mnt/d/PhotoHost/work/../originals/x",
])
def test_evidence_must_be_an_allowed_pointer_never_on_c(env, path):
    out = env.refused("open", facts=facts(), input={"correlation_key": "t", "owner": "x", **complete(evidence=path)})
    assert "evidence" in out["error"]


@pytest.mark.parametrize("path", ["D:\\PhotoHost\\work\\release-coordination\\e\\1", "/mnt/d/PhotoHost/work/x/y",
                                  "git:0123abc", "repo:api/tests/test_release_record.py"])
def test_evidence_accepts_d_drive_git_and_repo_pointers(env, path):
    env.ok("open", facts=facts(), input={"correlation_key": "t", "owner": "x", **complete(evidence=path)})


def test_maintenance_must_be_decided_and_explained(env):
    for value in ({"required": "unknown"}, {"required": "yes"}, {"required": "maybe", "reason": "x"}, "yes"):
        env.refused("open", facts=facts(), input={"correlation_key": "t", "owner": "x", **complete(maintenance=value)})
    env.ok("open", facts=facts(), input={"correlation_key": "t", "owner": "x",
                                         **complete(maintenance={"required": "yes", "reason": "schema bump"})})


def test_ready_requires_a_recorded_pass_for_every_suite_key(env):
    open_record(env)
    for suite in KEYS:
        env.pass_gate(suite, KEYS[suite])
    (env.verified / "browser" / f"{KEYS['browser']}.json").unlink()
    out = env.refused("ready", facts=facts(), input={"commit": COMMIT_A})
    assert out["missing"] == ["browser"]
    env.pass_gate("browser", KEYS["browser"], passed=0)
    assert env.refused("ready", facts=facts(), input={"commit": COMMIT_A})["missing"] == ["browser"]
    env.pass_gate("browser", KEYS["browser"])
    record = env.ok("ready", facts=facts(), input={"commit": COMMIT_A})["record"]
    assert record["disposition"]["state"] == "ready"
    assert record["gates"]["python"]["recorded"] and record["gates"]["python"]["passed"] == 10


def test_ready_refuses_a_stale_base_so_main_can_fast_forward(env):
    open_record(env)
    env.pass_all()
    out = env.refused("ready", facts=facts(main_head=COMMIT_C), input={"commit": COMMIT_A})
    assert "merge the latest main" in out["error"] and out["main_head"] == COMMIT_C


def test_ready_refuses_changed_gate_keys_or_another_checkout(env):
    open_record(env)
    env.pass_all()
    env.refused("ready", facts=facts(keys={**KEYS, "python": "f" * 32}), input={"commit": COMMIT_A})
    env.refused("ready", facts=facts(tree=TREE_B), input={"commit": COMMIT_A})


def test_findings_for_other_sessions_block_ready_but_risks_for_main_travel_with_it(env):
    open_record(env)
    env.pass_all()
    env.ok("finding", facts=facts(), input={"commit": COMMIT_A, "key": "f1", "to": "router-session", "summary": "fix the retry"})
    assert env.refused("ready", facts=facts(), input={"commit": COMMIT_A})["findings"] == ["f1"]
    env.ok("resolve-finding", facts=facts(), input={"commit": COMMIT_A, "key": "f1", "resolution": "fixed in abc"})
    env.ok("finding", facts=facts(), input={"commit": COMMIT_A, "key": "f2", "to": "main", "severity": "risk", "summary": "needs maintenance window"})
    env.ok("finding", facts=facts(), input={"commit": COMMIT_A, "key": "f3", "to": "unresolved", "summary": "nobody owns the bridge"})
    record = env.ok("ready", facts=facts(), input={"commit": COMMIT_A})["record"]
    assert record["disposition"]["state"] == "ready"
    attention = env.ok("list", role="main", actor="main", input={"attention": True})["records"]
    assert [r["attention"] for r in attention] == [["deploy_ready", "risk:f2", "unresolved_owner:f3"]]


def test_routine_findings_never_go_to_main_and_findings_are_idempotent(env):
    open_record(env)
    out = env.refused("finding", facts=facts(), input={"commit": COMMIT_A, "key": "f1", "to": "main", "summary": "FYI"})
    assert "owning session" in out["error"]
    base = {"commit": COMMIT_A, "key": "f1", "to": "other", "summary": "one"}
    env.ok("finding", facts=facts(), input=base)
    assert env.ok("finding", facts=facts(), input=base)["status"] == "unchanged"
    env.refused("finding", facts=facts(), input={**base, "summary": "different"})
    assert env.ok("list", role="main", actor="main", input={"attention": True})["records"] == []


def test_accept_rechecks_the_recorded_passes(env):
    open_record(env)
    make_ready(env)
    (env.verified / "python" / f"{KEYS['python']}.json").unlink()
    assert env.refused("accept", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A})["missing"] == ["python"]
    env.pass_gate("python", KEYS["python"])
    assert env.ok("accept", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A})["record"]["disposition"]["state"] == "accepted"
    assert env.ok("accept", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A})["status"] == "unchanged"


def test_roles_are_enforced_by_command(env):
    open_record(env)
    for command, role in (("accept", "owner"), ("confirm-deployed", "owner"), ("reject", "owner"), ("open", "main"),
                          ("ready", "main"), ("withdraw", "main"), ("update", "main"), ("bogus", "owner"), ("show", "stranger")):
        code, out = env.run(command, role=role, facts=facts(), input={"commit": COMMIT_A})
        assert code == 2 and not out["ok"], (command, role)


def test_update_is_draft_only_idempotent_and_cannot_touch_identity(env):
    record = open_record(env)
    env.refused("update", facts=facts(), input={"commit": COMMIT_A, "correlation": {"key": "x"}})
    env.refused("update", facts=facts(), input={"commit": COMMIT_A, "risk": "new", "expected_revision": record["revision"] + 5})
    first = env.ok("update", facts=facts(), input={"commit": COMMIT_A, "risk": "new risk"}, request_key="upd-1")
    assert first["status"] == "updated"
    again = env.ok("update", facts=facts(), input={"commit": COMMIT_A, "risk": "new risk"}, request_key="upd-1")
    assert again["status"] == "duplicate" and again["record"]["revision"] == first["record"]["revision"]
    env.refused("finding", facts=facts(), input={"commit": COMMIT_A, "key": "k", "to": "x", "summary": "s"}, request_key="upd-1")
    make_ready(env)
    env.refused("update", facts=facts(), input={"commit": COMMIT_A, "risk": "too late"})


def test_reject_and_withdraw_are_terminal_and_need_a_fresh_record(env):
    open_record(env)
    make_ready(env)
    env.refused("reject", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A})
    assert env.ok("reject", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A, "reason": "risky"})["record"]["disposition"]["state"] == "rejected"
    env.refused("ready", facts=facts(), input={"commit": COMMIT_A})
    env.refused("withdraw", facts=facts(), input={"commit": COMMIT_A, "reason": "late"})
    open_record(env, COMMIT_B, TREE_B, correlation="other")
    assert env.ok("withdraw", facts=facts(COMMIT_B, TREE_B), input={"commit": COMMIT_B, "reason": "dropped"})["record"]["disposition"]["state"] == "withdrawn"


def record_bytes(env, commit=COMMIT_A):
    return (env.root / "candidates" / f"{commit}.json").read_bytes()


def accepted_a(env):
    open_record(env)
    make_ready(env)
    env.ok("accept", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A})
    return record_bytes(env)


def test_after_main_accepts_the_owner_cannot_withdraw_and_must_ask_main(env):
    before = accepted_a(env)
    out = env.refused("withdraw", facts=facts(), input={"commit": COMMIT_A, "reason": "found a bug"})
    assert out["state"] == "accepted" and "only main can stop it" in out["error"] and "severity='decision'" in out["error"]
    assert record_bytes(env) == before
    env.ok("finding", facts=facts(), input={"commit": COMMIT_A, "key": "stop", "to": "main", "severity": "decision",
                                            "summary": "Please reject: found a bug."})
    rejected = env.ok("reject", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A, "reason": "owner asked"})
    assert rejected["record"]["disposition"]["state"] == "rejected"


def test_concurrent_accept_and_withdraw_never_both_succeed(env):
    for attempt in range(6):
        commit, tree = format(attempt + 10, "x") * 40, TREE_A
        open_record(env, commit, tree, correlation=f"race-{attempt}")
        env.pass_all()
        env.ok("ready", facts=facts(commit, tree), input={"commit": commit})
        requests = [{"command": "accept", "role": "main", "actor": "main", "facts": facts(commit, tree), "input": {"commit": commit}},
                    {"command": "withdraw", "role": "owner", "actor": "owner-session", "facts": facts(commit, tree),
                     "input": {"commit": commit, "reason": "race"}}]
        if attempt % 2:
            requests.reverse()
        procs = [subprocess.Popen([sys.executable, str(DEPLOY / "release_record.py"), "--root", str(env.root),
                                   "--verified-root", str(env.verified), "--deployed-marker", str(env.marker)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  env={**os.environ, "PHOTOHOST_RELEASE_LOCK_TIMEOUT": "20"}) for _ in requests]
        for proc, request in zip(procs, requests):
            proc.stdin.write(json.dumps(request).encode())
            proc.stdin.close()
        outcomes = {request["command"]: proc.wait(timeout=60) for proc, request in zip(procs, requests)}
        state = env.ok("show", facts=facts(commit, tree), input={"commit": commit})["record"]["disposition"]["state"]
        assert sorted(outcomes.values()) == [0, 1], outcomes
        assert state == ("accepted" if outcomes["accept"] == 0 else "withdrawn"), (outcomes, state)


def test_a_revision_waits_while_main_holds_an_accepted_candidate(env):
    before = accepted_a(env)
    for data in ({"inherit_from": COMMIT_A}, {"correlation_key": "trial-1", "owner": "owner-session", **complete()}):
        out = env.refused("open", facts=facts(COMMIT_B, TREE_B), input=data)
        assert out["accepted"] == [COMMIT_A] and "only main can stop it" in out["error"]
    assert not (env.root / "candidates" / f"{COMMIT_B}.json").exists() and record_bytes(env) == before
    assert open_record(env, COMMIT_C, TREE_B, correlation="unrelated")["disposition"]["state"] == "draft"
    go_live(env)
    revised = env.ok("open", facts=facts(COMMIT_B, TREE_B), input={"inherit_from": COMMIT_A})["record"]
    assert revised["disposition"]["state"] == "draft" and revised["supersedes"] == [] and revised["revises"] == COMMIT_A
    assert all(revised[claim] is None for claim in ("risk", "rollback", "evidence", "post_check"))
    old = env.ok("show", facts=facts(), input={"commit": COMMIT_A})["record"]
    assert old["disposition"]["state"] == "deployed" and old["superseded_by"] == COMMIT_B


def test_repairing_an_interrupted_revision_never_supersedes_a_candidate_main_accepted_meanwhile(env, monkeypatch):
    open_record(env)
    make_ready(env)
    real, calls = rr.Store.write, []

    def flaky(self, record):
        calls.append(record["candidate"]["commit"])
        if len(calls) == 2:
            raise OSError("power loss")
        return real(self, record)

    monkeypatch.setattr(rr.Store, "write", flaky)
    assert env.run("open", facts=facts(COMMIT_B, TREE_B), input={"inherit_from": COMMIT_A})[0] == 1
    monkeypatch.setattr(rr.Store, "write", real)
    env.ok("accept", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A})
    before = record_bytes(env)
    assert env.ok("open", facts=facts(COMMIT_B, TREE_B), input={"inherit_from": COMMIT_A})["status"] == "exists"
    assert record_bytes(env) == before
    out = env.refused("ready", facts=facts(COMMIT_B, TREE_B), input={"commit": COMMIT_B})
    assert out["accepted"] == [COMMIT_A] and record_bytes(env) == before


def sent(env, kind="ready", role="owner", actor="owner-session", commit=COMMIT_A, to="router"):
    return env.ok("notify", role=role, actor=actor, facts=facts(commit), input={"commit": commit, "kind": kind, "to": to})


def confirm(env, live, commit=COMMIT_A, tree=TREE_A, in_live=True, **kwargs):
    return env.run("confirm-deployed", role="main", actor="main", facts=facts(commit, tree, live=live, in_live=in_live),
                   input={"commit": commit}, **kwargs)


def go_live(env, live=COMMIT_A, commit=COMMIT_A, tree=TREE_A):
    env.marker.write_text(live + "\nbranch=main\n")
    code, out = confirm(env, live, commit, tree)
    assert code == 0, out
    return out["record"]


def test_ready_notification_is_keyed_exactly_and_authorizes_one_send(env):
    open_record(env, suggestion=SUGGESTION)
    env.refused("notify", facts=facts(), input={"commit": COMMIT_A, "kind": "ready", "to": "router"})
    make_ready(env)
    first = sent(env)
    assert first["send_permitted"] is True and first["status"] == "prepared" and first["to"] == "router"
    message = first["message"]
    assert {k: message[k] for k in (*SUGGESTION, "result_key", "stage", "handoff_commit", "gate_tree")} == {
        **SUGGESTION, "result_key": f"s22-g2-ready-{COMMIT_A[:8]}", "stage": "ready_for_main",
        "handoff_commit": COMMIT_A, "gate_tree": TREE_A}
    for _ in range(2):
        again = sent(env)
        assert again["send_permitted"] is False and again["state"] == "sending" and again["message"] == message
    assert len(env.ok("show", facts=facts(), input={"commit": COMMIT_A})["record"]["notifications"]) == 1


def test_the_router_message_is_owner_readable_and_uses_only_publishable_router_fields(env):
    open_record(env, suggestion=SUGGESTION)
    make_ready(env)
    message = sent(env)["message"]
    # Every key is either an exact v1 key or a field the router's publish contract defines; the booleans stay unset.
    allowed = {*SUGGESTION, "result_key", "stage", "text", "next_action", "handoff_commit", "gate_tree", "deployed_commit",
               "result_kind", "supersedes", "evidence"}
    assert set(message) <= allowed and "main_confirmed" not in message and "behavior_verified" not in message
    assert "outcome" not in message and "deployed_commit" not in message and "result_kind" not in message
    assert message["text"].startswith(complete()["reply"]) and "not live yet" in message["text"]
    assert COMMIT_A[:12] in message["next_action"] and "main" in message["next_action"]
    assert 0 < len(message["next_action"]) <= 1600 and 0 < len(message["text"]) <= 16000
    assert message["evidence"]["live_ancestry"] is None and message["evidence"]["behavior"]["state"] == "not_verified"


def test_a_ready_candidate_is_handed_to_main_once_even_without_suggestion_keys(env):
    open_record(env)
    env.refused("notify", facts=facts(), input={"commit": COMMIT_A, "kind": "ready", "to": "main"})
    make_ready(env)
    first = sent(env, to="main")
    assert first["send_permitted"] is True and first["status"] == "prepared" and first["to"] == "main"
    message = first["message"]
    assert message["result_key"] == f"trial-1-main-ready-{COMMIT_A[:8]}" and message["commit"] == COMMIT_A
    assert message["tree"] == TREE_A and message["correlation"] == "trial-1"
    assert f"-Rev {COMMIT_A}" in message["text"] and "show" in message["text"]
    for _ in range(3):
        again = sent(env, to="main")
        assert again["send_permitted"] is False and again["status"] == "unchanged" and again["message"] == message
    # The router path stays closed for a record with no Suggestion v1 keys.
    router = sent(env, to="router")
    assert router["status"] == "not_applicable" and router["router"] is False
    assert list(router["record"]["notifications"]) == [message["result_key"]]


def test_main_and_router_notices_of_one_record_are_independent_and_both_idempotent(env):
    open_record(env, suggestion=SUGGESTION)
    make_ready(env)
    to_main, to_router = sent(env, to="main"), sent(env, to="router")
    assert to_main["send_permitted"] and to_router["send_permitted"]
    assert to_main["message"]["result_key"] != to_router["message"]["result_key"]
    assert not sent(env, to="main")["send_permitted"] and not sent(env, to="router")["send_permitted"]
    env.ok("notify-receipt", facts=facts(), input={"commit": COMMIT_A, "key": to_main["message"]["result_key"], "state": "accepted"})
    assert not sent(env, to="main")["send_permitted"]


def test_notice_recipients_and_senders_are_checked(env):
    open_record(env, suggestion=SUGGESTION)
    make_ready(env)
    for bad in ({"kind": "ready"}, {"kind": "ready", "to": "everyone"}, {"kind": "deployed", "to": "main"},
                {"kind": "verified", "to": "main"}, {"kind": "bogus", "to": "router"}):
        env.refused("notify", facts=facts(), input={"commit": COMMIT_A, **bad})
    env.refused("notify", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A, "kind": "ready", "to": "main"})


def test_main_notice_is_refused_unless_the_record_is_ready(env):
    open_record(env)
    make_ready(env)
    env.ok("reject", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A, "reason": "hold"})
    env.refused("notify", facts=facts(), input={"commit": COMMIT_A, "kind": "ready", "to": "main"})


def test_a_revised_notification_names_the_result_it_replaces_under_its_own_key(env):
    open_record(env, suggestion=SUGGESTION)
    make_ready(env)
    first = sent(env)["message"]["result_key"]
    first_main = sent(env, to="main")["message"]["result_key"]
    env.ok("open", facts=facts(COMMIT_B, TREE_B), input={"inherit_from": COMMIT_A, **complete()})
    env.ok("ready", facts=facts(COMMIT_B, TREE_B), input={"commit": COMMIT_B})
    message = sent(env, commit=COMMIT_B)["message"]
    assert message["supersedes"] == [first] and message["result_key"] == f"s22-g2-ready-{COMMIT_B[:8]}"
    assert message["handoff_commit"] == COMMIT_B and message["gate_tree"] == TREE_B
    main_message = sent(env, commit=COMMIT_B, to="main")["message"]
    assert main_message["supersedes"] == [first_main] and f"revises {COMMIT_A[:12]}" in main_message["text"]


def test_receipts_move_forward_only_and_uncertain_needs_evidence_to_fail(env):
    open_record(env, suggestion=SUGGESTION)
    make_ready(env)
    key = sent(env)["message"]["result_key"]

    def receipt(state, **extra):
        return env.run("notify-receipt", facts=facts(), input={"commit": COMMIT_A, "key": key, "state": state, **extra})

    assert receipt("confirmed")[0] == 1
    assert receipt("accepted")[0] == 0
    assert receipt("accepted")[1]["status"] == "unchanged"
    assert receipt("uncertain")[0] == 0
    assert receipt("failed", error_code="definitely_unsent")[0] == 1
    assert receipt("failed", error_code="definitely_unsent", confirmed_not_delivered=True)[0] == 0
    code, out = env.run("notify-receipt", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A, "key": key, "state": "confirmed"})
    assert code == 1 and "sender" in out["error"]


def test_only_a_definitely_unsent_failure_allows_a_bounded_retry(env):
    open_record(env, suggestion=SUGGESTION)
    make_ready(env)
    key = sent(env)["message"]["result_key"]
    for attempt in (2, 3):
        env.ok("notify-receipt", facts=facts(), input={"commit": COMMIT_A, "key": key, "state": "failed", "error_code": "definitely_unsent"})
        again = sent(env)
        assert again["send_permitted"] is True and again["status"] == "prepared"
        assert env.ok("show", facts=facts(), input={"commit": COMMIT_A})["record"]["notifications"][key]["attempts"] == attempt
    env.ok("notify-receipt", facts=facts(), input={"commit": COMMIT_A, "key": key, "state": "failed", "error_code": "definitely_unsent"})
    assert sent(env)["send_permitted"] is False
    assert env.ok("show", facts=facts(), input={"commit": COMMIT_A})["record"]["notifications"][key]["attempts"] == 3


def test_a_failure_that_may_have_delivered_never_permits_a_resend(env):
    open_record(env, suggestion=SUGGESTION)
    make_ready(env)
    key = sent(env)["message"]["result_key"]
    env.ok("notify-receipt", facts=facts(), input={"commit": COMMIT_A, "key": key, "state": "uncertain"})
    assert sent(env)["send_permitted"] is False


def test_a_record_without_suggestion_keys_never_creates_a_router_message(env):
    open_record(env)
    make_ready(env)
    out = sent(env)
    assert out["status"] == "not_applicable" and out["router"] is False and out["record"]["notifications"] == {}


def test_deployment_is_confirmed_only_by_main_against_the_live_marker(env):
    open_record(env, suggestion=SUGGESTION)
    make_ready(env)
    env.refused("notify", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A, "kind": "deployed", "to": "router"})
    out = confirm(env, MAIN)[1]
    assert out["ok"] is False and out["live"] == MAIN
    record = go_live(env)
    assert record["disposition"]["state"] == "deployed" and record["deployed"]["exact"] is True
    assert record["deployed"]["relation"] == "exact" and record["deployed"]["candidate"] == COMMIT_A
    assert confirm(env, COMMIT_A)[1]["status"] == "unchanged"
    row = env.ok("list", role="main", actor="main")["records"][0]
    assert row["state"] == "deployed" and row["ready_at"] and row["deployed_at"]
    message = sent(env, "deployed", "main", "main")["message"]
    assert message["stage"] == "awaiting_verification" and message["deployed_commit"] == COMMIT_A
    assert message["result_key"] == f"s22-g2-deployed-{COMMIT_A[:8]}" and message["handoff_commit"] == COMMIT_A
    env.refused("notify", facts=facts(), input={"commit": COMMIT_A, "kind": "deployed", "to": "router"})
    env.refused("notify", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A, "kind": "ready", "to": "router"})


def test_confirmation_needs_the_wrappers_ancestry_fact_and_never_a_bare_flag(env):
    open_record(env)
    make_ready(env)
    env.marker.write_text(COMMIT_A + "\n")
    for bad in (None, True, {"candidate": COMMIT_A, "live": COMMIT_A}, {"candidate": COMMIT_A, "live": COMMIT_A, "candidate_in_live": "yes"},
                {"candidate": COMMIT_A, "live": COMMIT_A, "candidate_in_live": True, "extra": 1}):
        bad_facts = facts()
        bad_facts["ancestry"] = bad
        out = env.refused("confirm-deployed", role="main", actor="main", facts=bad_facts, input={"commit": COMMIT_A})
        assert "ancestry" in out["error"]
    legacy = facts()
    legacy["deployed_includes"] = True
    env.refused("confirm-deployed", role="main", actor="main", facts=legacy, input={"commit": COMMIT_A})
    assert env.ok("show", facts=facts(), input={"commit": COMMIT_A})["record"]["disposition"]["state"] == "ready"


def test_ancestry_computed_for_another_candidate_never_confirms_this_one(env):
    open_record(env)
    open_record(env, COMMIT_B, TREE_B, correlation="t2")
    env.pass_all()
    env.ok("ready", facts=facts(), input={"commit": COMMIT_A})
    env.ok("ready", facts=facts(COMMIT_B, TREE_B), input={"commit": COMMIT_B})
    env.ok("accept", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A})
    env.marker.write_text(COMMIT_C + "\n")
    # The wrapper checked B (the candidate it resolved) but the request is acting on A: B's answer must not confirm A.
    wrong = facts(COMMIT_A, TREE_A, live=COMMIT_C, checked=COMMIT_B)
    out = env.refused("confirm-deployed", role="main", actor="main", facts=wrong, input={"commit": COMMIT_A})
    assert "not for this record" in out["error"]
    for commit, tree in ((COMMIT_A, TREE_A), (COMMIT_B, TREE_B)):
        state = env.ok("show", facts=facts(commit, tree), input={"commit": commit})["record"]
        assert state["disposition"]["state"] != "deployed" and not state.get("deployed")


def test_facts_and_input_must_name_one_candidate(env):
    open_record(env)
    open_record(env, COMMIT_B, TREE_B, correlation="t2")
    before = {c: (env.root / "candidates" / f"{c}.json").read_bytes() for c in (COMMIT_A, COMMIT_B)}
    env.marker.write_text(COMMIT_C + "\n")
    for command, role in (("update", "owner"), ("ready", "owner"), ("show", "owner"), ("notify", "owner"), ("observe", "main"),
                          ("withdraw", "owner"), ("confirm-deployed", "main"), ("accept", "main")):
        out = env.refused(command, role=role, actor=role, facts=facts(COMMIT_A, TREE_A, live=COMMIT_C),
                          input={"commit": COMMIT_B, "risk": "x", "reason": "x", "kind": "ready", "to": "main"})
        assert "two different candidates" in out["error"], command
    assert before == {c: (env.root / "candidates" / f"{c}.json").read_bytes() for c in (COMMIT_A, COMMIT_B)}


def test_a_marker_that_moved_after_the_check_is_refused_and_changes_nothing(env):
    open_record(env)
    make_ready(env)
    env.ok("accept", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A})
    before = (env.root / "candidates" / f"{COMMIT_A}.json").read_bytes()
    env.marker.write_text(COMMIT_C + "\n")
    # Ancestry was checked against the old live commit, then a deploy moved the marker.
    out = confirm(env, MAIN)[1]
    assert out["ok"] is False and out["retryable"] is True and "moved" in out["error"]
    assert (env.root / "candidates" / f"{COMMIT_A}.json").read_bytes() == before
    assert confirm(env, COMMIT_C)[0] == 0


def test_a_later_live_commit_confirms_only_an_accepted_ancestor(env):
    open_record(env)
    make_ready(env)
    env.marker.write_text(COMMIT_C + "\n")
    out = confirm(env, COMMIT_C, in_live=False)[1]
    assert out["ok"] is False and "does not contain" in out["error"]
    # A merely ready candidate is not confirmed by a descendant, even when ancestry is true.
    out = confirm(env, COMMIT_C)[1]
    assert out["ok"] is False and "only an accepted" in out["error"] and out["state"] == "ready"
    assert env.ok("show", facts=facts(), input={"commit": COMMIT_A})["record"]["disposition"]["state"] == "ready"
    env.ok("accept", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A})
    record = confirm(env, COMMIT_C)[1]["record"]
    assert record["deployed"] == {"commit": COMMIT_C, "candidate": COMMIT_A, "relation": "descendant", "exact": False,
                                  "state_before": "accepted", "confirmed_at": record["deployed"]["confirmed_at"]}
    open_record(env, COMMIT_B, TREE_B, correlation="t2")
    out = confirm(env, COMMIT_C, COMMIT_B, TREE_B)[1]
    assert out["ok"] is False and "only an accepted" in out["error"]


def test_an_exact_match_must_agree_with_the_ancestry_answer(env):
    open_record(env)
    make_ready(env)
    env.marker.write_text(COMMIT_A + "\n")
    assert "contradicts" in confirm(env, COMMIT_A, in_live=False)[1]["error"]
    assert confirm(env, COMMIT_A)[0] == 0


def test_unreadable_marker_fails_closed(env):
    open_record(env)
    make_ready(env)
    env.marker.write_text("not-a-commit\n")
    assert "marker" in confirm(env, COMMIT_A)[1]["error"]


def test_live_ancestry_and_behavior_are_reported_apart_and_verified_needs_a_live_pass(env):
    open_record(env, suggestion=SUGGESTION)
    make_ready(env)
    base = {"commit": COMMIT_A, "evidence": EVIDENCE}
    go_live(env)
    deployed = sent(env, "deployed", "main", "main")["message"]
    assert deployed["evidence"]["live_ancestry"]["relation"] == "exact"
    assert deployed["evidence"]["behavior"]["state"] == "not_verified" and "has not been verified" in deployed["text"]
    assert "main_confirmed" not in deployed and "behavior_verified" not in deployed and "result_kind" not in deployed
    assert deployed["next_action"].startswith("main verifies on the live app")
    # A gate/candidate check is not behavior, so verified stays refused.
    env.ok("observe", facts=facts(), input={**base, "key": "c1", "kind": "candidate", "result": "passed"})
    assert "live app" in env.refused("notify", role="main", actor="main", facts=facts(),
                                     input={"commit": COMMIT_A, "kind": "verified", "to": "router"})["error"]
    env.ok("observe", role="main", actor="main", facts=facts(), input={**base, "key": "d1", "kind": "deployed", "result": "inconclusive"})
    env.refused("notify", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A, "kind": "verified", "to": "router"})
    env.ok("observe", role="main", actor="main", facts=facts(), input={**base, "key": "d2", "kind": "natural", "result": "passed"})
    verified = sent(env, "verified", "main", "main")["message"]
    assert verified["stage"] == "completed" and verified["result_kind"] == "implemented"
    assert verified["deployed_commit"] == COMMIT_A and verified["handoff_commit"] == COMMIT_A and "d2" in verified["text"]
    assert verified["evidence"]["behavior"]["state"] == "verified"
    assert [v["key"] for v in verified["evidence"]["behavior"]["candidate_observations"]] == ["c1"]
    assert verified["result_key"] == f"s22-g2-verified-{COMMIT_A[:8]}"
    assert not sent(env, "verified", "main", "main")["send_permitted"]


def test_a_descendant_confirmation_says_so_and_a_failed_live_check_is_not_reported_as_success(env):
    open_record(env, suggestion=SUGGESTION)
    make_ready(env)
    env.ok("accept", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A})
    env.marker.write_text(COMMIT_C + "\n")
    assert confirm(env, COMMIT_C)[0] == 0
    env.ok("observe", role="main", actor="main", facts=facts(),
           input={"commit": COMMIT_A, "evidence": EVIDENCE, "key": "d1", "kind": "deployed", "result": "failed"})
    message = sent(env, "deployed", "main", "main")["message"]
    assert message["evidence"]["live_ancestry"]["relation"] == "descendant" and message["deployed_commit"] == COMMIT_C
    assert "later live version" in message["text"] and "failed" in message["text"]
    assert "new candidate" in message["next_action"]
    env.refused("notify", role="main", actor="main", facts=facts(), input={"commit": COMMIT_A, "kind": "verified", "to": "router"})


def test_candidate_deployed_and_natural_observations_stay_distinct(env):
    open_record(env)
    base = {"commit": COMMIT_A, "evidence": EVIDENCE}
    env.ok("observe", facts=facts(), input={**base, "key": "o1", "kind": "candidate", "result": "passed"})
    env.refused("observe", facts=facts(), input={**base, "key": "o2", "kind": "deployed", "result": "passed"})
    env.refused("observe", facts=facts(), input={**base, "key": "o3", "kind": "live", "result": "passed"})
    make_ready(env)
    go_live(env)
    env.ok("observe", role="main", actor="main", facts=facts(), input={**base, "key": "o2", "kind": "deployed", "result": "passed"})
    env.ok("observe", role="main", actor="main", facts=facts(), input={**base, "key": "o4", "kind": "natural", "result": "inconclusive"})
    record = env.ok("show", facts=facts(), input={"commit": COMMIT_A})["record"]
    assert [(v["kind"], v["result"]) for v in record["verification"]] == [("candidate", "passed"), ("deployed", "passed"), ("natural", "inconclusive")]


def test_a_corrupt_record_is_never_overwritten_and_a_listing_reports_it(env):
    open_record(env)
    open_record(env, COMMIT_B, TREE_B, correlation="t2")
    path = env.root / "candidates" / f"{COMMIT_A}.json"
    path.write_text("{truncated")
    out = env.refused("update", facts=facts(), input={"commit": COMMIT_A, "risk": "x"})
    assert "corrupt" in out["error"] and path.read_text() == "{truncated"
    listing = env.ok("list", role="main", actor="main")
    assert [r["commit"] for r in listing["records"]] == [COMMIT_B] and listing["unreadable"] == [path.name]
    env.refused("open", facts=facts(COMMIT_C, TREE_B), input={"correlation_key": "t3", "owner": "x"})
    path.write_text(json.dumps({"schema": rr.SCHEMA, "candidate": {"commit": COMMIT_C}}))
    assert "not a" in env.refused("show", facts=facts(), input={"commit": COMMIT_A})["error"]


def test_a_failed_write_keeps_the_previous_record_and_leaves_no_temp_file(env, monkeypatch):
    open_record(env)
    before = (env.root / "candidates" / f"{COMMIT_A}.json").read_bytes()

    def broken(*args):
        raise OSError("disk full")

    monkeypatch.setattr(rr.os, "replace", broken)
    code, out = env.run("update", facts=facts(), input={"commit": COMMIT_A, "risk": "changed"})
    monkeypatch.undo()
    assert code == 1 and "storage error" in out["error"]
    assert (env.root / "candidates" / f"{COMMIT_A}.json").read_bytes() == before
    assert [p.name for p in (env.root / "candidates").iterdir()] == [f"{COMMIT_A}.json"]


def test_a_held_lock_fails_closed_without_changing_anything(env):
    open_record(env)
    before = (env.root / "candidates" / f"{COMMIT_A}.json").read_bytes()
    fd = os.open(env.root / ".lock", os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        code, out = env.run("update", facts=facts(), input={"commit": COMMIT_A, "risk": "x"}, timeout=0.2)
        assert code == 1 and out["retryable"] is True and "lock" in out["error"]
        assert env.run("list", role="main", actor="main", timeout=0.2)[0] == 1
    finally:
        os.close(fd)
    assert (env.root / "candidates" / f"{COMMIT_A}.json").read_bytes() == before
    env.ok("update", facts=facts(), input={"commit": COMMIT_A, "risk": "x"})


def cli(env, request, *extra):
    raw = base64.b64encode(json.dumps(request).encode())
    return subprocess.run([sys.executable, str(DEPLOY / "release_record.py"), "--root", str(env.root), "--verified-root", str(env.verified),
                           "--deployed-marker", str(env.marker), "--b64", *extra], input=raw, capture_output=True,
                          env={**os.environ, "PHOTOHOST_RELEASE_LOCK_TIMEOUT": "20"})


def test_parallel_writers_through_the_command_line_lose_no_update(env):
    open_record(env)
    procs = [subprocess.Popen([sys.executable, str(DEPLOY / "release_record.py"), "--root", str(env.root), "--verified-root", str(env.verified),
                               "--deployed-marker", str(env.marker)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              env={**os.environ, "PHOTOHOST_RELEASE_LOCK_TIMEOUT": "20"}) for _ in range(8)]
    for number, proc in enumerate(procs):
        request = {"command": "finding", "role": "owner", "actor": f"writer-{number}", "facts": facts(),
                   "input": {"commit": COMMIT_A, "key": f"f{number}", "to": f"session-{number}", "summary": "parallel"}}
        proc.stdin.write(json.dumps(request).encode())
        proc.stdin.close()
    assert [proc.wait(timeout=60) for proc in procs] == [0] * 8
    record = env.ok("show", facts=facts(), input={"commit": COMMIT_A})["record"]
    assert sorted(record["findings"]) == [f"f{n}" for n in range(8)]
    assert [e["seq"] for e in record["events"]] == list(range(1, len(record["events"]) + 1))
    assert record["revision"] == len(record["events"])


def test_command_line_exit_codes_and_base64_requests(env):
    done = cli(env, {"command": "open", "role": "owner", "actor": "ü-session", "facts": facts(),
                     "input": {"correlation_key": "t", "owner": "ü-session", **complete()}})
    assert done.returncode == 0 and json.loads(done.stdout)["record"]["owner"] == "ü-session"
    refused = cli(env, {"command": "ready", "role": "owner", "actor": "a", "facts": facts(), "input": {"commit": COMMIT_A}})
    assert refused.returncode == 1 and json.loads(refused.stdout)["ok"] is False
    assert cli(env, {"command": "nope", "role": "owner", "actor": "a"}).returncode == 2
    garbage = subprocess.run([sys.executable, str(DEPLOY / "release_record.py"), "--root", str(env.root)], input=b"[1]", capture_output=True)
    assert garbage.returncode == 2


def test_the_tool_has_no_database_or_router_writer():
    imported = set()
    for node in ast.walk(ast.parse((DEPLOY / "release_record.py").read_text())):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert not imported & {"sqlite3", "api", "fastapi", "httpx", "requests", "urllib", "socket", "subprocess"}
    assert "suggestion_agent" not in (DEPLOY / "release_record.py").read_text()
