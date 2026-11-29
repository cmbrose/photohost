import hashlib

import numpy as np
import pytest

from contracts import connect, utcnow
from contracts.constants import FACE_VERSION
from contracts.migrate import migrate
from worker.train_faces import (
    experiment, fit_adapter, labeled_rows, pair_metrics, pair_scores, pair_threshold, promotion_check, recognition_metrics,
    recognition_scores, select_holdout, split_samples, training_sample, transform,
)


def test_training_uses_only_user_confirmed_faces_still_on_that_person(tmp_path):
    database = tmp_path / "photos.sqlite"
    migrate(database)
    db = connect("migrate", database)
    now = utcnow()
    db.execute("INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at) VALUES (1,1,?,'jpg',1,?)", ("1" * 64, now))
    db.execute("INSERT INTO face_clusters VALUES (1,'test',?)", (now,))
    db.executemany("INSERT INTO people(id,owner_id,name,hidden,created_at) VALUES (?,1,?,?,?)",
                   [(1, "Alex", 0, now), (2, "Taylor", 0, now), (3, None, 1, now)])
    db.execute("INSERT INTO cluster_person VALUES (1,1)")
    embedding = np.ones(512, dtype="<f4").tobytes()
    for face in range(1, 9):
        db.execute("INSERT INTO faces VALUES (?,1,.1,.1,.3,.3,.99,1,?)", (face, FACE_VERSION))
        db.execute("INSERT INTO vec_faces VALUES (?,?)", (face, embedding))
    # 1 confirmed, 2 inferred, 3 moved to Taylor, 4 confirmed for Taylor, 5 hidden person.
    db.executemany("INSERT INTO face_overrides VALUES (?,?)", [(3, 2), (4, 2), (5, 3), (6, None), (7, None)])
    db.executemany("INSERT INTO face_labels(face_id,person_id,labeled_at,verified) VALUES (?,?,?,?)",
                   [(1, 1, now, 1), (2, 1, now, 0), (3, 1, now, 1), (4, 2, now, 1),
                    (5, 3, now, 1), (6, None, now, 1), (7, None, now, 0), (8, None, now, 1)])
    db.executemany("INSERT INTO face_label_rejections VALUES (?,?,?)", [(4, 1, now), (6, 1, now)])
    db.close()
    db = connect("worker", database)
    result = labeled_rows(db)
    assert [(r["id"], r["person_id"]) for r in result] == [(1, 1), (4, 2), (6, None)]
    assert [r["rejected_people"] for r in result] == ["[]", "[1]", "[1]"]
    assert [r["supervision"] for r in result] == ["inherited", "unattributed", "unattributed"]
    db.close()


def test_face_holdouts_keep_capture_days_and_duplicate_chains_together():
    rows = [
        {"photo_id": 1, "taken_at_local": "2025-01-01T10:00:00", "group_id": None},
        {"photo_id": 2, "taken_at_local": "2025-01-01T18:00:00", "group_id": 9},
        {"photo_id": 3, "taken_at_local": "2025-01-02T18:00:00", "group_id": 9},
        {"photo_id": 3, "taken_at_local": None, "group_id": None},
    ]
    partitions = split_samples(rows)
    assert len(set(partitions)) == 1
    assert np.array_equal(partitions, split_samples(rows[::-1])[::-1])


def test_study_exclusion_reaches_a_labeled_face_through_an_unlabeled_photo(tmp_path):
    database = tmp_path / "photos.sqlite"
    migrate(database)
    with connect("migrate", database) as db:
        db.execute("INSERT INTO people(id,owner_id,name,created_at) VALUES (1,1,'Alex',?)", (utcnow(),))
        db.execute("INSERT INTO face_clusters VALUES (1,'test',?)", (utcnow(),))
        db.execute("INSERT INTO cluster_person VALUES (1,1)")
        for photo, day in [(1, "2025-01-01"), (2, "2025-01-01"), (3, "2025-01-02")]:
            db.execute("INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at,taken_at_local) VALUES (?,1,?,'jpg',1,?,?)",
                       (photo, f"{photo:064x}", utcnow(), day))
        db.executemany("INSERT INTO dup_group_members VALUES (?,10,?)", [(2, 1), (3, 0)])
        db.executemany("INSERT INTO faces VALUES (?,?,.1,.1,.3,.3,.99,1,?)", [(1, 1, FACE_VERSION), (3, 3, FACE_VERSION)])
        db.execute("INSERT INTO vec_faces VALUES (3,?)", (np.ones(512, dtype="<f4").tobytes(),))
        db.execute("INSERT INTO face_labels VALUES (3,1,?,1)", (utcnow(),))
        db.execute("""INSERT INTO face_blind_events(owner_id,face_id,study,item_key,binding,event,created_at)
                      VALUES (1,1,'fixture','item','binding','offered',?)""", (utcnow(),))
        row, = labeled_rows(db)
        assert row["id"] == 3 and row["supervision"] == "reserved_family"


def test_identity_holdout_expands_to_provide_strangers_in_both_evaluation_splits():
    ordered = sorted(
        range(20),
        key=lambda person: hashlib.sha256(f"face-adapter:1:person:{person}".encode()).digest(),
    )
    labels, splits = [], []
    for person in ordered:
        labels.extend((person, person, person))
        splits.extend((0, 3, 4))
    for split in (3, 4):
        labels.extend([ordered[4]] * 5)
        splits.extend([split] * 5)
    labels, splits = np.array(labels), np.array(splits)

    strangers, train, known = select_holdout(labels, splits)

    assert strangers.tolist() == ordered[:5]
    assert train.sum() == 15
    assert int(((splits == 3) & ~known).sum()) == 10
    assert int(((splits == 4) & ~known).sum()) == 10


def test_identity_holdout_honors_stricter_predeclared_support_without_training_strangers():
    ordered = sorted(range(40), key=lambda person:
                     hashlib.sha256(f"face-adapter:1:person:{person}".encode()).digest())
    labels = np.repeat(ordered, 36)
    splits = np.tile(np.repeat([0, 3, 4], 12), 40)

    strangers, train, known = select_holdout(labels, splits, minimum_holdout_faces=100)

    assert strangers.tolist() == ordered[:9]
    assert not np.any(train & np.isin(labels, strangers))
    for part in (3, 4):
        assert int(((splits == part) & ~known).sum()) == 108
        assert int(((splits == part) & known).sum()) == 372
    with pytest.raises(ValueError, match="below 10"):
        select_holdout(labels, splits, minimum_holdout_faces=9)
    with pytest.raises(ValueError, match="at least 100"):
        select_holdout(labels, splits, minimum_holdout_faces=100, direct=(splits != 4))


def test_supervised_adapter_learns_identity_despite_varying_nuisance():
    values, labels = [], []
    for person in range(3):
        for nuisance in (-4, -2, 0, 2, 4):
            value = np.zeros(4)
            value[person], value[3] = 1, nuisance
            values.append(value / np.linalg.norm(value))
            labels.append(person)
    values, labels = np.array(values), np.array(labels)
    center, projection, people = fit_adapter(values, labels, 1)
    learned = transform(values, center, projection, .75)
    base = float(values[0] @ values[4])
    assert float(learned[0] @ learned[4]) > base + .5
    assert float(learned[0] @ learned[4]) > float(learned[0] @ learned[5])
    assert people.tolist() == [0, 1, 2]
    with pytest.raises(ValueError, match="three people"):
        fit_adapter(values[labels < 2], labels[labels < 2], 1)


def test_pair_evaluation_counts_unordered_pairs_once():
    values = np.repeat(np.eye(2), 65, axis=0)
    labels = np.repeat([1, 2], 65)
    result = pair_metrics(pair_scores(values, labels), .8)
    assert result["same_person_pairs"] == 65 * 64
    assert result["different_person_pairs"] == 65 ** 2
    assert result["recall"] == 1
    assert result["false_match_rate"] == 0


def test_weak_group_mass_is_bounded_and_never_uses_an_evaluation_group():
    rows = [{"cluster_id": cluster, "supervision": source} for cluster, source in
            [(1, "individual"), (2, "preview"), (3, "individual"), (4, "preview"),
             (4, "inherited"), (8, "inherited"), (8, "inherited"), (8, "inherited"), (9, "unattributed")]]
    labels = np.array([1, 2, 3, 1, 1, 1, 1, 1, 1])
    splits = np.array([0, 0, 1, 3, 1, 0, 0, 0, 0]); direct = np.arange(len(rows)) < 4
    chosen, quality = training_sample(rows, labels, splits, (splits < 3) & direct, direct)
    assert chosen.tolist() == [0, 1, 2, 5, 6, 7]
    assert quality.tolist()[:3] == [1, 1, 1]
    assert quality[3:].sum() == pytest.approx(.25)
    # Three copies of the same weak exemplar must have the same influence as one.
    embeddings = np.vstack([np.eye(3), np.ones((3, 3))])
    fit = fit_adapter(embeddings, labels[chosen], 1, quality)
    single = fit_adapter(embeddings[:4], labels[chosen[:4]], 1, np.array([1, 1, 1, .25]))
    assert all(np.allclose(a, b) for a, b in zip(fit, single))


def test_verified_unknowns_are_background_not_a_shared_identity():
    values = np.array([[1., 0, 0], [0, 1., 0], [0, 0, 1.], [1., 1., 1.]])
    labels = np.array([1, 2, 3, -4])
    center, projection, people = fit_adapter(values, labels, 1)
    assert people.tolist() == [1, 2, 3]
    # The unknown has an explicit all-zero target, not a fourth identity class.
    targets = np.vstack((np.eye(3), np.zeros(3)))
    centered = values - center
    expected = np.linalg.solve(centered.T @ centered + np.eye(3), centered.T @ targets)
    assert np.allclose(projection, expected)


def test_photo_context_adds_only_training_examples_with_one_shared_photo_budget():
    rows = [{"photo_id": p, "cluster_id": cluster, "supervision": source} for p, cluster, source in
            [(1, 1, "individual"), (2, None, "individual"), (3, 3, "photo_context"),
             (3, None, "photo_context"), (4, 4, "photo_context"), (5, 5, "photo_context"),
             (6, 5, "individual"), (7, 7, "photo_context")]]
    labels = np.array([1, -2, 1, -4, 1, 1, 1, 99])
    splits = np.array([0, 0, 0, 0, 3, 0, 4, 0])
    direct = np.array([True, True, False, False, False, False, True, False])
    chosen, quality = training_sample(rows, labels, splits, direct & (splits < 3) & (labels >= 0), direct)
    assert chosen.tolist() == [0, 1, 2, 3]
    assert quality.tolist() == [1., 1., .125, .125]


def test_rejected_identity_assignments_are_reported_and_block_promotion():
    scores = (np.array([.9, .9, .9]), np.array([.2, .2, .2]), np.array([1, 2, 1]))
    result = recognition_metrics(scores, np.array([-1, 2, 3]), np.array([True, True, True]),
                                 np.array([False, True, True]), rejected=[[1], [1], [1]])
    assert result["rejected_person_accepted"] == 2
    assert result["faces_with_rejected_identities"] == 3
    base = {"correct": 5, "wrong": 2, "stranger_accepted": 1, "rejected_person_accepted": 0}
    pairs = {"recall": .5, "false_match_rate": .001}
    assert promotion_check(base, {**base, "correct": 6, "rejected_person_accepted": 1}, pairs, pairs) == [
        "More explicitly rejected identities accepted on held-out faces"]


def test_pair_threshold_respects_target_with_small_samples_and_ties():
    for negatives in (np.arange(1000, dtype=float), np.ones(1000), np.arange(10, dtype=float)):
        threshold = pair_threshold(negatives)
        assert np.mean(negatives >= threshold) <= .001


def test_recognition_evaluates_strangers_separately_and_rejects_ties():
    values = np.array([[1., 0], [0., 1], [1., 0], [1., 0], [2 ** -.5, 2 ** -.5]])
    labels = np.array([1, 2, 1, 3, 1])
    gallery = np.array([True, True, False, False, False])
    result = recognition_metrics(
        recognition_scores(values, labels, gallery), labels, ~gallery,
        np.isin(labels, [1, 2]))
    assert result["correct"] == 1
    assert result["wrong"] == 0
    assert result["stranger_faces"] == 1
    assert result["stranger_accepted"] == 1


def test_promotion_rejects_better_coverage_with_worse_safety():
    baseline = {"correct": 50, "wrong": 1, "stranger_accepted": 1}
    pairs = {"recall": .5, "false_match_rate": .001}
    candidate = {"correct": 70, "wrong": 2, "stranger_accepted": 2}
    reasons = promotion_check(baseline, candidate, pairs, {"recall": .7, "false_match_rate": .002})
    assert len(reasons) == 3
    assert not promotion_check(baseline, {**baseline, "correct": 60}, pairs, pairs)
    assert "No held-out faces with explicit rejected identities" in promotion_check(
        baseline, {**baseline, "correct": 60, "faces_with_rejected_identities": 0}, pairs, pairs)


def test_training_rejects_a_dataset_without_independent_holdouts():
    embedding = np.zeros(512, dtype="<f4")
    embedding[0] = 1
    rows = [
        {"id": i, "person_id": i % 8, "embedding": embedding.tobytes(),
         "photo_id": i, "taken_at_local": "2025-01-01T10:00:00", "group_id": None, "cluster_id": i,
         "supervision": "individual"}
        for i in range(120)
    ]
    with pytest.raises(ValueError, match="independent dates"):
        experiment(rows)


def test_experiment_consumes_unknown_corrections_without_learning_an_unknown_identity(monkeypatch):
    rows = []
    rng = np.random.default_rng(42)
    for person in range(1, 10):
        for _ in range(50):
            embedding = rng.normal(0, .005, 512).astype("<f4")
            embedding[person] += 1
            face = len(rows) + 1
            rows.append({"id": face, "person_id": person, "embedding": embedding.tobytes(),
                         "photo_id": face, "taken_at_local": None, "group_id": None,
                         "rejected_people": "[99]", "cluster_id": face, "supervision": "individual"})
    for _ in range(40):
        embedding = rng.normal(0, .005, 512).astype("<f4")
        embedding[20] += 1
        face = len(rows) + 1
        rows.append({"id": face, "person_id": None, "embedding": embedding.tobytes(),
                     "photo_id": face, "taken_at_local": None, "group_id": None,
                     "rejected_people": "[1]", "cluster_id": face, "supervision": "individual"})
    with monkeypatch.context() as patch:
        def forbidden_fit(*args):
            pytest.fail("Insufficient holdout support must block fitting")

        patch.setattr("worker.train_faces.fit_adapter", forbidden_fit)
        with pytest.raises(ValueError, match="at least 100"):
            experiment(rows, minimum_holdout_faces=100)
    report, artifact = experiment(rows)
    assert report["verified_unknown_faces"] == 40
    assert report["people"] == 9
    assert report["explicit_identity_rejections"] == len(rows)
    assert np.all(artifact["people"] > 0)
    partitions = split_samples(rows)
    unknown_training = int((partitions[-40:] < 3).sum())
    named_training = sum(partitions[i] < 3 and row["person_id"] not in report["held_out_people"]
                         for i, row in enumerate(rows[:-40]))
    assert report["training_faces"] == named_training + unknown_training
    assert "rejected_person_accepted" in report["candidate_test"]
    assert report["activated"] is False
