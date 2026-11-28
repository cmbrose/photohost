"""Revisit existing unnamed clusters. Only the disposable ranking and cursor are writable here."""
import logging
import sqlite3
import time
from datetime import datetime, timedelta

import numpy as np

from contracts import transaction
from contracts.group_replay import VERSION, digest, eligible_members, gallery_inputs

CLUSTERS_PER_PAGE = 32
PAGE_SECONDS = 30
SWEEP_SECONDS = 3600
PAGE_BUDGET_SECONDS = .25
GALLERY_READ_SECONDS = .75


def unit_vectors(rows):
    values = np.stack([np.frombuffer(row["embedding"], dtype="<f4") for row in rows])
    norms = np.linalg.norm(values, axis=1, keepdims=True)
    if not np.all(np.isfinite(norms) & (norms > 0)):
        return None
    return values / norms


def prepare_gallery(inputs):
    if inputs is None:
        return None
    rows, families, signature = inputs
    vectors = unit_vectors(rows)
    if vectors is None:
        return None
    return (vectors, np.array([r["person_id"] for r in rows], dtype=object),
            [families.get(r["day"], r["day"]) for r in rows], families, signature)


def score_group(gallery, members):
    vectors, people, ref_families, families, _ = gallery
    values = unit_vectors(members)
    if values is None:
        return None
    group_families = {families.get(m["day"], m["day"]) for m in members}
    person = None
    strengths = []
    for matches in np.einsum("ij,kj->ik", values, vectors):
        winner = people[matches.argmax()]
        if winner is None or (person is not None and person != winner):
            return None
        person = winner
        rivals = matches[people != winner]  # Includes explicit Unknowns; they never vote for an identity.
        if not len(rivals):
            return None
        support = {}
        for i in np.flatnonzero(people == winner):
            family = ref_families[i]
            if family and family not in group_families:
                support[family] = max(support.get(family, -1), matches[i])
        if len(support) < 2:
            return None
        second = sorted(support.values(), reverse=True)[1]
        if second < .35 or second - rivals.max() < .05:
            return None
        strengths.append(float(second))
    preview = members[np.argmax(strengths)]["face_id"]
    return person, preview, min(strengths)


def replay_page(db, now, allowed=lambda: True):
    state = db.execute("SELECT after_cluster,through_cluster,due_at FROM group_replay_cursor WHERE singleton=1").fetchone()
    if state is not None and now < state["due_at"]:
        return 0
    after, through = state[:2] if state else (0, 0)
    through = through or db.execute("SELECT max(id) FROM face_clusters").fetchone()[0]
    if not through or not allowed():
        return 0

    visited, suggestions = [], []
    deadline = time.monotonic() + PAGE_BUDGET_SECONDS
    with db:
        db.execute("BEGIN")
        page = db.execute("SELECT id FROM face_clusters WHERE id>? AND id<=? ORDER BY id LIMIT ?",
                          (after, through, CLUSTERS_PER_PAGE)).fetchall()
        owner = None
        gallery = None
        for (cluster,) in page:
            if visited and time.monotonic() >= deadline:
                break
            members = eligible_members(db, cluster)
            if members and owner is not None and owner != members[0]["owner_id"]:
                break  # At most one gallery's worth of work per invocation.
            if members and owner is None:
                owner = members[0]["owner_id"]
                stop_read = time.monotonic() + GALLERY_READ_SECONDS
                db.set_progress_handler(lambda: time.monotonic() >= stop_read, 100)
                try:
                    gallery = prepare_gallery(gallery_inputs(db, owner))
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode != sqlite3.SQLITE_INTERRUPT:
                        raise
                    logging.getLogger(__name__).warning("Group replay gallery read budget reached; resuming on next page")
                    break  # Neither publish partial evidence nor checkpoint past this group.
                finally:
                    db.set_progress_handler(None, 0)
            visited.append(cluster)
            if members and gallery is not None and (result := score_group(gallery, members)):
                person, preview, score = result
                suggestions.append((cluster, owner, person, preview, VERSION, gallery[4], digest(members, gallery[3]), score, cluster))

    last = visited[-1] if visited else after
    finished = last >= through or len(visited) == len(page) < CLUSTERS_PER_PAGE
    due = datetime.fromisoformat(now) + timedelta(seconds=SWEEP_SECONDS if finished else PAGE_SECONDS)
    # The worker lock serializes pages. Commit ranking and checkpoint together;
    # the consumer verifies all inputs even if an owner edited them during scoring.
    with transaction(db):
        db.executemany("DELETE FROM group_replay_suggestions WHERE cluster_id=?", [(c,) for c in visited])
        db.executemany("""INSERT INTO group_replay_suggestions
            SELECT ?,?,?,?,?,?,?,? WHERE EXISTS (SELECT 1 FROM face_clusters WHERE id=?)""", suggestions)
        db.execute("INSERT OR REPLACE INTO group_replay_cursor VALUES (1,?,?,?)",
                   (0 if finished else last, 0 if finished else through, due.strftime("%Y-%m-%dT%H:%M:%SZ")))
    return len(visited)
