"""Train an experimental local identity adapter; never change labels or activate it."""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path

import numpy as np

from contracts import connect, data_root, utcnow

from .models import FACE_VERSION, vector

SPLIT_VERSION = "face-adapter:1"
MAX_PER_PERSON = 200
MAX_FACES = 12000
SUPERVISION_VERSION = "face-supervision:3"
WEAK_GROUP_MASS = .25
DIRECT_SOURCES = {"individual", "preview", "selected_face"}


def sample_families(rows):
    """Keep capture days, duplicate groups and individual photos in one partition."""
    parents = {}

    def find(key):
        parents.setdefault(key, key)
        path = []
        while parents[key] != key:
            path.append(key)
            key = parents[key]
        for item in path:
            parents[item] = key
        return key

    def union(a, b):
        a, b = find(a), find(b)
        parents[max(a, b)] = min(a, b)

    for row in rows:
        photo = f"photo:{row['photo_id']}"
        if row["taken_at_local"]:
            union(photo, "day:" + row["taken_at_local"][:10])
        if row["group_id"] is not None:
            union(photo, f"duplicate:{row['group_id']}")
    return [find(f"photo:{row['photo_id']}") for row in rows]


def family_partitions(families):
    return np.array([int(hashlib.sha256((SPLIT_VERSION + family).encode()).hexdigest()[:8], 16) % 5
                     for family in families])


def split_samples(rows):
    return family_partitions(sample_families(rows))


def select_holdout(labels, splits, *, minimum_holdout_faces=10, direct=None):
    """Reserve enough whole identities to evaluate stranger rejection in both holdouts."""
    if minimum_holdout_faces < 10:
        raise ValueError("Holdout support cannot be below 10 faces")
    direct = np.ones(len(labels), dtype=bool) if direct is None else direct
    people = np.unique(labels[(labels >= 0) & direct])
    ordered = sorted(
        people,
        key=lambda person: hashlib.sha256(f"{SPLIT_VERSION}:person:{person}".encode()).digest(),
    )
    initial_count = max(2, len(people) // 5)
    validation, test = (splits == 3) & direct, (splits == 4) & direct
    for count in range(initial_count, len(ordered) + 1):
        strangers = np.asarray(ordered[:count])
        eligible = (labels >= 0) & ~np.isin(labels, strangers)
        train = (splits < 3) & eligible & direct
        known = np.isin(labels, np.unique(labels[train]))
        if min(train.sum(), (validation & known).sum(), (test & known).sum(),
               (validation & ~known).sum(), (test & ~known).sum()) >= minimum_holdout_faces:
            return strangers, train, known
    raise ValueError("Not enough independent dates/people for training, validation and stranger tests "
                     f"with at least {minimum_holdout_faces} faces in each population")


def fit_adapter(values, labels, ridge, quality=None):
    """Balanced ridge regression learns identity directions without changing ArcFace."""
    people = np.unique(labels[labels >= 0])
    if len(people) < 3 or ridge <= 0:
        raise ValueError("Training requires at least three people and positive regularization")
    targets = (labels[:, None] == people[None, :]).astype(float)
    quality = np.ones(len(labels)) if quality is None else np.asarray(quality)
    if quality.shape != labels.shape or not np.all(np.isfinite(quality) & (quality > 0)):
        raise ValueError("Training evidence weights must be positive and finite")
    weights = quality * (targets @ (1 / (quality @ targets)))
    background = labels < 0
    if background.any():
        weights[background] = quality[background] / quality[background].sum()
    weights *= quality.sum() / weights.sum()
    center = np.average(values, axis=0, weights=weights)
    centered = values - center
    gram = centered.T @ (centered * weights[:, None])
    projection = np.linalg.solve(
        gram + ridge * np.eye(values.shape[1]), centered.T @ (targets * weights[:, None]))
    return center, projection, people


def transform(values, center, projection, mix):
    learned = (values - center) @ projection
    learned /= np.maximum(np.linalg.norm(learned, axis=1, keepdims=True), 1e-12)
    return np.concatenate((np.sqrt(1 - mix) * values, np.sqrt(mix) * learned), axis=1)


def pair_scores(values, labels):
    same, different = [], []
    # Bounded intermediate matrices; every unordered pair is counted exactly once.
    for start in range(0, len(values), 128):
        stop = min(start + 128, len(values))
        similarity = values[start:stop] @ values.T
        upper = np.arange(len(values))[None, :] > np.arange(start, stop)[:, None]
        equal = labels[start:stop, None] == labels[None, :]
        same.append(similarity[upper & equal])
        different.append(similarity[upper & ~equal])
    if not same or not sum(len(a) for a in same) or not sum(len(a) for a in different):
        raise ValueError("Evaluation needs both same-person and different-person pairs")
    return np.concatenate(same), np.concatenate(different)


def pair_metrics(scores, threshold):
    positive, negative = scores
    return {
        "threshold": float(threshold),
        "same_person_pairs": len(positive), "different_person_pairs": len(negative),
        "recall": float(np.mean(positive >= threshold)),
        "false_match_rate": float(np.mean(negative >= threshold)),
    }


def pair_threshold(negative_scores, false_match_target=.001):
    """Choose a validation threshold with at most the target fraction accepted."""
    negatives = np.sort(negative_scores)
    if not len(negatives) or not 0 <= false_match_target < 1:
        raise ValueError("Threshold calibration needs negative pairs and a target in [0, 1)")
    allowed = int(len(negatives) * false_match_target)
    return float(np.nextafter(negatives[-allowed - 1], np.inf))


def recognition_scores(values, labels, gallery):
    people = np.unique(labels[gallery])
    if len(people) < 2:
        raise ValueError("Recognition evaluation needs at least two gallery people")
    similarities = values @ values[gallery].T
    per_person = np.stack([
        similarities[:, labels[gallery] == person].max(axis=1) for person in people
    ], axis=1)
    order = np.argsort(per_person, axis=1)[:, -2:]
    best = per_person[np.arange(len(values)), order[:, 1]]
    margin = best - per_person[np.arange(len(values)), order[:, 0]]
    return best, margin, people[order[:, 1]]


def recognition_metrics(scores, labels, mask, known, threshold=.6, margin=.05, rejected=None):
    best, gap, predicted = scores
    accepted = mask & (best >= threshold) & (gap >= margin)
    known_mask, unknown_mask = mask & known, mask & ~known
    result = {
        "known_faces": int(known_mask.sum()), "stranger_faces": int(unknown_mask.sum()),
        "correct": int((accepted & known_mask & (predicted == labels)).sum()),
        "wrong": int((accepted & known_mask & (predicted != labels)).sum()),
        "stranger_accepted": int((accepted & unknown_mask).sum()),
        "threshold": float(threshold), "margin": float(margin),
    }
    if rejected is not None:
        rejected_mask = np.array([bool(people) for people in rejected])
        result["faces_with_rejected_identities"] = int((mask & rejected_mask).sum())
        result["rejected_person_accepted"] = sum(
            bool(accepted[i]) and int(predicted[i]) in people for i, people in enumerate(rejected))
    return result


def promotion_check(baseline, candidate, base_pairs, candidate_pairs):
    reasons = []
    if candidate["correct"] <= baseline["correct"]:
        reasons.append("No improvement in correctly recognized held-out faces")
    if candidate["wrong"] > baseline["wrong"]:
        reasons.append("More wrong-person assignments on held-out faces")
    if candidate["stranger_accepted"] > baseline["stranger_accepted"]:
        reasons.append("More held-out strangers accepted as known people")
    if candidate.get("rejected_person_accepted", 0) > baseline.get("rejected_person_accepted", 0):
        reasons.append("More explicitly rejected identities accepted on held-out faces")
    if "faces_with_rejected_identities" in candidate and candidate["faces_with_rejected_identities"] == 0:
        reasons.append("No held-out faces with explicit rejected identities")
    if candidate_pairs["recall"] < base_pairs["recall"]:
        reasons.append("Same-person pair recall regressed")
    if candidate_pairs["false_match_rate"] > base_pairs["false_match_rate"]:
        reasons.append("Different-person pair false matches increased")
    return reasons


def training_sample(rows, labels, splits, train, direct, reserved_clusters=()):
    rng = np.random.default_rng(814)
    # A group's propagated labels cannot train against a directly reviewed member of
    # that group in validation/test, even when those photos were taken on different days.
    clusters = [row["cluster_id"] for row in rows]
    protected = {clusters[i] for i in np.flatnonzero((splits >= 3) & direct)}
    protected.update(reserved_clusters)
    by_person = {}
    context_unknown = []
    for i, row in enumerate(rows):
        if splits[i] >= 3 or (clusters[i] is not None and clusters[i] in protected):
            continue
        if row["supervision"] == "photo_context" and labels[i] < 0:
            context_unknown.append(i)
        elif labels[i] >= 0 and (row["supervision"] == "photo_context" or
                                  (row["supervision"] == "inherited" and clusters[i] is not None)):
            by_person.setdefault(labels[i], []).append(i)
    selected = []
    for person in np.unique(labels[train]):
        indices = np.flatnonzero(train & (labels == person))
        keep = rng.choice(indices, min(len(indices), MAX_PER_PERSON), replace=False)
        selected.extend(keep)
        weak = by_person.get(person, [])
        if weak and len(keep) < MAX_PER_PERSON:
            selected.extend(rng.choice(weak, min(len(weak), MAX_PER_PERSON - len(keep)), replace=False))
    background = np.flatnonzero((splits < 3) & direct & (labels < 0))
    keep = rng.choice(background, min(len(background), MAX_PER_PERSON), replace=False)
    selected.extend(keep)
    if len(keep) and context_unknown and len(keep) < MAX_PER_PERSON:
        selected.extend(rng.choice(context_unknown, min(len(context_unknown), MAX_PER_PERSON - len(keep)), replace=False))
    selected = np.array(sorted(selected), dtype=int)
    def evidence_group(i):
        return ("photo", rows[i]["photo_id"]) if rows[i]["supervision"] == "photo_context" else (labels[i], clusters[i])
    counts = Counter(evidence_group(i) for i in selected if not direct[i])
    quality = np.array([1. if direct[i] else WEAK_GROUP_MASS / counts[evidence_group(i)] for i in selected])
    return selected, quality


def experiment(rows, *, minimum_holdout_faces=10):
    if len(rows) > MAX_FACES:
        raise ValueError(f"Dataset exceeds the {MAX_FACES}-face evaluation limit; stratify before training")
    if any("supervision" not in row.keys() or "cluster_id" not in row.keys() for row in rows):
        raise ValueError("Supply face-level supervision provenance before evaluating independent dates or people")
    if all("family_key" in row.keys() for row in rows):
        families = [row["family_key"] for row in rows]
        split_scope = "all_library_photos"
    else:
        families = sample_families(rows)
        split_scope = "supplied_rows"
    input_counts = Counter(row["supervision"] for row in rows)
    reserved_clusters = {row["cluster_id"] for row in rows if row["supervision"] == "reserved_family"}
    usable = [(row, family) for row, family in zip(rows, families)
              if row["supervision"] in DIRECT_SOURCES or row["supervision"] in ("inherited", "photo_context")]
    if not usable:
        raise ValueError("No usable faces with documented supervision")
    rows, families = zip(*usable)
    values = np.stack([vector(np.frombuffer(r["embedding"], dtype="<f4"), 512) for r in rows]).astype(float)
    # Each unknown gets a distinct negative ID: unknown faces are never positive pairs.
    labels = np.array([r["person_id"] if r["person_id"] is not None else -r["id"] for r in rows])
    rejected = [json.loads(r["rejected_people"]) if "rejected_people" in r.keys() else [] for r in rows]
    splits = family_partitions(families)
    # These identities never appear in adapter training OR its recognition gallery.
    people = np.unique(labels[labels >= 0])
    direct = np.array([r["supervision"] in DIRECT_SOURCES for r in rows])
    strangers, train, known = select_holdout(labels, splits, minimum_holdout_faces=minimum_holdout_faces, direct=direct)
    validation, test = (splits == 3) & direct, (splits == 4) & direct
    selected, quality = training_sample(rows, labels, splits, train, direct, reserved_clusters)
    base_validation = recognition_metrics(recognition_scores(values, labels, train), labels, validation, known,
                                         rejected=rejected)
    base_test = recognition_metrics(recognition_scores(values, labels, train), labels, test, known, rejected=rejected)
    # Calibration uses validation only. The test partition is inspected for the selected candidate only.
    base_val_pairs = pair_scores(values[validation], labels[validation])
    base_threshold = pair_threshold(base_val_pairs[1])
    candidates = []
    winner = None
    for ridge in (1., 10., 100.):
        center, projection, trained_people = fit_adapter(values[selected], labels[selected], ridge, quality)
        for mix in (.1, .25, .5, .75):
            adapted = transform(values, center, projection, mix)
            scores = recognition_scores(adapted, labels, train)
            pairs = pair_scores(adapted[validation], labels[validation])
            threshold_pairs = pair_threshold(pairs[1])
            best = None
            for threshold in np.arange(.5, .851, .025):
                for margin in (.05, .1, .15):
                    result = recognition_metrics(scores, labels, validation, known, threshold, margin, rejected)
                    if (result["wrong"] <= base_validation["wrong"] and
                            result["stranger_accepted"] <= base_validation["stranger_accepted"] and
                            result["rejected_person_accepted"] <= base_validation["rejected_person_accepted"]):
                        if best is None or result["correct"] > best["correct"]:
                            best = result
            record = {"ridge": ridge, "mix": mix, "recognition": best,
                      "pairs": pair_metrics(pairs, threshold_pairs)}
            candidates.append(record)
            if best is not None:
                rank = (best["correct"], -best["stranger_accepted"], -best["wrong"], record["pairs"]["recall"])
                if winner is None or rank > winner[0]:
                    winner = (rank, center, projection, trained_people, record)
    if winner is None:
        raise ValueError("No candidate passed validation stranger-rejection limits")
    _, center, projection, trained_people, chosen = winner
    adapted = transform(values, center, projection, chosen["mix"])
    candidate_test = recognition_metrics(
        recognition_scores(adapted, labels, train), labels, test, known,
        chosen["recognition"]["threshold"], chosen["recognition"]["margin"], rejected)
    base_test_pairs = pair_metrics(pair_scores(values[test], labels[test]), base_threshold)
    candidate_test_pairs = pair_metrics(pair_scores(adapted[test], labels[test]), chosen["pairs"]["threshold"])
    reasons = promotion_check(base_test, candidate_test, base_test_pairs, candidate_test_pairs)
    fingerprint = hashlib.sha256(f"{SUPERVISION_VERSION}:{WEAK_GROUP_MASS}".encode())
    fingerprint.update(json.dumps([sorted(input_counts.items()), selected.tolist(), quality.tolist(), minimum_holdout_faces]).encode())
    for row, family in zip(rows, families):
        fingerprint.update(json.dumps([row["id"], row["person_id"], row["photo_id"],
                                       row["taken_at_local"], row["group_id"], row["cluster_id"], row["supervision"], family,
                                       row["rejected_people"] if "rejected_people" in row.keys() else "[]"]).encode())
        fingerprint.update(row["embedding"])
    report = {
        "created_at": utcnow(), "face_version": FACE_VERSION, "split_version": SPLIT_VERSION,
        "split_scope": split_scope,
        "dataset_sha256": fingerprint.hexdigest(), "labeled_faces": len(rows),
        "supervision_version": SUPERVISION_VERSION, "weak_group_mass": WEAK_GROUP_MASS,
        "input_by_source": dict(input_counts),
        "fitted_by_source": dict(Counter(rows[i]["supervision"] for i in selected)),
        "validation_by_source": dict(Counter(rows[i]["supervision"] for i in np.flatnonzero(validation))),
        "test_by_source": dict(Counter(rows[i]["supervision"] for i in np.flatnonzero(test))),
        "verified_unknown_faces": int((labels < 0).sum()),
        "explicit_identity_rejections": sum(map(len, rejected)),
        "people": len(people), "held_out_people": strangers.tolist(), "training_faces": len(selected),
        "validation_faces": int(validation.sum()), "test_faces": int(test.sum()),
        "minimum_holdout_faces": minimum_holdout_faces,
        "baseline": {"validation": base_validation, "test": base_test, "test_pairs": base_test_pairs},
        "candidates": candidates, "selected": chosen,
        "candidate_test": candidate_test, "candidate_test_pairs": candidate_test_pairs,
        "passes_safety_gate": not reasons, "rejection_reasons": reasons, "activated": False,
        "limitations": [
            "Only directly reviewed faces enter the adapter gallery, validation and test. Group-inherited and photo-context labels are training-only.",
            "Label provenance does not prove a sample is independent, unbiased or authorized for another look; respect private study reservations.",
            "Verified unknowns train zero identity targets; rejected identities are also checked in holdouts.",
            "Capture-day and duplicate-group holdouts reduce but cannot eliminate correlated photos.",
            "The number and diversity of held-out strangers may be small; inspect their sample count.",
            f"Whole identities are reserved until both validation and test contain at least {minimum_holdout_faces} "
            "known and stranger faces; training has the same minimum.",
            "Exploratory offline results are not a guarantee of accuracy on future photos.",
            "Candidate is never loaded automatically; labels and original embeddings are unchanged.",
        ],
    }
    return report, {"center": center, "projection": projection, "people": trained_people,
                    "mix": np.array(chosen["mix"]), "face_version": np.array(FACE_VERSION)}


def labeled_rows(db, limit=MAX_FACES + 1):
    """Keep provenance separate from the library's verified bit, also on older research snapshots."""
    data = [dict(row) for row in db.execute("""
        SELECT f.id,f.photo_id,f.cluster_id,l.person_id,l.labeled_at,p.owner_id,p.taken_at_local,d.group_id,v.embedding,
               o.face_id IS NOT NULL AS overridden,
               (SELECT json_group_array(r.person_id) FROM face_label_rejections r
                JOIN people rejected ON rejected.id=r.person_id AND rejected.owner_id=p.owner_id
                WHERE r.face_id=f.id AND r.person_id IS NOT l.person_id) AS rejected_people
        FROM face_labels l JOIN v_face_person fp ON fp.face_id=l.face_id AND fp.person_id IS l.person_id
        JOIN faces f ON f.id=l.face_id JOIN photos p ON p.id=f.photo_id JOIN vec_faces v ON v.face_id=f.id
        LEFT JOIN face_overrides o ON o.face_id=f.id
        LEFT JOIN people pe ON pe.id=l.person_id LEFT JOIN dup_group_members d ON d.photo_id=p.id
        WHERE l.verified=1 AND f.model_version=? AND
              ((pe.name IS NOT NULL AND pe.hidden=0 AND pe.owner_id=p.owner_id) OR
               (l.person_id IS NULL AND EXISTS (SELECT 1 FROM face_overrides o
                                               WHERE o.face_id=f.id AND o.person_id IS NULL)))
        ORDER BY f.id LIMIT ?""", (FACE_VERSION, limit))]
    if not data:
        return data
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    contextual = ({r[0] for r in db.execute("SELECT face_id FROM photo_face_confirmations WHERE superseded_at IS NULL")}
                  if "photo_face_confirmations" in tables else set())
    corrections = {}
    if "face_correction_events" in tables:
        for face, person, source in db.execute("SELECT face_id,new_person_id,source FROM face_correction_events ORDER BY id"):
            corrections[face] = (person, source)
    batches = {}
    if "face_batch_label_events" in tables:
        columns = {col[0] for col in db.execute("SELECT * FROM face_batch_label_events LIMIT 0").description}
        preview = "b.preview_confirmed" if "preview_confirmed" in columns else "0"
        for face, person, stamp, action, shown in db.execute(f"""SELECT b.face_id,b.person_id,b.labeled_at,b.action,{preview}
                FROM face_batch_label_events b LEFT JOIN face_suggestion_undo u ON u.id=b.suggestion_review_id
                WHERE b.suggestion_review_id IS NULL OR u.undone=0 ORDER BY b.id"""):
            batches[face] = (person, stamp, action, shown)
    reserved_photos = set()
    for table in ("face_blind_events", "face_proposal_events"):
        if table in tables:
            reserved_photos.update(r[0] for r in db.execute(
                f"SELECT DISTINCT f.photo_id FROM {table} e JOIN faces f ON f.id=e.face_id"))
    families = {}
    for owner in {r["owner_id"] for r in data}:
        owned = list(db.execute("""SELECT p.id AS photo_id,p.taken_at_local,d.group_id FROM photos p
            LEFT JOIN dup_group_members d ON d.photo_id=p.id WHERE p.owner_id=?""", (owner,)))
        members = {p["photo_id"]: family for p, family in zip(owned, sample_families(owned))}
        blocked = {family for photo, family in members.items() if photo in reserved_photos}
        reserved_photos.update(photo for photo, family in members.items() if family in blocked)
        families.update(members)
    for r in data:
        face, person = r["id"], r["person_id"]
        source = "inherited" if not r["overridden"] and r["cluster_id"] is not None and person is not None else "unattributed"
        batch = batches.get(face)
        if batch and batch[:2] == (person, r["labeled_at"]):
            if batch[3]:
                source = "preview"
            elif batch[2] == "select_faces":
                source = "selected_face"
        correction = corrections.get(face)
        if (r["overridden"] and correction and correction[0] == person
                and correction[1] in ("picker_v1", "face_check_v1")):
            source = "individual"
        if face in contextual:
            source = "photo_context"
        r["supervision"] = "reserved_family" if r["photo_id"] in reserved_photos else source
        r["family_key"] = families[r["photo_id"]]
    return data


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=data_root())
    parser.add_argument("--minimum-holdout-faces", type=int, default=10,
                        help="Minimum training faces and known/stranger faces per holdout (at least 10)")
    args = parser.parse_args(argv)
    db = connect("worker", args.root / "db" / "photos.sqlite")
    try:
        db.execute("BEGIN")
        rows = labeled_rows(db)
    finally:
        db.close()
    if len(rows) < 100:
        raise ValueError("At least 100 labeled faces are required")
    # Models may not share one person's identity space across different owners.
    owners = {r["owner_id"] for r in rows}
    if len(owners) != 1:
        raise ValueError("Training currently requires exactly one labeled owner")
    report, artifact = experiment(rows, minimum_holdout_faces=args.minimum_holdout_faces)
    output = args.root / "models" / "face-adapter"
    output.mkdir(parents=True, exist_ok=True)
    version = output / report["dataset_sha256"][:16]
    version.mkdir(exist_ok=True)
    with (version / "candidate.npz.tmp").open("wb") as stream:
        np.savez_compressed(stream, **artifact)
    os.replace(version / "candidate.npz.tmp", version / "candidate.npz")
    temporary = version / "report.json.tmp"
    temporary.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, version / "report.json")
    print(json.dumps({"report": str(version / "report.json"), **report}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
