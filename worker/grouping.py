from datetime import datetime

import numpy as np

from contracts.db import face_feedback_enabled
from .models import FACE_VERSION, vector

MAX_FACE_BATCH = 128
MAX_DUP_BATCH = 96


def _time(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() if value else None
    except ValueError:
        return None


def _duplicates(db, photo, settings):
    distance = int(settings.get("group.phash_distance", 6))
    similarity = float(settings.get("group.embedding_similarity", .96))
    seconds = float(settings.get("group.time_seconds", 120))
    current = db.execute("SELECT embedding FROM vec_photos WHERE photo_id=?", (photo["id"],)).fetchone()
    embedding = np.frombuffer(current[0], dtype="<f4") if current else None
    timestamp = _time(photo["taken_at_local"])
    matches = {photo["id"]}
    if embedding is not None and photo["phash"] is not None and timestamp is not None:
        for candidate in db.execute(
                """SELECT p.id,p.phash,p.taken_at_local,v.embedding FROM photos p
                   JOIN vec_photos v ON v.photo_id=p.id
                   WHERE p.owner_id=? AND p.id<>? AND p.phash IS NOT NULL
                   AND datetime(p.taken_at_local) BETWEEN datetime(?, ?) AND datetime(?, ?)
                   ORDER BY p.id LIMIT 256""",
                (photo["owner_id"], photo["id"], photo["taken_at_local"], f"-{seconds} seconds",
                 photo["taken_at_local"], f"+{seconds} seconds")):
            taken = _time(candidate["taken_at_local"])
            if taken is None or abs(timestamp - taken) > seconds:
                continue
            hamming = ((photo["phash"] ^ candidate["phash"]) & ((1 << 64) - 1)).bit_count()
            if hamming <= distance and np.dot(embedding, np.frombuffer(candidate["embedding"], dtype="<f4")) >= similarity:
                matches.add(candidate["id"])
    groups = set()
    for member in matches:
        previous = db.execute("SELECT group_id FROM dup_group_members WHERE photo_id=?", (member,)).fetchone()
        if previous:
            groups.add(previous[0])
    ids, group_ids = sorted(matches), sorted(groups)
    where = ("p.owner_id=? AND (p.id IN (" + ",".join("?" for _ in ids) + ")"
             + (" OR d.group_id IN (" + ",".join("?" for _ in group_ids) + ")" if groups else "") + ")")
    parameters = [photo["owner_id"], *ids, *group_ids]
    source = " FROM photos p LEFT JOIN dup_group_members d ON d.photo_id=p.id WHERE " + where
    if db.execute("SELECT count(*)" + source, parameters).fetchone()[0] < 2:
        return [], False
    group = min(matches | groups)
    keeper = db.execute(
        "SELECT p.id" + source
        + " ORDER BY coalesce(p.sharpness,0) DESC,coalesce(p.width,0)*coalesce(p.height,0) DESC,"
        "coalesce(p.taken_at_local,p.ingested_at),p.id LIMIT 1", parameters).fetchone()[0]
    # Changed members only: large unions converge through bounded continuation passes.
    changed = list(db.execute(
        "SELECT p.id" + source
        + " AND (d.photo_id IS NULL OR d.group_id<>? OR d.suggested_keeper<>(p.id=?))"
        + " ORDER BY p.id LIMIT ?",
        [*parameters, group, keeper, MAX_DUP_BATCH + 1]))
    return [(r[0], group, int(r[0] == keeper)) for r in changed[:MAX_DUP_BATCH]], len(changed) > MAX_DUP_BATCH


def _nearby_unnamed(db, owner_id, value):
    # Named people are matched through their labeled gallery instead.
    return db.execute(
        """SELECT face_id,distance FROM vec_faces
           WHERE embedding MATCH ? AND k=16 AND face_id IN (
             SELECT f.id FROM faces f JOIN photos p ON p.id=f.photo_id
             WHERE p.owner_id=? AND f.model_version=? AND f.cluster_id IS NOT NULL
             AND NOT EXISTS (SELECT 1 FROM cluster_person cp JOIN people person ON person.id=cp.person_id
               WHERE cp.cluster_id=f.cluster_id AND person.owner_id=p.owner_id
               AND person.name IS NOT NULL AND person.hidden=0)) ORDER BY distance""",
        (value.tobytes(), owner_id, FACE_VERSION)).fetchall()


class _Gallery:
    """Labeled faces per named person, including single-face corrections."""

    def __init__(self, db, owner_id):
        named = "pe.owner_id=? AND pe.name IS NOT NULL AND pe.hidden=0 AND f.model_version=?"
        positives = list(db.execute(
            """SELECT fp.person_id,f.cluster_id,v.embedding FROM v_face_person fp
               JOIN faces f ON f.id=fp.face_id JOIN people pe ON pe.id=fp.person_id
               JOIN vec_faces v ON v.face_id=f.id WHERE """ + named, (owner_id, FACE_VERSION)))
        # Faces removed from a person's cluster are evidence of what that person is not.
        negatives = list(db.execute(
            """SELECT cp.person_id,v.embedding FROM face_overrides o JOIN faces f ON f.id=o.face_id
               JOIN cluster_person cp ON cp.cluster_id=f.cluster_id JOIN people pe ON pe.id=cp.person_id
               JOIN vec_faces v ON v.face_id=f.id
               WHERE (o.person_id IS NULL OR o.person_id<>cp.person_id) AND """ + named,
            (owner_id, FACE_VERSION)))
        self.targets = {}
        for person, cluster in db.execute(
                """SELECT cp.person_id,cp.cluster_id FROM cluster_person cp JOIN people pe ON pe.id=cp.person_id
                   WHERE pe.owner_id=? AND pe.name IS NOT NULL AND pe.hidden=0 ORDER BY cp.cluster_id""",
                (owner_id,)):
            self.targets.setdefault(person, []).append(cluster)
        self.people = np.asarray([r["person_id"] for r in positives], dtype=np.int64)
        self.clusters = [r["cluster_id"] for r in positives]
        self.vectors = self._matrix([r["embedding"] for r in positives])
        self.negative_people = np.asarray([r["person_id"] for r in negatives], dtype=np.int64)
        self.negative_vectors = self._matrix([r["embedding"] for r in negatives])

    @staticmethod
    def _matrix(blobs):
        if not blobs:
            return np.zeros((0, 512), dtype=np.float32)
        return np.stack([vector(np.frombuffer(b, dtype="<f4"), 512) for b in blobs])

    def match(self, value, threshold, margin):
        if not len(self.people):
            return None
        scores = self.vectors @ value
        best = {}
        for index, (person, score) in enumerate(zip(self.people.tolist(), scores.tolist())):
            if score > best.get(person, (-2, None))[0]:
                best[person] = (score, index)
        ranked = sorted(best.items(), key=lambda item: item[1][0], reverse=True)
        person, (score, index) = ranked[0]
        if score < threshold or (len(ranked) > 1 and score - ranked[1][1][0] < margin):
            return None
        rejected = self.negative_vectors[self.negative_people == person]
        if len(rejected) and float((rejected @ value).max()) >= score:
            return None
        targets = self.targets.get(person)
        if not targets:
            return None
        cluster = self.clusters[index] if self.clusters[index] in targets else targets[0]
        return cluster, person, score, ranked[1][1][0] if len(ranked) > 1 else None


def _average_linkage(values, threshold):
    """Group rows whose mean pairwise cosine similarity stays at or above threshold."""
    groups = [[index] for index in range(len(values))]
    if len(values) < 2:
        return groups
    similarity = values @ values.T
    np.fill_diagonal(similarity, -np.inf)
    sizes = np.ones(len(values))
    alive = np.ones(len(values), dtype=bool)
    while True:
        masked = np.where(alive[:, None] & alive[None, :], similarity, -np.inf)
        a, b = np.unravel_index(int(masked.argmax()), masked.shape)
        if masked[a, b] < threshold:
            break
        # Lance-Williams update keeps the exact mean similarity between merged groups.
        merged = (sizes[a] * similarity[a] + sizes[b] * similarity[b]) / (sizes[a] + sizes[b])
        similarity[a], similarity[:, a] = merged, merged
        similarity[a, a] = -np.inf
        sizes[a] += sizes[b]
        alive[b] = False
        groups[a].extend(groups[b])
        groups[b] = []
    return [sorted(group) for group in groups if group]


def _protected_cluster(db, cluster):
    return db.execute(
        """SELECT 1 WHERE EXISTS (SELECT 1 FROM cluster_person WHERE cluster_id=?)
           OR EXISTS (SELECT 1 FROM face_suggestion_reviews WHERE cluster_id=?)
           OR EXISTS (SELECT 1 FROM face_suggestion_undo WHERE cluster_id=?)""",
        (cluster, cluster, cluster)).fetchone() is not None


class _Clusters:
    """Embedding sums of unnamed clusters, so cluster scores are mean member similarity."""

    BATCH = 1024

    def __init__(self, db, owner_id):
        self.db, self.owner_id = db, owner_id
        self.sums, self.counts, self.owned = {}, {}, {}

    def load(self, cluster):
        if cluster not in self.sums:
            total, count = np.zeros(512), 0
            rows = self.db.execute(
                """SELECT v.embedding FROM faces f JOIN vec_faces v ON v.face_id=f.id
                   WHERE f.cluster_id=? AND f.model_version=?""", (cluster, FACE_VERSION))
            while blobs := rows.fetchmany(self.BATCH):
                total = total + np.sum([vector(np.frombuffer(b[0], dtype="<f4"), 512) for b in blobs], axis=0)
                count += len(blobs)
            self.sums[cluster], self.counts[cluster] = total, count
            self.owned[cluster] = _protected_cluster(self.db, cluster)
        return self.sums[cluster], self.counts[cluster]

    def add(self, cluster, value, owned=False):
        self.sums[cluster] = self.sums.get(cluster, np.zeros(512)) + value
        self.counts[cluster] = self.counts.get(cluster, 0) + 1
        self.owned.setdefault(cluster, owned)

    def score(self, value, cluster):
        total, count = self.load(cluster)
        return float(value @ total) / count if count else -1.0

    def nearby(self, value):
        found = [r["face_id"] for r in _nearby_unnamed(self.db, self.owner_id, value)]
        if not found:
            return set()
        return {r[0] for r in self.db.execute(
            "SELECT DISTINCT cluster_id FROM faces WHERE id IN (" + ",".join("?" for _ in found) + ")", found)}


def _face_assignments(db, photo, settings):
    named_threshold = float(settings.get("group.face_similarity", .6))
    threshold = float(settings.get("group.face_cluster_similarity", .35))
    batch = min(MAX_FACE_BATCH, max(1, int(settings.get("group.face_batch_size", MAX_FACE_BATCH))))
    rows = list(db.execute(
        """SELECT f.id,v.embedding FROM faces f JOIN photos p ON p.id=f.photo_id
           JOIN vec_faces v ON v.face_id=f.id
           WHERE p.owner_id=? AND p.original_state='present'
           AND f.model_version=? AND f.cluster_id IS NULL ORDER BY f.id LIMIT ?""",
        (photo["owner_id"], FACE_VERSION, batch + 1)))
    pending = [(r["id"], vector(np.frombuffer(r["embedding"], dtype="<f4"), 512)) for r in rows[:batch]]
    assignments, novel, new_clusters, merges, predictions = [], [], [], {}, []
    if not pending:
        return assignments, new_clusters, merges, predictions, False
    margin = float(settings.get("group.face_margin", .05))
    gallery = _Gallery(db, photo["owner_id"])
    clusters = _Clusters(db, photo["owner_id"])
    touched = set()

    for face_id, value in pending:
        named = gallery.match(value, named_threshold, margin)
        if named is not None:
            cluster, person, score, runner_up = named
            assignments.append((face_id, cluster))
            predictions.append((face_id, cluster, person, score, runner_up, named_threshold, margin))
            continue
        # Average linkage: the face must resemble the cluster as a whole, not one chained neighbour.
        scored = [(clusters.score(value, cluster), cluster) for cluster in clusters.nearby(value)]
        score, cluster = max(scored, default=(-1.0, None))
        if score >= threshold:
            assignments.append((face_id, cluster))
            clusters.add(cluster, value)
            touched.add(cluster)
        else:
            novel.append((face_id, value))
    values = np.asarray([value for _, value in novel], dtype=np.float64).reshape(-1, 512)
    for group in _average_linkage(values, threshold):
        cluster = -novel[group[0]][0]
        new_clusters.append(cluster)
        touched.add(cluster)
        for index in group:
            face_id, value = novel[index]
            assignments.append((face_id, cluster))
            clusters.add(cluster, value)

    # Consolidate touched unnamed clusters with similar unnamed neighbours that grew separately.
    def resolve(cluster):
        while cluster in merges:
            cluster = merges[cluster]
        return cluster

    for cluster in sorted(touched):
        cluster = resolve(cluster)
        clusters.load(cluster)
        if clusters.owned[cluster] or not clusters.counts[cluster]:
            continue
        centroid = vector(clusters.sums[cluster], 512)
        for other in sorted(clusters.nearby(centroid)):
            other, cluster = resolve(other), resolve(cluster)
            if other == cluster:
                continue
            other_sum, other_count = clusters.load(other)
            if clusters.owned[other] or not other_count:
                continue
            mean = float(clusters.sums[cluster] @ other_sum) / (clusters.counts[cluster] * other_count)
            if mean < threshold:
                continue
            # Existing ids survive over new ones, then the larger cluster, so labels stay stable.
            keep, drop = sorted((cluster, other), key=lambda c: (c < 0, -clusters.counts[c], c))
            merges[drop] = keep
            clusters.sums[keep] = clusters.sums[keep] + clusters.sums[drop]
            clusters.counts[keep] += clusters.counts[drop]
            cluster = keep
    assignments = [(face_id, resolve(cluster)) for face_id, cluster in assignments]
    new_clusters = [cluster for cluster in new_clusters if cluster not in merges]
    existing_merges = {drop: keep for drop, keep in ((d, resolve(d)) for d in merges) if drop > 0}
    return assignments, new_clusters, existing_merges, predictions, len(rows) > batch


def prepare_groups(db, photo, settings, now):
    """At most 128 face updates + 128 clusters + 96 duplicates + 96 invalidations, plus cluster merges."""
    duplicates, more_duplicates = _duplicates(db, photo, settings)
    assignments, new_clusters, merges, predictions, more_faces = _face_assignments(db, photo, settings)

    def commit(connection):
        if duplicates:
            connection.executemany(
                """INSERT INTO dup_group_members(photo_id,group_id,suggested_keeper) VALUES (?,?,?)
                   ON CONFLICT(photo_id) DO UPDATE SET group_id=excluded.group_id,
                   suggested_keeper=excluded.suggested_keeper""", duplicates)
            connection.executemany("DELETE FROM stage_runs WHERE photo_id=? AND stage='classify'",
                                   [(photo_id,) for photo_id, _, _ in duplicates])
        ids = {}
        for cluster in new_clusters:
            cursor = connection.execute("INSERT INTO face_clusters(model_version,created_at) VALUES (?,?)", (FACE_VERSION, now))
            ids[cluster] = cursor.lastrowid
        connection.executemany("UPDATE faces SET cluster_id=? WHERE id=?",
                               [(ids.get(cluster, cluster), face_id) for face_id, cluster in assignments])
        if predictions and face_feedback_enabled(connection):
            # Compute and commit are separate. Do not claim an effective named match if
            # someone changed the target mapping or explicitly labeled this face meanwhile.
            connection.executemany("""
                INSERT INTO face_named_predictions
                  (face_id,cluster_id,person_id,cosine,runner_up_cosine,min_cosine,min_margin,
                   face_model,matcher_version,predicted_at)
                SELECT ?,?,?,?,?,?,?,?,'named-exemplar:1',?
                WHERE EXISTS (SELECT 1 FROM cluster_person WHERE cluster_id=? AND person_id=?)
                  AND NOT EXISTS (SELECT 1 FROM face_overrides WHERE face_id=?)
                  AND NOT EXISTS (SELECT 1 FROM face_labels WHERE face_id=? AND verified=1)""",
                [(*row, FACE_VERSION, now, row[1], row[2], row[0], row[0]) for row in predictions])
        for drop, keep in merges.items():
            # Reviews can arrive after the grouping plan was computed.
            if _protected_cluster(connection, drop) or _protected_cluster(connection, keep):
                continue
            connection.execute("UPDATE faces SET cluster_id=? WHERE cluster_id=?", (keep, drop))
            connection.execute("DELETE FROM face_clusters WHERE id=?", (drop,))
    commit.more_work = more_faces or more_duplicates
    return commit
