import json
import sqlite3

import numpy as np

from worker.evaluate_duplicates import (
    build_report,
    choose_threshold,
    confusion,
    feature_vector,
    fit_candidate,
    fit_logistic,
    grouped_split,
    load_feedback,
    predict,
)


def rows(count=300):
    result = []
    for index in range(count):
        identical = index % 2 == 0
        decision = "correct" if identical else "false_positive"
        mean = .2 if identical else 1.1
        result.append({
            "photo_id": index * 2 + 1, "keeper_id": index * 2 + 2,
            "decision": decision, "outcome": "propose", "version": "test",
            "evidence": json.dumps({"match_class": "tone_recompression",
                                    "checks": {"mean_error": mean, "face_count": 1,
                                               "face_mean_error": mean / 2}}),
            "candidate_visibility": "active", "keeper_visibility": "active",
            "evaluation_id": index + 1,
        })
    return result


def test_group_splits_prevent_pair_photo_and_duplicate_family_leakage():
    dataset = rows(100)
    dataset[0]["keeper_id"] = dataset[1]["photo_id"]
    families = {(row["photo_id"], row["keeper_id"]): str(i // 2)
                for i, row in enumerate(dataset)}
    split = grouped_split(dataset, families)
    assert split[(dataset[0]["photo_id"], dataset[0]["keeper_id"])] == split[
        (dataset[1]["photo_id"], dataset[1]["keeper_id"])]
    assert split == grouped_split(dataset, families)
    assert feature_vector(dataset[0]).shape == feature_vector(dataset[1]).shape


def test_feedback_loader_handles_pre_label_snapshots():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE duplicate_feedback(id INTEGER,owner_id INTEGER,decision TEXT,reviewed_at TEXT,
                                        evaluation_id INTEGER);
        CREATE TABLE duplicate_evaluations(id INTEGER,photo_id INTEGER,keeper_id INTEGER,outcome TEXT,
                                          evidence TEXT,version TEXT,evaluated_at TEXT);
        CREATE TABLE photos(id INTEGER,visibility TEXT);
        INSERT INTO duplicate_feedback VALUES (1,1,'correct','2026-01-01',1);
        INSERT INTO duplicate_evaluations VALUES (1,2,3,'propose','{}','v1','2026-01-01');
        INSERT INTO photos VALUES (2,'active');
        INSERT INTO photos VALUES (3,'active');
    """)
    assert load_feedback(db)[0]["label"] is None
    db.close()


def test_candidate_selects_on_validation_and_reports_heldout_only():
    dataset = rows()
    families = {(row["photo_id"], row["keeper_id"]): f"family:{i}"
                for i, row in enumerate(dataset)}
    split = grouped_split(dataset, families)
    result, artifact = fit_candidate(dataset, families, split)
    assert result["status"] == "evaluated_not_activated"
    assert result["selection"]["ridge_penalty"] in (.1, 1, 10)
    assert result["selection"]["validation_threshold"] >= 0
    assert result["heldout"]["confusion"]["false_positive"] == 0
    assert result["heldout"]["confusion"]["true_positive"] == result["splits"]["test"]["correct"]
    assert artifact["weights"] == result["candidate_model"]["weights"]
    all_families = {
        row["family_id"] for part in ("training_pairs", "validation_pairs", "heldout_pairs")
        for row in result[part]
    }
    assert len(all_families) == sum(result["splits"][part]["families"]
                                   for part in ("train", "validation", "test"))


def test_sparse_or_single_class_splits_skip_candidate_and_threshold_is_validated():
    dataset = rows(10)
    families = {(row["photo_id"], row["keeper_id"]): str(i) for i, row in enumerate(dataset)}
    split = grouped_split(dataset, families)
    result, model = fit_candidate(dataset, families, split)
    assert result["status"].startswith("insufficient_")
    assert model is None
    assert confusion([1, 0, 1], [1, 1, 0]) == {
        "true_positive": 1, "false_positive": 1, "false_negative": 1, "true_negative": 0}
    assert choose_threshold([1, 0], [.9, .8], .0) == .9


def test_baseline_report_stratifies_feedback_by_evaluation_outcome():
    class DB:
        def execute(self, *_):
            return [(100, 1), (100, 2)]

    dataset = rows(2)
    dataset[0]["outcome"] = "propose"
    dataset[0]["label"] = "exact_duplicate"
    dataset[0]["evidence"] = json.dumps({
        "match_class": "tone_recompression", "reason": "Passed strict detail checks"})
    dataset[1]["outcome"] = "abstain"
    dataset[1]["label"] = "keep_both"
    dataset[1]["evidence"] = json.dumps({
        "match_class": "uncertain", "reason": "Face detection incomplete"})
    families = {(row["photo_id"], row["keeper_id"]): str(i) for i, row in enumerate(dataset)}
    model = fit_logistic(np.stack([feature_vector(row) for row in dataset]),
                         np.array([1, 0]), 1)
    assert predict(model, np.stack([feature_vector(dataset[0])])).shape == (1,)
    report = build_report(DB(), {"captured_at": "test", "source_commit": "test", "snapshot_sha256": "test"},
                          dataset)
    assert report["latest_feedback"]["by_baseline_outcome"]["propose"]["correct"] == 1
    assert report["latest_feedback"]["labels"] == {
        "exact_duplicate": 1, "keep_both": 1}
    assert report["latest_feedback"]["by_baseline_outcome"]["abstain"]["false_positive"] == 1
    assert report["latest_feedback"]["by_abstention_reason"]["Passed strict detail checks"]["correct"] == 1
    assert report["latest_feedback"]["by_abstention_reason"]["Face detection incomplete"]["false_positive"] == 1
    assert report["baseline_detector"]["confusion_across_all_reviewed_pairs"]["false_positive"] == 0
