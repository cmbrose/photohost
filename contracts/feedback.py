"""Counts of explicit reviews, not model accuracy or training progress."""

# A linked, deliberate junk acknowledgment resolves that review, not its negative label.
DUPLICATE_CONFLICT = """(SELECT f.decision FROM duplicate_feedback f JOIN duplicate_evaluations old
    ON old.id=f.evaluation_id WHERE old.photo_id=pair.photo_id AND old.keeper_id=pair.keeper_id
    AND f.owner_id=pair.owner_id ORDER BY f.id DESC LIMIT 1)='false_positive'
    AND EXISTS (SELECT 1 FROM photos c WHERE c.id=pair.photo_id AND c.decision='junk')
    AND NOT EXISTS (SELECT 1 FROM junk_decision_log j
        WHERE j.photo_id=pair.photo_id AND j.decision='junk'
        AND j.id=(SELECT max(latest.id) FROM junk_decision_log latest WHERE latest.photo_id=pair.photo_id)
        AND j.duplicate_feedback_id=(SELECT f.id FROM duplicate_feedback f JOIN duplicate_evaluations old
            ON old.id=f.evaluation_id WHERE old.photo_id=pair.photo_id AND old.keeper_id=pair.keeper_id
            AND f.owner_id=pair.owner_id ORDER BY f.id DESC LIMIT 1))"""


def face_correction_rows(db):
    query = """SELECT face_id,reviewed_at FROM face_correction_events
        WHERE source IN ('picker_v1','face_check_v1') AND prior_person_id IS NOT NULL AND prior_person_id IS NOT new_person_id"""
    # Historical snapshots predate blind application receipts.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='face_blind_name_applications'").fetchone():
        query += """ UNION ALL SELECT e.face_id,a.applied_at FROM face_blind_name_applications a
            JOIN face_blind_events e ON e.id=a.answer_id
            WHERE a.prior_person_id IS NOT NULL AND a.prior_person_id <> e.chosen_person_id"""
    return query


def recent_routine_confirmations(db, owner):
    """Return 50 only for a complete recent streak; do not score any faces to rank dashboard tasks."""
    answers = {}
    confirmed = set()
    pending = set()
    for face, event, prior, arm, priority, response, fresh in db.execute("""
            SELECT face_id,event,prior_person_id,arm,priority,response,
                   julianday(created_at) BETWEEN julianday('now','-1 day') AND julianday('now')
            FROM face_check_events NOT INDEXED
            WHERE id > (SELECT coalesce(max(id),0)-256 FROM face_check_events) AND owner_id=?
              AND event IN ('assigned','response','skipped') ORDER BY id DESC""", (owner,)):
        if event != "assigned":
            if len(answers) < 50:
                if face in answers or not fresh or response != "yes" or prior is None:
                    return 0
                answers[face] = prior
            continue
        if not fresh or priority or arm != "uniform" or prior is None or face in pending or face in confirmed:
            return 0
        if face not in answers:
            # Keep going can prepare ten more faces. A trailing routine batch
            # neither counts as answers nor erases the streak already completed.
            if confirmed or len(pending) >= 10:
                return 0
            pending.add(face)
            continue
        if answers[face] != prior:
            return 0
        confirmed.add(face)
        if len(confirmed) == 50:
            return len(confirmed)
    return 0


def review_progress(db, owner, days=7):
    queries = {
        "faces_verified": """SELECT count(*) FROM face_labels l
            JOIN faces f ON f.id=l.face_id JOIN photos p ON p.id=f.photo_id
            JOIN v_face_person fp ON fp.face_id=l.face_id AND fp.person_id IS l.person_id
            WHERE p.owner_id=:owner AND l.verified=1 AND julianday(l.labeled_at)>=julianday('now',:since)""",
        "face_checks": """SELECT count(DISTINCT face_id) FROM face_check_events
            WHERE owner_id=:owner AND event='response' AND response IN ('yes','no_other','no_unknown')
            AND julianday(created_at)>=julianday('now',:since)""",
        "face_corrections": f"""SELECT count(DISTINCT e.face_id) FROM ({face_correction_rows(db)}) e
            JOIN faces f ON f.id=e.face_id JOIN photos p ON p.id=f.photo_id
            WHERE p.owner_id=:owner AND julianday(e.reviewed_at)>=julianday('now',:since)""",
        "duplicate_pairs": """SELECT count(*) FROM (
            SELECT e.photo_id,e.keeper_id FROM duplicate_feedback f
            JOIN duplicate_evaluations e ON e.id=f.evaluation_id
            WHERE f.owner_id=:owner AND julianday(f.reviewed_at)>=julianday('now',:since)
            GROUP BY e.photo_id,e.keeper_id)""",
        "category_reviews": """SELECT count(*) FROM (
            SELECT photo_id,label_id FROM photo_label_reviews
            WHERE owner_id=:owner AND julianday(reviewed_at)>=julianday('now',:since)
            GROUP BY photo_id,label_id)""",
        "triaged_photos": """SELECT count(DISTINCT j.photo_id) FROM junk_decision_log j
            JOIN photos p ON p.id=j.photo_id WHERE p.owner_id=:owner
            AND julianday(j.decided_at)>=julianday('now',:since)""",
    }
    return {name: db.execute(query, {"owner": owner, "since": f"-{days} days"}).fetchone()[0]
            for name, query in queries.items()}
