"""Offline, evaluation-only fit against human-reviewed duplicate pairs."""

import argparse
import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

EVAL_VERSION = "duplicate-feedback-eval:2"
PENALTIES = (.1, 1.0, 10.0)
METRICS = (
    "mean_error", "worst_tile_error", "max_error", "max_gradient_error",
    "face_mean_error", "face_max_error", "face_max_gradient_error",
)
REASONS = (
    "Face detection incomplete or outdated; only identical pixels can pass.",
    "Face location changed or face too small for expression checks.",
    "Original exceeds the 24-megapixel decode budget.",
    "Face counts differ.",
    "Tone change exceeds the conservative global adjustment range.",
    "Local scene/detail differences exceed strict residual limits.",
    "Transparency or multiple frames require manual review.",
)


def load_feedback(db):
    columns = {row[1] for row in db.execute("PRAGMA table_info(duplicate_feedback)")}
    label_column = "f.label" if "label" in columns else "NULL"
    return [dict(row) for row in db.execute(
        f"""WITH latest AS (
             SELECT f.id AS feedback_id,f.owner_id,f.decision,{label_column} AS label,f.reviewed_at,
                    e.id AS evaluation_id,e.photo_id,e.keeper_id,e.outcome,e.evidence,
                    e.version,e.evaluated_at,p.visibility AS candidate_visibility,
                    k.visibility AS keeper_visibility,
                    row_number() OVER (PARTITION BY f.owner_id,e.photo_id,e.keeper_id ORDER BY f.id DESC) AS rank
             FROM duplicate_feedback f JOIN duplicate_evaluations e ON e.id=f.evaluation_id
             JOIN photos p ON p.id=e.photo_id JOIN photos k ON k.id=e.keeper_id
           )
           SELECT * FROM latest WHERE rank=1 ORDER BY photo_id,keeper_id""")]


class _Components:
    def __init__(self):
        self.parents = {}

    def find(self, value):
        self.parents.setdefault(value, value)
        if self.parents[value] != value:
            self.parents[value] = self.find(self.parents[value])
        return self.parents[value]

    def union(self, first, second):
        a, b = self.find(first), self.find(second)
        if a != b:
            self.parents[max(a, b)] = min(a, b)


def family_ids(db, rows):
    """Connect all reviewed pairs through photos and existing duplicate groups."""
    components = _Components()
    for row in rows:
        components.union(f"photo:{row['photo_id']}", f"photo:{row['keeper_id']}")
    for group_id, photo_id in db.execute(
            """SELECT d.group_id,d.photo_id FROM dup_group_members d
               JOIN photos p ON p.id=d.photo_id WHERE p.owner_id=1 ORDER BY d.group_id,d.photo_id"""):
        key = ("group", group_id)
        components.union(f"group:{group_id}", f"photo:{photo_id}")
    return {
        (row["photo_id"], row["keeper_id"]): components.find(f"photo:{row['photo_id']}")
        for row in rows
    }


def grouped_split(rows, families, seed=20261119):
    """Deterministic 60/20/20 split; each connected photo/group family stays intact."""
    assignments = {}
    for family in set(families.values()):
        bucket = int(hashlib.sha256(f"{seed}:{family}".encode()).hexdigest()[:8], 16) % 10
        assignments[family] = "train" if bucket < 6 else "validation" if bucket < 8 else "test"
    return {
        (row["photo_id"], row["keeper_id"]): assignments[families[(row["photo_id"], row["keeper_id"])]]
        for row in rows
    }


def feature_vector(row):
    try:
        evidence = json.loads(row["evidence"] or "{}")
    except (TypeError, json.JSONDecodeError):
        evidence = {}
    checks = evidence.get("checks") or {}
    kind = evidence.get("match_class")
    reason = evidence.get("reason")
    values = [
        float(kind == "identical_pixels"),
        float(kind == "tone_recompression"),
        *(float(reason == known_reason) for known_reason in REASONS),
        float(row["outcome"] == "abstain"),
        float(row["outcome"] == "error"),
        float(row["outcome"] is None),
        float(row["candidate_visibility"] == "active" and row["keeper_visibility"] == "active"),
        float(checks.get("face_count") or 0),
        float(checks.get("face_count", 0) > 0),
    ]
    for key in METRICS:
        value = checks.get(key)
        values.extend((float(value) if isinstance(value, (int, float)) and np.isfinite(value) else 0.0,
                       float(isinstance(value, (int, float)) and np.isfinite(value))))
    for key in ("gain", "offset"):
        value = checks.get(key)
        if isinstance(value, list) and value and all(isinstance(item, (int, float)) for item in value):
            values.extend((float(min(value)), float(max(value))))
        else:
            values.extend((0.0, 0.0))
    return np.asarray(values, dtype=np.float64)


def _sigmoid(values):
    return 1 / (1 + np.exp(-np.clip(values, -40, 40)))


def fit_logistic(features, labels, penalty):
    mean = features.mean(axis=0)
    scale = features.std(axis=0)
    scale[scale < 1e-8] = 1
    design = np.column_stack((np.ones(len(features)), (features - mean) / scale))
    target = np.asarray(labels, dtype=np.float64)
    weights = np.zeros(design.shape[1])
    regularizer = np.diag(np.r_[0.0, np.full(design.shape[1] - 1, penalty)])
    for _ in range(100):
        probability = _sigmoid(design @ weights)
        gradient = design.T @ (probability - target) + regularizer @ weights
        curvature = probability * (1 - probability)
        hessian = (design.T * curvature) @ design + regularizer + np.eye(design.shape[1]) * 1e-8
        step = np.linalg.solve(hessian, gradient)
        weights -= step
        if np.max(np.abs(step)) < 1e-7:
            break
    return {"mean": mean.tolist(), "scale": scale.tolist(), "weights": weights.tolist(),
            "penalty": float(penalty)}


def predict(model, features):
    design = np.column_stack((
        np.ones(len(features)),
        (features - np.asarray(model["mean"])) / np.asarray(model["scale"]),
    ))
    return _sigmoid(design @ np.asarray(model["weights"]))


def log_loss(labels, probabilities):
    y = np.asarray(labels, dtype=float)
    p = np.clip(np.asarray(probabilities), 1e-9, 1 - 1e-9)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


def confusion(labels, predictions):
    y, p = np.asarray(labels, dtype=bool), np.asarray(predictions, dtype=bool)
    return {"true_positive": int(np.sum(y & p)), "false_positive": int(np.sum(~y & p)),
            "false_negative": int(np.sum(y & ~p)), "true_negative": int(np.sum(~y & ~p))}


def choose_threshold(labels, probabilities, maximum_false_positive_rate=.10):
    y, probabilities = np.asarray(labels, dtype=bool), np.asarray(probabilities)
    negatives = int((~y).sum())
    if not negatives:
        raise ValueError("Validation needs at least one false-positive pair")
    options = sorted(set([0.0, 1.0, *probabilities.tolist()]))
    eligible = []
    for threshold in options:
        predicted = probabilities >= threshold
        false_positive_rate = float((predicted & ~y).sum() / negatives)
        if false_positive_rate <= maximum_false_positive_rate:
            recall = float((predicted & y).sum() / max(1, int(y.sum())))
            eligible.append((recall, -false_positive_rate, threshold))
    return float(max(eligible)[2])


def evaluate_splits(rows, families):
    split = grouped_split(rows, families)
    family_splits = defaultdict(set)
    for pair, name in split.items():
        family_splits[families[pair]].add(name)
    assert all(len(names) == 1 for names in family_splits.values())
    counts = {name: {"pairs": 0, "families": set(), "correct": 0, "false_positive": 0,
                     "outcomes": Counter(), "baseline_confusion": None}
              for name in ("train", "validation", "test")}
    for row in rows:
        pair = (row["photo_id"], row["keeper_id"])
        part = split[pair]
        record = counts[part]
        record["pairs"] += 1
        record["families"].add(families[pair])
        record[row["decision"]] += 1
        record["outcomes"][row["outcome"] or "pending"] += 1
    for name in counts:
        subset = [row for row in rows if split[(row["photo_id"], row["keeper_id"])] == name]
        counts[name]["baseline_confusion"] = confusion(
            [row["decision"] == "correct" for row in subset],
            [row["outcome"] == "propose" for row in subset])
    return split, {name: {**value, "families": len(value["families"]),
                          "outcomes": dict(value["outcomes"])} for name, value in counts.items()}


def fit_candidate(rows, families, split):
    # This candidate predicts human duplicate judgments among reviewed pairs;
    # it is a review-ranking experiment, never a production junk decision.
    selected = list(rows)
    parts = {
        part: [row for row in selected if split[(row["photo_id"], row["keeper_id"])] == part]
        for part in ("train", "validation", "test")
    }
    summary = {part: {"pairs": len(items), "families": len({
        families[(row["photo_id"], row["keeper_id"])] for row in items}),
        "correct": sum(row["decision"] == "correct" for row in items),
        "false_positive": sum(row["decision"] == "false_positive" for row in items)}
        for part, items in parts.items()}
    if any(summary[p]["families"] < minimum for p, minimum in
           (("train", 8), ("validation", 4), ("test", 4))):
        return {"status": "insufficient_independent_families", "splits": summary}, None
    if any(not summary[p]["correct"] or not summary[p]["false_positive"] for p in parts):
        return {"status": "insufficient_class_diversity_per_split", "splits": summary}, None
    matrices = {part: np.stack([feature_vector(row) for row in items]) for part, items in parts.items()}
    labels = {part: np.asarray([row["decision"] == "correct" for row in items])
              for part, items in parts.items()}
    candidates = []
    for penalty in PENALTIES:
        model = fit_logistic(matrices["train"], labels["train"], penalty)
        probability = predict(model, matrices["validation"])
        candidates.append((log_loss(labels["validation"], probability), penalty, model, probability))
    validation_loss, penalty, model, validation_probability = min(candidates, key=lambda x: (x[0], x[1]))
    threshold = choose_threshold(labels["validation"], validation_probability)
    validation_prediction = validation_probability >= threshold
    validation_confusion = confusion(labels["validation"], validation_prediction)
    test_probability = predict(model, matrices["test"])
    test_prediction = test_probability >= threshold
    test_rows = parts["test"]
    heldout_fp = [row for row, truth, prediction in zip(test_rows, labels["test"], test_prediction)
                  if not truth and prediction]
    metrics = {
        "status": ("evaluated_no_positive_predictions" if not validation_prediction.any()
                   else "evaluated_not_activated"),
        "selection": {"ridge_penalty": penalty, "validation_log_loss": validation_loss,
                      "validation_threshold": threshold,
                      "validation_max_false_positive_rate": .10,
                      "validation_confusion": validation_confusion,
                      "validation_positive_predictions": int(validation_prediction.sum())},
        "splits": summary,
        "heldout": {"confusion": confusion(labels["test"], test_prediction),
                    "positive_predictions": int(test_prediction.sum()),
                    "accuracy": float(np.mean(labels["test"] == test_prediction)),
                    "precision": float(np.sum(labels["test"] & test_prediction) /
                                       max(1, int(test_prediction.sum()))),
                    "recall": float(np.sum(labels["test"] & test_prediction) /
                                    max(1, int(labels["test"].sum()))),
                    "false_positive_rate": float(np.sum(~labels["test"] & test_prediction) /
                                                 max(1, int((~labels["test"]).sum()))),
                    "log_loss": log_loss(labels["test"], test_probability),
                    "false_positive_pairs": [{"photo_id": row["photo_id"], "keeper_id": row["keeper_id"]}
                                             for row in heldout_fp]},
        "training_pairs": [{"photo_id": row["photo_id"], "keeper_id": row["keeper_id"],
                            "family_id": families[(row["photo_id"], row["keeper_id"])],
                            "decision": row["decision"], "label": row.get("label")} for row in parts["train"]],
        "validation_pairs": [{"photo_id": row["photo_id"], "keeper_id": row["keeper_id"],
                              "family_id": families[(row["photo_id"], row["keeper_id"])],
                              "decision": row["decision"], "label": row.get("label")}
                             for row in parts["validation"]],
        "heldout_pairs": [{"photo_id": row["photo_id"], "keeper_id": row["keeper_id"],
                           "family_id": families[(row["photo_id"], row["keeper_id"])],
                           "decision": row["decision"], "label": row.get("label"),
                           "predicted_duplicate": bool(prediction),
                           "score": float(score)} for row, prediction, score in
                          zip(test_rows, test_prediction, test_probability)],
        "candidate_model": model,
    }
    return metrics, model


def build_report(db, manifest, rows):
    families = family_ids(db, rows)
    split, splits = evaluate_splits(rows, families)
    outcomes = defaultdict(Counter)
    evidence_classes = defaultdict(Counter)
    reasons = defaultdict(Counter)
    false_positive_examples, missed_duplicate_examples = [], []
    baseline = confusion(
        [row["decision"] == "correct" for row in rows],
        [row["outcome"] == "propose" for row in rows])
    for row in rows:
        outcome = row["outcome"] or "pending"
        outcomes[outcome][row["decision"]] += 1
        try:
            match_class = json.loads(row["evidence"] or "{}").get("match_class") or "unknown"
        except json.JSONDecodeError:
            match_class = "invalid_evidence"
        evidence_classes[match_class][row["decision"]] += 1
        try:
            reason = json.loads(row["evidence"] or "{}").get("reason") or "unknown"
        except json.JSONDecodeError:
            reason = "invalid_evidence"
        reasons[reason][row["decision"]] += 1
        if outcome == "propose" and row["decision"] == "false_positive":
            false_positive_examples.append({"photo_id": row["photo_id"], "keeper_id": row["keeper_id"],
                                            "evaluation_id": row["evaluation_id"], "class": match_class})
        if outcome != "propose" and row["decision"] == "correct":
            missed_duplicate_examples.append({"photo_id": row["photo_id"], "keeper_id": row["keeper_id"],
                                              "evaluation_id": row["evaluation_id"],
                                              "baseline_outcome": outcome})
    candidate, _ = fit_candidate(rows, families, split)
    grouped = {str(outcome): dict(counts) for outcome, counts in outcomes.items()}
    report = {
        "evaluation_version": EVAL_VERSION,
        "purpose": "offline evaluation only; no production model, threshold, or proposal changes",
        "snapshot": {"path": manifest.get("database_path"), "captured_at": manifest["captured_at"],
                     "source_commit": manifest["source_commit"], "sha256": manifest["snapshot_sha256"]},
        "latest_feedback": {"pairs": len(rows),
                            "events_reduced_to_latest_per_pair": True,
                            "decisions": dict(Counter(row["decision"] for row in rows)),
                            "labels": dict(Counter(
                                row.get("label") or ("legacy_correct" if row["decision"] == "correct"
                                                     else "legacy_false_positive")
                                for row in rows)),
                            "by_baseline_outcome": grouped,
                            "by_evidence_class": {name: dict(counts)
                                                  for name, counts in evidence_classes.items()},
                            "by_abstention_reason": {name: dict(counts) for name, counts in reasons.items()},
                            "by_split": splits},
        "baseline_detector": {"definition": "pass exactly when linked evaluation outcome is propose",
                              "confusion_across_all_reviewed_pairs": baseline,
                              "false_positive_pairs": false_positive_examples,
                              "missed_duplicate_pairs": missed_duplicate_examples,
                              "current_photo_state": {"both_active": sum(
                                  row["candidate_visibility"] == "active" and row["keeper_visibility"] == "active"
                                  for row in rows),
                                  "either_not_active": sum(
                                      row["candidate_visibility"] != "active" or row["keeper_visibility"] != "active"
                                      for row in rows)}},
        "feature_candidate": candidate,
        "limitations": [
            "Human reviews are self-selected, not a random sample of all duplicate candidates.",
            "The UI permits reviews of proposed, abstained, error, and pending pairs; baseline outcomes are reported separately.",
            "Correlated photos and duplicate groups are connected and held out as a family; remaining real-world correlations may persist.",
            "A small number of held-out duplicate families yields high uncertainty; no confidence or calibration claim is made.",
            "The linear feature candidate predicts human labels among self-selected reviewed pairs; it does not model unrevised cases.",
            "The linear feature candidate is an evaluation aid, not a neural fine-tune or production activation.",
        ],
    }
    return report


def render_markdown(report):
    latest = report["latest_feedback"]
    baseline = report["baseline_detector"]
    candidate = report["feature_candidate"]
    lines = [
        "# Duplicate feedback offline evaluation",
        "",
        f"- Snapshot: `{report['snapshot']['sha256']}` captured {report['snapshot']['captured_at']}",
        f"- Latest reviewed pairs: **{latest['pairs']}**; binary outcomes: "
        f"`{json.dumps(latest['decisions'], sort_keys=True)}`; labels: "
        f"`{json.dumps(latest['labels'], sort_keys=True)}`",
        "- This is offline evaluation only. No proposal or production threshold was changed.",
        "",
        "## Baseline detector, stratified by review outcome",
        "",
        "| Baseline outcome | Correct duplicate | False positive |",
        "|---|---:|---:|",
    ]
    for outcome, counts in sorted(latest["by_baseline_outcome"].items()):
        lines.append(f"| {outcome} | {counts.get('correct', 0)} | {counts.get('false_positive', 0)} |")
    lines.extend(["", "Baseline confusion across reviewed pairs (pass = evaluation outcome `propose`):",
                  f"`{json.dumps(baseline['confusion_across_all_reviewed_pairs'], sort_keys=True)}`",
                  "", "Evidence classes and binary outcomes:",
                  f"`{json.dumps(latest['by_evidence_class'], sort_keys=True)}`",
                  "", "Evaluation reasons and labels:",
                  f"`{json.dumps(latest['by_abstention_reason'], sort_keys=True)}`",
                  "", "Group-held-out baseline pairs/families/classes:", ""])
    for part, values in latest["by_split"].items():
        lines.append(f"- {part}: {json.dumps(values, sort_keys=True)}")
    lines.extend(["",
                  "", "False-positive proposal examples (candidate, keeper):",
                  f"`{json.dumps(baseline['false_positive_pairs'], sort_keys=True)}`",
                  "", "Correct duplicates not proposed by the baseline:",
                  f"`{json.dumps(baseline['missed_duplicate_pairs'], sort_keys=True)}`",
                  "", "## Group-held-out review-ranking candidate", "",
                  f"Status: **{candidate['status']}**."])
    if candidate["status"] in ("evaluated_not_activated", "evaluated_no_positive_predictions"):
        lines.extend([
            f"Validation chose ridge penalty `{candidate['selection']['ridge_penalty']}` and threshold "
            f"`{candidate['selection']['validation_threshold']:.6g}` under a 10% maximum validation false-positive rate.",
            f"Validation confusion: `{json.dumps(candidate['selection']['validation_confusion'], sort_keys=True)}` "
            f"({candidate['selection']['validation_positive_predictions']} positive predictions).",
            f"Held-out confusion: `{json.dumps(candidate['heldout']['confusion'], sort_keys=True)}`.",
            f"Held-out positive predictions: `{candidate['heldout']['positive_predictions']}`.",
            f"Held-out precision `{candidate['heldout']['precision']:.3f}`, recall "
            f"`{candidate['heldout']['recall']:.3f}`, false-positive rate "
            f"`{candidate['heldout']['false_positive_rate']:.3f}`, accuracy "
            f"`{candidate['heldout']['accuracy']:.3f}`.",
            f"Held-out false-positive pairs: `{json.dumps(candidate['heldout']['false_positive_pairs'], sort_keys=True)}`.",
        ])
    lines.extend(["", "Split pairs/families/classes:", ""])
    for part, values in candidate["splits"].items():
        lines.append(f"- {part}: {json.dumps(values, sort_keys=True)}")
    lines.extend(["", "The candidate is for offline review prioritization only; it must not be used to auto-junk.",
                  "", "## Limitations", ""])
    lines.extend(f"- {item}" for item in report["limitations"])
    return "\n".join(lines) + "\n"


def write_report(database, manifest_path, output):
    manifest_path = Path(manifest_path)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    database = Path(database)
    digest = hashlib.sha256()
    with database.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    if digest.hexdigest() != manifest["snapshot_sha256"]:
        raise ValueError("Snapshot SHA-256 does not match the frozen manifest")
    db = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    try:
        rows = load_feedback(db)
        report = build_report(db, manifest, rows)
    finally:
        db.close()
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    (output / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (output / "report.md").write_text(render_markdown(report), encoding="utf-8")
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="Read-only frozen SQLite snapshot")
    parser.add_argument("--manifest", required=True, help="Snapshot manifest with SHA-256")
    parser.add_argument("--output", required=True, help="Dedicated evaluation-only output directory")
    args = parser.parse_args(argv)
    report = write_report(args.db, args.manifest, args.output)
    print(json.dumps({"pairs": report["latest_feedback"]["pairs"],
                      "decisions": report["latest_feedback"]["decisions"],
                      "candidate_status": report["feature_candidate"]["status"],
                      "output": str(Path(args.output))}, indent=2))


if __name__ == "__main__":
    main()
