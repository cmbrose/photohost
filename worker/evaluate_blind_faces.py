"""Freeze a paired name comparison or score its blinded answers on a consistent, offline snapshot."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile

import numpy as np


def digest(value):
    return hashlib.sha256(json.dumps(value, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


def difference(a, b):
    if a == b:
        return "same_name" if a is not None else "both_blank"
    if a is None:
        return "new_only"
    return "old_only" if b is None else "different_names"


def allocate(groups, budget):
    """Proportional allocation with positive probability for every non-empty stratum."""
    sizes = {k: len(v) for k, v in groups.items() if v}
    if budget < len(sizes):
        raise ValueError("Sampling budget must cover every stratum")
    quotas = {k: 1 for k in sizes}
    for _ in range(min(budget, sum(sizes.values())) - len(quotas)):
        k = max((k for k in sizes if quotas[k] < sizes[k]), key=lambda k: (sizes[k] / (quotas[k] + 1), k))
        quotas[k] += 1
    return quotas


def freeze(frame, destination, *, seed, disagreements=48, controls=12):
    if not seed or not frame["rows"] or not frame["models"] or "primary" not in frame["models"]:
        raise ValueError("A seeded, nonempty frame with a primary comparison is required")
    rows = frame["rows"]
    if len({r["face_id"] for r in rows}) != len(rows):
        raise ValueError("Repeated face in the sampling frame")
    ids = set(frame["roster_ids"])
    sampling_models = frame.get("sampling_models", sorted(frame["models"]))
    if "primary" not in sampling_models or not set(sampling_models) <= set(frame["models"]):
        raise ValueError("Sampling must include the primary and use only specified models")
    groups = defaultdict(list)
    for row in rows:
        if set(row["candidates"]) != set(frame["models"]):
            raise ValueError("Every model must score every subject")
        for value in (row["baseline"], *row["candidates"].values()):
            if value is not None and value not in ids:
                raise ValueError("A prediction is outside the frozen roster")
        strata = tuple(difference(row["baseline"], row["candidates"][k]) for k in sampling_models)
        groups[strata].append(row)
    def discord(k):
        return any(v not in ("same_name", "both_blank") for v in k)
    quotas = {}
    for flag, limit in [(True, disagreements), (False, controls)]:
        quotas.update(allocate({k: v for k, v in groups.items() if discord(k) == flag}, limit))
    if not any(discord(k) for k in groups):
        raise ValueError("No disagreements: do not ask for a control-only review")
    sample = []
    counts = {}
    for stratum, population in groups.items():
        name = "|".join(stratum)
        n = quotas[stratum]
        counts[name] = {"population": len(population), "sampled": n}
        ranked = sorted(population, key=lambda r: digest([seed, "sample", r["face_id"]]))
        for r in ranked[:n]:
            sample.append({**r, "stratum": name, "inclusion_probability": n / len(population),
                           "item_key": secrets.token_hex(16)})
    sample.sort(key=lambda r: digest([seed, "present", r["face_id"]]))
    if len(sample) > 128:
        raise ValueError("Manifest exceeds the review limit")
    directory = Path(destination)
    directory.mkdir(mode=0o700, exist_ok=False)
    def write(filename, obj):
        with (directory / filename).open("x", encoding="utf-8") as f:
            json.dump(obj, f, indent=2, allow_nan=False)
    timestamp = datetime.now(timezone.utc).isoformat()
    common = {"owner_id": frame["owner_id"], "study": frame["study"], "generated_at": timestamp,
              "roster_sha256": frame["roster_sha256"]}
    sealed = {**common, "seed": seed, "frame_digest": digest(frame), "models": frame["models"],
              "baseline_model": frame["baseline_model"], "roster_ids": frame["roster_ids"], "strata": counts,
              "sampling_models": sampling_models, "population": len(rows), "sample": sample}
    write("sealed.json", sealed)
    manifest = {**common, "version": 1, "entries": [
        {k: r[k] for k in ("face_id", "item_key", "state_sha256")} for r in sample]}
    write("face-blind-review.json", manifest)
    write("seal.json", {"sealed_sha256": digest(sealed), "manifest_sha256": digest(manifest)})
    return {"population": len(rows), "sample": len(sample), "strata": counts}


def original_answers(db, sealed):
    subjects = {r["item_key"]: (r["face_id"], digest([sealed["study"], sealed["owner_id"], sealed["roster_sha256"],
                r["face_id"], r["item_key"], r["state_sha256"]])) for r in sealed["sample"]}
    result = {}
    for key, face, binding, event, person in db.execute("""SELECT item_key,face_id,binding,event,chosen_person_id
        FROM face_blind_events WHERE study=? AND owner_id=? AND event NOT IN ('offered','exposed')
        AND julianday(created_at)>=julianday(?) ORDER BY id""",
        (sealed["study"], sealed["owner_id"], sealed["generated_at"])):
        if subjects.get(key) != (face, binding) or key in result:
            raise ValueError("Study membership or event uniqueness changed")
        if (event == "named") != (person is not None) or (person is not None and person not in sealed["roster_ids"]):
            raise ValueError("Invalid blind answer")
        result[key] = (event, person)
    return result


def corrected_answers(db, sealed, originals):
    answers = dict(originals)
    history, opened, closed = [], set(), set()
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='face_blind_redo_events'").fetchone():
        for rid, aid, key, prior, step, person in db.execute("""SELECT r.id,e.id,e.item_key,e.event,r.event,r.chosen_person_id
                FROM face_blind_events e JOIN face_blind_redo_events r ON r.answer_id=e.id
                WHERE e.study=? AND e.owner_id=? AND julianday(e.created_at)>=julianday(?) ORDER BY r.id""",
                (sealed["study"], sealed["owner_id"], sealed["generated_at"])):
            if prior not in ("none", "unsure") or originals.get(key) != (prior, None) or key in closed:
                raise ValueError("Invalid blind correction subject or sequence")
            if (step == "named") != (person is not None) or (person is not None and person not in sealed["roster_ids"]):
                raise ValueError("Invalid corrected name")
            if step == "reopened":
                if key in opened:
                    raise ValueError("Repeated blind correction")
                opened.add(key)
                del answers[key]  # The original is disputed until the reviewer explicitly retains or replaces it.
            elif key not in opened:
                raise ValueError("Blind correction was not reopened")
            elif step in ("offered", "exposed"):
                continue
            elif step in ("named", "none", "not_face", "unsure", "skipped", "invalidated"):
                answers[key] = originals[key] if step == "skipped" else (step, person)
                closed.add(key)
            else:
                raise ValueError("Unknown blind correction event")
            history.append((rid, aid, key, step, person))
    return answers, {"reopened": len(opened), "pending": len(opened - closed),
                     "outcomes": dict(Counter(row[3] for row in history if row[3] != "reopened")),
                     "history_sha256": digest(history)}


def read_answers(db, sealed):
    return corrected_answers(db, sealed, original_answers(db, sealed))[0]


def metrics(sealed, answers, model):
    counts = Counter()
    arm = {name: Counter() for name in ("old", "new")}
    strata = defaultdict(Counter)
    family_effect = defaultdict(float)
    effect = missing = 0.
    by_origin = defaultdict(Counter)
    for r in sealed["sample"]:
        h = r["stratum"]
        event, truth = answers.get(r["item_key"], ("unanswered", None))
        a, b = r["baseline"], r["candidates"][model]
        w = 1 / r["inclusion_probability"]
        family_effect[r["family"]] += 0.
        strata[h][event] += 1
        if event not in ("named", "none", "not_face"):
            if a != b:
                missing += w
            continue
        counts["decisive"] += 1
        counts["disagreements"] += a != b
        for key, p in (("old", a), ("new", b)):
            arm[key]["correct_names"] += event == "named" and p == truth
            arm[key]["wrong_names"] += p is not None and p != truth
            arm[key]["abstentions"] += p is None
            arm[key]["name_on_nobody_listed"] += event == "none" and p is not None
            arm[key]["name_on_nonface"] += event == "not_face" and p is not None
        # Primary estimand: extra correctly named faces per eligible detection (not accuracy among accepts).
        delta = int(event == "named" and b == truth) - int(event == "named" and a == truth)
        origin = by_origin[r["provenance"]]
        origin["decisive"] += 1
        origin["net_correct"] += delta
        counts["correct_gained"] += delta > 0
        counts["correct_lost"] += delta < 0
        wrong_delta = int(b is not None and b != truth) - int(a is not None and a != truth)
        counts["wrong_added"] += wrong_delta > 0
        counts["wrong_avoided"] += wrong_delta < 0
        effect += w * delta
        family_effect[r["family"]] += w * delta
    scale = 100 / sealed["population"]
    vals = np.array(list(family_effect.values()))
    interval = None
    if len(vals) >= 2 and not missing:
        rng = np.random.default_rng(814)
        boot = vals[rng.integers(len(vals), size=(4000, len(vals)))].sum(axis=1) * scale
        interval = np.percentile(boot, [2.5, 97.5]).tolist()
    return {"paired": dict(counts), "arms": {k: dict(v) for k, v in arm.items()},
            "by_stratum": {k: dict(v) for k, v in strata.items()}, "by_provenance": dict(by_origin),
            "represented_families": len(vals), "weighted_net_correct_pp": None if missing else effect * scale,
            "nonresponse_sensitivity_pp": [(effect - missing) * scale, (effect + missing) * scale],
            "exploratory_family_interval_pp": interval,
            "limits": "Weights refer only to this frozen eligible frame. Nonresponse bounds are not confidence intervals. Small family-cluster bootstrap is descriptive, not a promotion gate."}


def inspect_study(directory, snapshot, finalize=False, *, corrected=False):
    directory = Path(directory)
    sealed = json.loads((directory / "sealed.json").read_text())
    if digest(sealed) != json.loads((directory / "seal.json").read_text())["sealed_sha256"]:
        raise ValueError("Frozen predictions changed")
    db = sqlite3.connect(Path(snapshot).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        originals = original_answers(db, sealed)
        effective, revision = corrected_answers(db, sealed, originals)
    finally:
        db.close()
    answers = originals if finalize and not corrected else effective
    response = Counter(a[0] for a in answers.values())
    remaining = len(sealed["sample"]) - len(answers)
    status = {"selected": len(sealed["sample"]), "terminal": len(answers), "remaining": remaining,
              "decisive": sum(response[k] for k in ("named", "none", "not_face"))}
    if revision["reopened"] and (not finalize or corrected):
        status["correction"] = revision
    if finalize or corrected:
        target = directory / "final.json"
        if corrected:
            if not revision["reopened"] or revision["pending"]:
                raise ValueError("No completed correction set; only coverage is available")
            if not target.is_file():
                raise ValueError("Preserve the original --final result before writing a correction")
            status["original_final_sha256"] = hashlib.sha256(target.read_bytes()).hexdigest()
            status["sealed_sha256"] = digest(sealed)
            target = directory / f"corrected-{revision['history_sha256']}.json"
        if remaining and datetime.now(timezone.utc) < datetime.fromisoformat(sealed["generated_at"]) + timedelta(days=30):
            raise ValueError("The study is still open; only coverage is available")
        final = {**status, "study": sealed["study"], "comparisons": {k: metrics(sealed, answers, k) for k in sealed["models"]}}
        # Publish only a complete result, without clobbering another reader's one-look report.
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            report = Path(tmp) / "report.json"
            report.write_text(json.dumps(final, indent=2, allow_nan=False), encoding="utf-8")
            os.link(report, target)
        return final
    return status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    create = sub.add_parser("freeze")
    create.add_argument("--frame", type=Path, required=True)
    create.add_argument("--output", type=Path, required=True)
    create.add_argument("--seed", required=True)
    score = sub.add_parser("score")
    score.add_argument("--study-dir", type=Path, required=True)
    score.add_argument("--snapshot", type=Path, required=True)
    outputs = score.add_mutually_exclusive_group()
    outputs.add_argument("--final", action="store_true", help="Write the original one-look result")
    outputs.add_argument("--corrected", action="store_true", help="Write a separate result after all requested redos close")
    args = parser.parse_args()
    os.umask(0o077)
    if args.action == "freeze":
        result = freeze(json.loads(args.frame.read_text()), args.output, seed=args.seed)
    else:
        result = inspect_study(args.study_dir, args.snapshot, args.final, corrected=args.corrected)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
