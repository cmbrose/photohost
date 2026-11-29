"""Private, read-only feedback inventory; never train, activate or change production."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from contracts.feedback import DUPLICATE_CONFLICT, face_correction_rows, review_progress

VERSION = "feedback-audit:8"
OVERLAP_SECONDS = 600
# A 499 MB copy onto D: took 61 s on 2026-11-28; this bounds how long the live WAL stays pinned.
SNAPSHOT_BUDGET_SECONDS = 600
SOURCES = {
    "face_labels": ("labeled_at", None, "mutable_verified_labels_may_come_from_a_group_or_selection"),
    "face_label_rejections": ("rejected_at", None, "mutable_explicit_rejections"),
    "face_suggestion_reviews": ("reviewed_at", None, "mutable_explicit_reviews"),
    "face_suggestion_undo": (None, None, "mutable_undo_state_without_timestamp"),
    "face_named_predictions": ("predicted_at", "id", "automatic_not_human_truth"),
    "face_correction_events": ("reviewed_at", "id", "explicit_picker_face_check_or_unspecified_client"),
    "face_check_events": ("created_at", "id", "sampled_study_steps_only_response_is_a_decision"),
    "face_proposal_events": ("created_at", "id", "targeted_unnamed_face_suggestions_not_population_accuracy"),
    "face_blind_events": ("created_at", "id", "blinded_comparison_separate_from_library_label_receipts"),
    "face_blind_name_applications": ("applied_at", None, "one_explicit_library_application_per_named_blind_answer"),
    "face_batch_label_events": ("labeled_at", "id", "affected_faces_of_a_batch_action_not_individual_answers"),
    "photo_face_confirmations": (None, None, "contextual_face_evidence_from_photo_edits_including_superseded_states"),
    "group_replay_answers": ("reviewed_at", "review_id", "validated_group_answer_not_an_impression_or_individual_truth"),
    "junk_decision_log": ("decided_at", "id", "explicit_decisions"),
    "photo_label_reviews": ("reviewed_at", "id", "explicit_reviews"),
    "duplicate_feedback": ("reviewed_at", "id", "explicit_reviews"),
}
GAPS = [
    "Mutable face labels/rejections/reviews cannot reconstruct changes or deletions between snapshots.",
    "Batch receipts record affected faces and actions only while feedback is enabled; earlier label origins are unknown.",
    "Face suggestion undo rows before schema 17 have no timestamps; assignment is not evidence of actual exposure.",
    "Only prospective recorded named matches have prediction-time scores. Legacy assignments and group reviews have no reliable confidence history.",
    "Junk decisions before schema 17 lack the prior decision and scoring model version.",
    "A group replay answer has no exposure denominator: unreviewed offers, skips and dismissals are not recorded by that dialog.",
    "Self-selected feedback is not population accuracy; missing feedback is not a negative label.",
]


def readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)


def snapshot(source, target):
    started = time.monotonic()
    with closing(readonly(source)) as incoming:
        # One read transaction for the whole copy. Without it every backup step sees
        # the latest live commit and restarts from page 1, so a slow copy never finishes.
        incoming.execute("BEGIN")
        incoming.execute("SELECT count(*) FROM sqlite_master").fetchone()
        outgoing = sqlite3.connect(target)
        try:
            def progress(status, remaining, total):
                if time.monotonic() - started > SNAPSHOT_BUDGET_SECONDS:
                    raise TimeoutError(f"Snapshot exceeded {SNAPSHOT_BUDGET_SECONDS}-second budget")
            incoming.backup(outgoing, pages=256, progress=progress)
        finally:
            outgoing.close()
    digest = hashlib.sha256()
    with target.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def initialize(state):
    state.executescript("""
        CREATE TABLE IF NOT EXISTS runs (
          id TEXT PRIMARY KEY, created_at TEXT NOT NULL, report TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS seen (
          source TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(source,digest));
        CREATE TABLE IF NOT EXISTS checkpoints (
          source TEXT PRIMARY KEY, high_id INTEGER NOT NULL, through_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS daily_outcomes (
          id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
          recorded_at TEXT NOT NULL, outcome TEXT NOT NULL);
    """)


OUTCOME_STATUSES = {"handed_off", "evaluated", "blocked", "no_safe_change"}


def record_outcome(private_root, run_id, status, summary, next_action):
    """Append what a daily run did about its required action; the next audit checks for it."""
    if status not in OUTCOME_STATUSES:
        raise ValueError(f"status must be one of {sorted(OUTCOME_STATUSES)}")
    if not summary.strip() or not next_action.strip():
        raise ValueError("summary and next action are required")
    with (private_root / "run.lock").open("a") as lock:
        if os.name == "posix":
            import fcntl
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("Recognition improvement lock is busy; outcome not recorded") from None
        return _append_outcome(private_root, run_id, status, summary, next_action)


def _append_outcome(private_root, run_id, status, summary, next_action):
    state = sqlite3.connect(private_root / "ledger.sqlite")
    try:
        initialize(state)
        row = state.execute("SELECT report FROM runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            raise ValueError("Unknown audit run")
        required = (json.loads(row[0]).get("daily_progress") or {}).get("required_action")
        outcome = {"status": status, "summary": summary, "next_action": next_action, "required_action": required}
        state.execute("INSERT INTO daily_outcomes(run_id,recorded_at,outcome) VALUES (?,?,?)",
                      (run_id, datetime.now(timezone.utc).isoformat(), json.dumps(outcome)))
        state.commit()
        return outcome
    finally:
        state.close()


def inventory(db, state, through):
    db.row_factory = sqlite3.Row
    available = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    output, missing = {}, []
    for table, (timestamp, identity, provenance) in SOURCES.items():
        if table not in available:
            missing.append(table)
            continue
        checkpoint = state.execute(
            "SELECT high_id,through_at FROM checkpoints WHERE source=?", (table,)).fetchone()
        high_id, since = checkpoint if checkpoint else (0, "1970-01-01T00:00:00+00:00")
        overlap = (datetime.fromisoformat(since) - timedelta(seconds=OVERLAP_SECONDS)).isoformat()
        # IDs discover late/backdated inserts. Full scans of mutable tables detect
        # changed state even if the writer retained its old timestamp.
        query, parameters = f"SELECT * FROM {table}", ()
        if identity:
            query += f" WHERE {identity}>? OR julianday({timestamp})>=julianday(?)"
            parameters = (high_id, overlap)
        new = 0
        for row in db.execute(query, parameters):
            fields = dict(row)
            if table == "junk_decision_log" and fields.get("duplicate_keeper_id") is None:
                # Schema 24 adds NULLs to legacy rows, not new human feedback in the overlap window.
                for key in ("duplicate_keeper_id", "duplicate_inputs_sha256", "duplicate_keeper_visibility"):
                    fields.pop(key, None)
            if table == "face_check_events" and fields.get("rival_cosine") is None:
                # The nullable schema-27 columns must not re-count historic answers in the overlap.
                fields.pop("rival_person_id", None)
                fields.pop("rival_cosine", None)
            payload = json.dumps(fields, sort_keys=True, separators=(",", ":"))
            digest = hashlib.sha256(payload.encode()).hexdigest()
            new += state.execute("INSERT OR IGNORE INTO seen VALUES (?,?)", (table, digest)).rowcount
        count = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        decisions = {}
        columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
        if "decision" in columns:
            decisions = dict(db.execute(f"SELECT decision,count(*) FROM {table} GROUP BY decision"))
        if identity:
            high_id = max(high_id, db.execute(f"SELECT coalesce(max({identity}),0) FROM {table}").fetchone()[0])
        state.execute("INSERT OR REPLACE INTO checkpoints VALUES (?,?,?)", (table, high_id, through))
        output[table] = {
            "rows": count, "new_observed_states": new, "provenance": provenance,
            "decisions": decisions, "high_id": high_id, "overlap_from": overlap,
            "id_checkpointed": bool(identity),
            "history_complete": False,
        }
    return output, missing


def scorecard(db):
    counts = {}
    queries = {
        "photos": "SELECT count(*) FROM photos",
        "face_labels_by_verification": "SELECT verified,count(*) FROM face_labels GROUP BY verified",
        "face_labels_matching_current_identity": """SELECT count(*) FROM face_labels l
            JOIN v_face_person fp ON fp.face_id=l.face_id AND fp.person_id IS l.person_id
            WHERE l.verified=1""",
        "verified_unknown_labels": "SELECT count(*) FROM face_labels WHERE verified=1 AND person_id IS NULL",
        "photo_context_confirmations": """SELECT superseded_at IS NULL AS current,person_id IS NULL AS unknown_face,
            count(DISTINCT edit_key),count(*) FROM photo_face_confirmations GROUP BY 1,2 ORDER BY 1,2""",
        "face_corrections_by_source": """SELECT source,count(*) FROM face_correction_events GROUP BY source""",
        "face_batch_label_writes": """SELECT b.action,count(DISTINCT b.batch_key),count(*),count(DISTINCT b.face_id),
            count(DISTINCT CASE WHEN u.undone=1 THEN b.batch_key END)
            FROM face_batch_label_events b LEFT JOIN face_suggestion_undo u ON u.id=b.suggestion_review_id
            AND u.owner_id=b.owner_id AND u.cluster_id=b.cluster_id AND u.person_id=b.person_id GROUP BY b.action""",
        "group_replay_answers_by_source": """SELECT a.version,a.reported_list,a.decision,a.preview_attested,
            count(*),sum(u.undone) FROM group_replay_answers a JOIN face_suggestion_undo u ON u.id=a.review_id
            GROUP BY a.version,a.reported_list,a.decision,a.preview_attested ORDER BY 1,2,3,4""",
        "picker_linked_named_matches": """SELECT count(*),count(DISTINCT face_id),
            count(CASE WHEN new_person_id IS NOT prior_person_id THEN 1 END) FROM face_correction_events
            WHERE source='picker_v1' AND prediction_id IS NOT NULL""",
        "face_check_events_by_step": """SELECT surface,event,count(*),count(DISTINCT face_id)
            FROM face_check_events GROUP BY surface,event""",
        "face_proposals_by_model_and_step": """SELECT model,event,count(*),count(DISTINCT face_id)
            FROM face_proposal_events GROUP BY model,event""",
        "face_check_latest_responses": """SELECT response,count(*) FROM (
            SELECT response,row_number() OVER (PARTITION BY owner_id,face_id ORDER BY id DESC) AS rank
            FROM face_check_events WHERE event='response') WHERE rank=1 GROUP BY response""",
        "manual_photo_decisions": "SELECT decision,count(*) FROM photos GROUP BY decision",
        "category_prediction_rows_not_human_truth": "SELECT count(*) FROM photo_label_predictions",
        "category_reviews_with_prediction": "SELECT count(*) FROM photo_label_reviews WHERE prediction_id IS NOT NULL",
        "duplicate_latest_pairs": """SELECT decision,count(*) FROM (
            SELECT f.decision,row_number() OVER (
              PARTITION BY f.owner_id,e.photo_id,e.keeper_id ORDER BY f.id DESC) AS rank
            FROM duplicate_feedback f JOIN duplicate_evaluations e ON e.id=f.evaluation_id)
            WHERE rank=1 GROUP BY decision""",
    }
    missing = []
    if "preview_confirmed" in {r[1] for r in db.execute("PRAGMA table_info(face_batch_label_events)")}:
        queries["face_batch_preview_receipts"] = """SELECT b.action,count(*),count(DISTINCT b.face_id),
            count(DISTINCT b.batch_key),sum(CASE WHEN u.undone=1 THEN 1 ELSE 0 END)
            FROM face_batch_label_events b LEFT JOIN face_suggestion_undo u ON u.id=b.suggestion_review_id
            WHERE b.preview_confirmed=1 GROUP BY b.action ORDER BY b.action"""
    if "duplicate_keeper_id" in {r[1] for r in db.execute("PRAGMA table_info(junk_decision_log)")}:
        queries["junk_decisions_with_pair_context"] = """SELECT duplicate_keeper_visibility,decision,count(*)
            FROM junk_decision_log WHERE duplicate_keeper_id IS NOT NULL GROUP BY duplicate_keeper_visibility,decision"""
    if "rival_person_id" in {r[1] for r in db.execute("PRAGMA table_info(face_check_events)")}:
        queries["face_check_winning_rival_outcomes"] = """
            WITH answers AS (
                SELECT r.*, row_number() OVER (PARTITION BY owner_id,face_id ORDER BY id DESC) AS rn
                FROM face_check_events r WHERE event IN ('response','skipped')
            )
            SELECT a.arm, count(*), sum(r.response='no_other' AND r.new_person_id=a.rival_person_id),
                   sum(r.response='yes'), sum(r.response='no_unknown' OR
                       (r.response='no_other' AND r.new_person_id<>a.rival_person_id))
            FROM answers r JOIN face_check_events a ON a.id=(
                SELECT id FROM face_check_events e WHERE e.owner_id=r.owner_id AND e.face_id=r.face_id
                AND e.event='assigned' AND e.id<r.id ORDER BY e.id DESC LIMIT 1)
            WHERE r.rn=1 AND r.response IN ('yes','no_other','no_unknown') AND r.prior_person_id=a.prior_person_id
              AND a.rival_person_id IS NOT NULL AND a.margin<0 GROUP BY a.arm ORDER BY a.arm"""
    for name, query in queries.items():
        try:
            counts[name] = [list(row) for row in db.execute(query)]
        except sqlite3.OperationalError as error:
            if not str(error).startswith("no such table:"):
                raise
            missing.append(name)
    progress = {}
    try:
        owners = [row[0] for row in db.execute("SELECT id FROM users")]
        for days in (1, 7):
            per_owner = [review_progress(db, owner, days) for owner in owners]
            progress[f"last_{days}_days"] = {
                key: sum(part[key] for part in per_owner)
                for key in per_owner[0]
            } if per_owner else {}
    except sqlite3.OperationalError as error:
        if not str(error).startswith(("no such table:", "no such column:")):
            raise
        missing.append("explicit_review_progress")
        progress = {}
    return {"counts": counts, "explicit_review_progress": progress, "unavailable_metrics": missing,
            "population_accuracy": None, "promotion_allowed": False,
            "reason": "Inventory only; independent held-out evaluation and provenance gates required."}


# Cumulative explicit human evidence. Each is deduplicated by item so repeat clicks,
# automatic predictions, assignments and exposures never count as progress.
EVIDENCE = {
    "face_checks_decisive": """SELECT count(*) FROM (SELECT DISTINCT owner_id,face_id FROM face_check_events
        WHERE event='response' AND response IN ('yes','no_other','no_unknown'))""",
    "faces_verified": "SELECT count(*) FROM face_labels WHERE verified=1",
    "face_rejections": "SELECT count(*) FROM face_label_rejections",
    "triaged_photos": "SELECT count(DISTINCT photo_id) FROM junk_decision_log",
    "duplicate_pairs": """SELECT count(*) FROM (SELECT DISTINCT f.owner_id,e.photo_id,e.keeper_id
        FROM duplicate_feedback f JOIN duplicate_evaluations e ON e.id=f.evaluation_id)""",
    "category_reviews": "SELECT count(*) FROM (SELECT DISTINCT owner_id,photo_id,label_id FROM photo_label_reviews)",
}
# Faces a human said do not belong to the automatic or suggested person, after a cutoff.
WRONG_IDENTITY_FACES = """SELECT count(*) FROM (
    SELECT face_id FROM face_label_rejections WHERE julianday(rejected_at)>=julianday(:since)
    UNION SELECT face_id FROM face_correction_events WHERE source IN ('picker_v1','face_check_v1')
      AND prior_person_id IS NOT NULL AND prior_person_id IS NOT new_person_id
      AND julianday(reviewed_at)>=julianday(:since)
    UNION SELECT face_id FROM face_check_events WHERE event='response'
      AND response IN ('no_other','no_unknown') AND julianday(created_at)>=julianday(:since))"""
# Decisive Face check answers per arm, one per face, attributed to the arm that assigned it.
ARM_ANSWERS = """SELECT a.arm,count(DISTINCT r.owner_id||':'||r.face_id) FROM face_check_events r
    JOIN face_check_events a ON a.owner_id=r.owner_id AND a.face_id=r.face_id
      AND a.event='assigned' AND a.arm IS NOT NULL
    WHERE r.event='response' AND r.response IN ('yes','no_other','no_unknown') GROUP BY a.arm"""
# Predeclared readiness gates. Meeting one triggers the next bounded evaluation; it
# never activates a model. Splits are still isolated by owner, day and family later.
GATES = {
    "face_check_strata_estimate": {"per_arm_decisive": 50,
        "action": "Compute the predeclared post-stratified wrong-person estimate and low-margin yield."},
    "face_adapter_retrain": {"wrong_identity_faces": 90, "splits": 3,
        "action": "Check unexposed owner/day/family-isolated split support after the time filter; "
                  "train and evaluate against the deployed baseline only if those independent gates pass."},
}
STALL_HOURS = 20
# A person answering the same item the same way again means a queue did not retire it
# (or a stale page is still open). Distinct counts hide this, so diagnose it separately.
REPEAT_ANSWERS = """SELECT count(*),count(DISTINCT pair) FROM (
    SELECT f.reviewed_at,f.owner_id||':'||e.photo_id||':'||e.keeper_id AS pair,
      coalesce(f.label,f.decision) AS answer,
      LAG(coalesce(f.label,f.decision)) OVER (PARTITION BY f.owner_id,e.photo_id,e.keeper_id
        ORDER BY f.id) AS prior
    FROM duplicate_feedback f JOIN duplicate_evaluations e ON e.id=f.evaluation_id)
    WHERE answer=prior AND julianday(reviewed_at)>=julianday(?)"""
REPEAT_LOOP_MIN = 5


def daily_progress(db, previous, now, code_version, deployed_version, independent_since=None):
    """Compare cumulative human evidence with the previous audit and choose the next action."""
    def scalar(query, parameters=()):
        try:
            return db.execute(query, parameters).fetchone()[0]
        except sqlite3.OperationalError as error:
            if str(error).startswith(("no such table:", "no such column:")):
                return None
            raise

    totals = {name: scalar(query) for name, query in EVIDENCE.items()}
    totals["face_corrections"] = scalar(f"SELECT count(DISTINCT face_id) FROM ({face_correction_rows(db)})")
    conflicts = scalar(f"SELECT count(*) FROM v_duplicate_pairs pair WHERE {DUPLICATE_CONFLICT}")
    try:
        arms = dict(db.execute(ARM_ANSWERS).fetchall())
    except sqlite3.OperationalError:
        arms = {}
    wrong = scalar(WRONG_IDENTITY_FACES, {"since": independent_since}) if independent_since else None
    window_start = previous["created_at"] if previous else None
    # Same overlap as checkpoints: app timestamps are second-precision. The funnel is diagnostic only.
    since = ((datetime.fromisoformat(window_start) - timedelta(seconds=OVERLAP_SECONDS)).isoformat()
             if window_start else "1970-01-01T00:00:00+00:00")

    def steps(surface, event):
        return scalar("""SELECT count(*) FROM face_check_events WHERE surface=? AND event=?
            AND julianday(created_at)>=julianday(?)""", (surface, event, since)) or 0

    funnel = {"banner_exposed": steps("banner", "exposed"), "banner_started": steps("banner", "started"),
              "banner_dismissed": steps("banner", "dismissed"), "page_assigned": steps("page", "assigned"),
              "page_exposed": steps("page", "exposed"), "page_responses": steps("page", "response"),
              "page_skipped": steps("page", "skipped"), "page_completed": steps("page", "completed")}
    try:
        repeats, repeated_items = db.execute(REPEAT_ANSWERS, (since,)).fetchone()
    except sqlite3.OperationalError:
        repeats, repeated_items = None, None
    outstanding = {
        "conflicts": conflicts,
        "triage": scalar("""SELECT count(*) FROM photos WHERE visibility='active'
            AND junk_tier='triage' AND decision IS NULL"""),
        "face_check_enabled": bool(scalar(
            "SELECT 1 FROM settings WHERE key='feedback.face_check_v1' AND value='true'")),
    }

    readiness = {}
    per_arm = min(arms.get("uniform", 0), arms.get("low_margin", 0))
    gate = GATES["face_check_strata_estimate"]
    readiness["face_check_strata_estimate"] = {
        "met": per_arm >= gate["per_arm_decisive"], "decisive_by_arm": arms,
        "required_per_arm": gate["per_arm_decisive"]}
    gate = GATES["face_adapter_retrain"]
    readiness["face_adapter_retrain"] = {
        "met": wrong is not None and wrong >= gate["wrong_identity_faces"],
        "wrong_identity_faces_since_cutoff": wrong, "required": gate["wrong_identity_faces"],
        "independent_wrong_identity_faces": None,  # Only the separate family/holdout evaluation can establish this.
        "independent_since": independent_since,
        "independence_verified": False}

    prior = (previous or {}).get("daily_progress") or {}
    prior_totals = prior.get("totals")
    deltas = ({name: (value or 0) - (prior_totals.get(name) or 0) for name, value in totals.items()}
              if prior_totals else None)
    hours = None
    if window_start:
        hours = (datetime.fromisoformat(now) - datetime.fromisoformat(window_start)).total_seconds() / 3600
    gained = sum(max(delta, 0) for delta in deltas.values()) if deltas else 0
    newly_ready = [name for name, state in readiness.items()
                   if state["met"] and not (prior.get("readiness") or {}).get(name, {}).get("met")]
    ready = [name for name, state in readiness.items() if state["met"]]

    looping = (repeats or 0) >= REPEAT_LOOP_MIN
    if code_version != deployed_version:
        bottleneck = "pending_deployment"
    elif looping:
        bottleneck = "repeat_answers"
    elif not conflicts and not outstanding["triage"] and not outstanding["face_check_enabled"]:
        bottleneck = "coverage_nothing_to_ask"
    elif funnel["banner_exposed"] + funnel["page_exposed"] == 0:
        bottleneck = "no_exposure_or_discovery"
    elif funnel["page_exposed"] and not funnel["page_responses"]:
        bottleneck = "abandonment"
    elif funnel["banner_exposed"] and not funnel["banner_started"] and not funnel["page_exposed"]:
        bottleneck = "invitation_not_acted_on"
    else:
        bottleneck = "unmeasured_help_improve_usage"

    if prior_totals is None:
        verdict, consecutive = "baseline", 0
    elif gained > 0 or newly_ready:
        verdict, consecutive = "progressing", 0
    elif hours is not None and hours < STALL_HOURS:
        verdict, consecutive = "too_soon", prior.get("consecutive_stalls", 0)
    else:
        verdict, consecutive = "stalled", prior.get("consecutive_stalls", 0) + 1

    if ready:
        required = {"kind": "advance_evaluation", "gates": ready,
                    "steps": [GATES[name]["action"] for name in ready]}
    elif bottleneck == "repeat_answers":
        required = {"kind": "improve_collection", "bottleneck": bottleneck,
                    "steps": ["People are re-answering items they already answered. Find which review queue "
                              "does not retire answered items (or which stale page is still served), fix it, "
                              "and add a drain test; do not count the repeats as progress."]}
    elif verdict == "stalled":
        required = {"kind": "improve_collection", "bottleneck": bottleneck,
                    "steps": ["Change the smallest in-app path that addresses the bottleneck, verify it, "
                              "and hand it off; do not merely request more labels."]}
    else:
        required = {"kind": "continue_collection", "bottleneck": None,
                    "steps": ["Keep Help improve priorities current; retire prompts that yield no useful evidence."]}
    return {"totals": totals, "since_previous": deltas, "new_evidence": gained,
            "previous_audit_at": window_start, "hours_since_previous": hours,
            "unresolved_conflicts": conflicts, "outstanding": outstanding, "funnel_since_previous": funnel,
            "repeat_answers_since_previous": {"answers": repeats, "items": repeated_items},
            "readiness": readiness, "newly_ready": newly_ready, "verdict": verdict,
            "consecutive_stalls": consecutive, "bottleneck": bottleneck, "required_action": required,
            "previous_required_action": prior.get("required_action"),
            "note": "Counts are explicit human evidence, not accuracy; readiness never activates a model."}


def summarize_logs(lines, limit=400):
    """Reduce bounded Docker timestamped logs without retaining paths or identities."""
    timestamps, statuses, severities = [], Counter(), Counter()
    count = 0
    for line in lines:
        count += 1
        if count > limit:
            raise ValueError("Log input exceeds declared line bound")
        timestamp = re.match(r"^(\d{4}-\d\d-\d\dT\S+)", line)
        if timestamp:
            timestamps.append(timestamp[1])
        status = re.search(r'HTTP/\d(?:\.\d)?"\s+(\d{3})\b', line)
        if status:
            statuses[status[1]] += 1
        for severity in ("ERROR", "WARNING", "Traceback"):
            if severity in line:
                severities[severity] += 1
    return {
        "lines": count, "line_limit": limit, "possibly_tail_truncated": count == limit,
        "earliest_returned": min(timestamps) if timestamps else None,
        "latest_returned": max(timestamps) if timestamps else None,
        "http_status_counts": dict(statuses), "severity_line_counts": dict(severities),
        "human_truth_events": 0,
        "limitations": "Requests are not human verification. Rotation/recreation may remove earlier logs.",
    }


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def approved_run():
    """Consume only the writable D: directory bound by the Windows ACL-checking launcher."""
    folder, receipt = Path("/audit-run"), Path("/run/photohost-audit-proof")
    mounts = [line.split() for line in Path("/proc/self/mountinfo").read_text().splitlines()]
    if not any(row[4] == str(receipt) and "ro" in row[5].split(",") and row[row.index("-") + 1] == "tmpfs"
               for row in mounts):
        raise RuntimeError("Run the Windows feedback audit launcher; its private host approval is missing")
    proof = receipt.lstat()
    if not stat.S_ISREG(proof.st_mode) or proof.st_uid != 0 or proof.st_mode & 0o077 or proof.st_size > 256:
        raise RuntimeError("Missing protected, read-only host audit approval")
    return match_run(folder, receipt.read_text("ascii"), mounts)


def match_run(folder, approval, mounts):
    match = re.fullmatch(r"(\d{8}T\d{6}-[0-9a-f]{8}) (\d+):(\d+) ([0-9a-f]{32})\n", approval)
    if not match:
        raise RuntimeError("Invalid host audit approval")
    run_id, dev, ino, nonce = match.groups()
    mount_root = f"/PhotoHost/work/recognition-improvement/{run_id}"
    if not any(row[3:5] == [mount_root, str(folder)] and "rw" in row[5].split(",")
               and row[row.index("-") + 1:row.index("-") + 3] == ["9p", r"D:\134"]
               for row in mounts):
        raise RuntimeError("Audit output is not the approved D: bind mount")
    directory = folder.lstat()
    if not stat.S_ISDIR(directory.st_mode) or (directory.st_dev, directory.st_ino) != (int(dev), int(ino)):
        raise RuntimeError("Audit output directory changed after its Windows access check")
    marker = folder / ".audit-bind"
    if set(folder.iterdir()) != {marker}:
        raise RuntimeError("Audit output directory is not fresh")
    probe = marker.lstat()
    if not stat.S_ISREG(probe.st_mode) or probe.st_nlink != 1 or probe.st_size != 32 or marker.read_text("ascii") != nonce:
        raise RuntimeError("Audit output does not match the private Windows directory")
    return run_id, folder


def run(source, private_root, code_version, deployed_version, context=None):
    if os.name != "posix":
        raise RuntimeError("Run feedback audits inside the dedicated photohost Linux distro")
    import fcntl
    import resource

    os.umask(0o077)
    private_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if private_root.stat().st_mode & 0o077:
        raise RuntimeError("Private audit directory must have mode 0700")
    with (private_root / "run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Recognition improvement lock is busy; no snapshot or experiment started") from None
        started = time.monotonic()
        cpu_started = time.process_time()
        now = datetime.now(timezone.utc).isoformat()
        run_id, folder = approved_run()
        # Persist intent before accessing production data. An incomplete directory
        # remains visible on failure rather than pretending the audit completed.
        write_json(folder / "intent.json", {
            "version": VERSION, "created_at": now, "code_version": code_version,
            "deployed_version": deployed_version, "technique": "read-only feedback inventory",
            "candidate": None, "test_holdout_access": False,
            "context": context or {},
        })
        fingerprint = snapshot(source, folder / "snapshot.sqlite")
        state = sqlite3.connect(private_root / "ledger.sqlite")
        try:
            initialize(state)
            state.execute("BEGIN IMMEDIATE")
            previous = state.execute("SELECT id,report FROM runs ORDER BY created_at DESC,rowid DESC LIMIT 1").fetchone()
            previous_report = json.loads(previous[1]) if previous else None
            previous_outcome = state.execute(
                "SELECT outcome FROM daily_outcomes WHERE run_id=? ORDER BY id DESC LIMIT 1",
                (previous[0],)).fetchone() if previous else None
            with closing(readonly(folder / "snapshot.sqlite")) as db:
                sources, missing = inventory(db, state, now)
                progress = daily_progress(db, previous_report, now, code_version, deployed_version,
                                          (context or {}).get("adapter_independent_since"))
                progress["previous_outcome"] = json.loads(previous_outcome[0]) if previous_outcome else None
                progress["previous_action_unrecorded"] = bool(
                    progress["previous_required_action"] and not previous_outcome)
                report = {
                    "version": VERSION, "run_id": run_id, "created_at": now,
                    "code_version": code_version, "deployed_version": deployed_version,
                    "snapshot_sha256": fingerprint, "sources": sources, "missing_tables": missing,
                    "previous_audit_at": previous_report["created_at"] if previous_report else None,
                    "scorecard": scorecard(db), "daily_progress": progress, "provenance_gaps": GAPS,
                    "log_status": ("Sanitized bounded summaries supplied in context; inspect coverage gaps."
                                   if context and context.get("logs") else
                                   "Not collected by this tool; inspect bounded service logs separately."),
                    "context": context or {}, "activated": False,
                    "elapsed_seconds": time.monotonic() - started,
                    "cpu_seconds": time.process_time() - cpu_started,
                    "peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                    "snapshot_bytes": (folder / "snapshot.sqlite").stat().st_size,
                }
            state.execute("INSERT INTO runs VALUES (?,?,?)", (run_id, now, json.dumps(report)))
            state.commit()
        finally:
            state.close()
        write_json(folder / "report.json", report)
        write_json(private_root / "scorecard.json", report)
        return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--private-root", type=Path, required=True)
    parser.add_argument("--code-version")
    parser.add_argument("--deployed-version")
    parser.add_argument("--context", type=Path, help="Private JSON: prior holdout use, pending branches and gates")
    parser.add_argument("--check-storage", action="store_true", help="Check the host-approved output mount; do not audit")
    parser.add_argument("--record-outcome", metavar="RUN_ID",
                        help="Record what this daily run did about the audit's required action")
    parser.add_argument("--status", choices=sorted(OUTCOME_STATUSES))
    parser.add_argument("--summary", default="")
    parser.add_argument("--next-action", default="")
    args = parser.parse_args(argv)
    if args.check_storage:
        approved_run()
        return
    if args.record_outcome:
        if not args.status:
            parser.error("--record-outcome requires --status, --summary and --next-action")
        print(json.dumps(record_outcome(args.private_root, args.record_outcome, args.status,
                                        args.summary, args.next_action), indent=2))
        return
    if not (args.source and args.code_version and args.deployed_version):
        parser.error("--source, --code-version and --deployed-version are required for an audit")
    context = json.loads(args.context.read_text(encoding="utf-8")) if args.context else None
    report = run(args.source, args.private_root, args.code_version, args.deployed_version, context)
    print(json.dumps({"run_id": report["run_id"], "daily_progress": report["daily_progress"],
                      "scorecard": report["scorecard"],
                      "sources": report["sources"], "missing_tables": report["missing_tables"]}, indent=2))


if __name__ == "__main__":
    main()
