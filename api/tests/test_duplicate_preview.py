import json
import sqlite3

import pytest

from contracts import connect, utcnow
from contracts.constants import DUPLICATE_SHADOW_VERSION
from api.tests.test_http import client, library  # noqa: F401


def evaluation(db, photo=3, keeper=2):
    pair = db.execute("SELECT * FROM v_duplicate_pairs WHERE photo_id=? AND keeper_id=?", (photo, keeper)).fetchone()
    return db.execute(
        """INSERT INTO duplicate_evaluations(photo_id,keeper_id,version,inputs,outcome,evidence,evaluated_at)
           VALUES (?,?,?,?,'propose',?,?)""",
        (photo, keeper, DUPLICATE_SHADOW_VERSION, pair["inputs"] if pair else "test",
         json.dumps({"match_class": "identical_pixels", "reason": "Identical decoded pixels", "checks": {}}),
         utcnow())).lastrowid


def test_preview_persistent_feedback_precision_and_safety(client, library):
    db = connect("migrate", library[0])
    eid = evaluation(db)
    assert client.get("/photos/api/contributions").json()["tasks"]["duplicates"] == 1
    before = [tuple(r) for r in db.execute("SELECT id,decision,junk_tier,visibility FROM photos")]
    url = "/photos/api/duplicate-preview"
    result = client.get(url).json()
    assert result["mode"] == "shadow"
    assert len(result["items"]) == 1
    pair = result["items"][0]
    assert pair["proposal"] and pair["keeper"]["id"] == 2 and pair["candidate"]["id"] == 3
    assert result["summary"][0]["reviewed_precision"] is None
    feedback = f"{url}/{eid}/feedback"
    assert client.post(feedback, json={"decision": "false_positive"}).status_code == 200
    result = client.get(url + "?view=reviewed").json()
    assert result["items"][0]["feedback"]["decision"] == "false_positive"
    assert result["items"][0]["proposal"] is False
    assert result["summary"][0]["false_positive"] == 1
    assert result["summary"][0]["reviewed_precision"] == 0
    assert client.post(feedback, json={"decision": "correct"}).status_code == 200
    progress = client.get("/photos/api/contributions").json()
    assert progress["tasks"]["duplicates"] == 0
    assert progress["progress"]["duplicate_pairs"] == 1
    result = client.get(url + "?view=reviewed").json()
    assert result["summary"][0]["reviewed_precision"] == 1
    assert db.execute("SELECT count(*) FROM duplicate_feedback").fetchone()[0] == 2
    assert [tuple(r) for r in db.execute("SELECT id,decision,junk_tier,visibility FROM photos")] == before
    db.execute("UPDATE photos SET decision='keep' WHERE id=3")
    pair = client.get(url + "?view=reviewed").json()["items"][0]
    assert pair["protected_keep"] and not pair["proposal"]
    assert client.get(url).json()["items"] == []
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute("DELETE FROM duplicate_feedback")
    db.close()


def test_owner_pagination_keeper_changes_and_retry(client, library):
    db = connect("migrate", library[0])
    eid = evaluation(db)
    private = evaluation(db, 5, 2)
    url = "/photos/api/duplicate-preview"
    assert client.post(f"{url}/{private}/feedback", json={"decision": "correct"}).status_code == 404
    assert client.post(f"{url}/{private}/retry").status_code == 404
    assert client.post(f"{url}/{eid}/feedback", json={"decision": "junk"}).status_code == 422
    assert client.post(f"{url}/999/feedback", json={"decision": "correct"}).status_code == 404
    db.execute("INSERT INTO dup_group_members VALUES (1,100,0)")
    evaluation(db, 1, 2)
    first = client.get(url + "?limit=1").json()
    assert first["next_cursor"] == 1
    second = client.get(url + "?limit=1&after=1").json()
    assert second["items"][0]["photo_id"] == 3 and second["next_cursor"] is None
    assert client.post(f"{url}/{eid}/feedback", json={"decision": "false_positive"}).status_code == 200
    assert client.post(f"{url}/{eid}/retry").status_code == 200
    pair = client.get(url + "?after=1&view=all").json()["items"][0]
    assert pair["outcome"] is None and pair["rejected"]
    # Negative feedback remains a veto after a fresh evaluation of the same pair.
    latest = evaluation(db)
    assert not client.get(url + "?after=1&view=all").json()["items"][0]["proposal"]
    assert client.post(f"{url}/{latest}/feedback", json={"decision": "correct"}).status_code == 200
    assert client.get(url + "?after=1&view=all").json()["items"][0]["proposal"]
    db.execute("UPDATE dup_group_members SET suggested_keeper=(photo_id=1) WHERE group_id=100")
    pairs = client.get(url).json()["items"]
    assert all(p["keeper_id"] == 1 and p["outcome"] is None for p in pairs)
    db.close()


def test_review_filter_skips_latest_feedback_and_keeps_cursor_boundaries(client, library):
    db = connect("migrate", library[0])
    assert client.get("/photos/api/duplicate-preview?view=ready").json()["items"] == []
    db.execute("INSERT INTO dup_group_members VALUES (1,100,0)")
    first = evaluation(db, 1, 2)
    second = evaluation(db, 3, 2)
    assert [p["photo_id"] for p in client.get("/photos/api/duplicate-preview?view=ready").json()["items"]] == [1, 3]
    url = "/photos/api/duplicate-preview"
    assert [p["photo_id"] for p in client.get(url).json()["items"]] == [1, 3]
    assert client.get(url + "?limit=1").json()["next_cursor"] == 1
    assert [p["photo_id"] for p in client.get(url + "?limit=1&after=1").json()["items"]] == [3]
    client.post(f"{url}/{first}/feedback", json={"decision": "false_positive"})
    assert [p["photo_id"] for p in client.get(url + "?view=ready").json()["items"]] == [3]
    assert [p["photo_id"] for p in client.get(url).json()["items"]] == [3]
    assert [p["photo_id"] for p in client.get(url + "?view=reviewed").json()["items"]] == [1]
    assert [p["photo_id"] for p in client.get(url + "?view=all").json()["items"]] == [1, 3]
    # A later review of the same pair updates its reviewed state, without
    # allowing an older evaluation decision to determine the pair filter.
    client.post(f"{url}/{first}/feedback", json={"decision": "correct"})
    assert client.get(url + "?view=unreviewed").json()["items"][0]["photo_id"] == 3
    assert client.get(url + "?view=reviewed").json()["items"][0]["pair_feedback"]["decision"] == "correct"
    assert client.get(url + "?view=unknown").status_code == 422
    assert client.get(url + "?limit=1&view=reviewed").json()["next_cursor"] is None
    db.close()


def test_junk_keeper_ambiguous_group_and_unavailable_originals_are_not_proposed(client, library):
    db = connect("migrate", library[0])
    evaluation(db)
    url = "/photos/api/duplicate-preview"
    db.execute("UPDATE photos SET decision='junk' WHERE id=2")
    assert not client.get(url).json()["items"][0]["proposal"]
    db.execute("UPDATE photos SET decision=NULL,junk_tier='auto' WHERE id=2")
    assert not client.get(url).json()["items"][0]["proposal"]
    db.execute("UPDATE photos SET decision='keep' WHERE id=2")
    assert client.get(url).json()["items"][0]["proposal"]
    db.execute("UPDATE photos SET junk_tier='auto' WHERE id=3")
    assert not client.get(url).json()["items"][0]["proposal"]
    db.execute("INSERT INTO dup_group_members VALUES (1,100,1)")
    assert not client.get(url).json()["items"]
    db.execute("DELETE FROM dup_group_members WHERE photo_id=1")
    db.execute("UPDATE photos SET original_state='purged' WHERE id=3")
    assert not client.get(url).json()["items"]
    db.close()


def test_keep_both_on_a_junked_candidate_is_surfaced_but_never_changes_decisions(client, library):
    db = connect("migrate", library[0])
    eid = evaluation(db)
    url = "/photos/api/duplicate-preview"
    assert client.post("/photos/api/decisions", json={"photo_ids": [3], "decision": "junk"}).status_code == 200
    log = db.execute("SELECT count(*) FROM junk_decision_log").fetchone()[0]
    assert client.get(url).json()["keep_both_junk"] == 0
    assert client.post(f"{url}/{eid}/feedback", json={"decision": "false_positive"}).status_code == 200
    result = client.get(url + "?view=conflicts").json()
    assert result["keep_both_junk"] == 1
    assert client.get("/photos/api/contributions").json()["tasks"]["conflicts"] == 1
    assert [(p["photo_id"], p["keep_both_conflict"]) for p in result["items"]] == [(3, True)]
    # Review-time decisions are recorded; the junk decision itself is untouched.
    assert [tuple(r) for r in db.execute(
        "SELECT decision,candidate_decision,keeper_decision FROM duplicate_feedback")] == [
        ("false_positive", "junk", "undecided")]
    assert db.execute("SELECT decision FROM photos WHERE id=3").fetchone()[0] == "junk"
    assert db.execute("SELECT count(*) FROM junk_decision_log").fetchone()[0] == log
    # Only an explicit Keep resolves the conflict.
    assert client.post("/photos/api/photos/3/restore").status_code == 200
    result = client.get(url + "?view=conflicts").json()
    assert result["items"] == [] and result["keep_both_junk"] == 0
    assert client.get("/photos/api/contributions").json()["tasks"]["conflicts"] == 0
    assert not client.get(url + "?view=reviewed").json()["items"][0]["keep_both_conflict"]
    db.close()


def test_three_way_labels_are_feedback_only_and_separate_junk_decision_is_linked(client, library):
    db = connect("migrate", library[0])
    eid = evaluation(db)
    url = "/photos/api/duplicate-preview"
    original_decision = db.execute("SELECT decision FROM photos WHERE id=3").fetchone()[0]
    original_log_count = db.execute("SELECT count(*) FROM junk_decision_log").fetchone()[0]

    response = client.post(f"{url}/{eid}/feedback", json={"label": "redundant_near_duplicate"})
    assert response.status_code == 200
    feedback_id = response.json()["id"]
    assert response.json()["decision"] == "correct"
    assert response.json()["label"] == "redundant_near_duplicate"
    pair = client.get(url + "?view=reviewed").json()["items"][0]
    assert pair["pair_feedback"]["label"] == "redundant_near_duplicate"
    assert pair["pair_feedback"]["decision"] == "correct"
    assert db.execute("SELECT decision FROM photos WHERE id=3").fetchone()[0] == original_decision
    assert db.execute("SELECT count(*) FROM junk_decision_log").fetchone()[0] == original_log_count

    junk = client.post(f"{url}/feedback/{feedback_id}/decision", json={"decision": "junk"})
    assert junk.status_code == 200 and junk.json()["status"] == "junk"
    assert db.execute("SELECT decision FROM photos WHERE id=3").fetchone()[0] == "junk"
    assert tuple(db.execute(
        "SELECT decision,duplicate_feedback_id FROM junk_decision_log ORDER BY id DESC LIMIT 1"
    ).fetchone()) == ("junk", feedback_id)

    for label, decision in (("exact_duplicate", "correct"), ("keep_both", "false_positive")):
        result = client.post(f"{url}/{eid}/feedback", json={"label": label})
        assert result.status_code == 200
        assert result.json()["decision"] == decision
        assert result.json()["label"] == label
    assert client.post(f"{url}/{eid}/feedback", json={}).status_code == 422
    assert client.post(f"{url}/{eid}/feedback",
                       json={"label": "keep_both", "decision": "correct"}).status_code == 422
    assert client.post(f"{url}/feedback/{feedback_id}/decision",
                       json={"decision": "keep"}).status_code == 200
    assert db.execute("SELECT decision FROM photos WHERE id=3").fetchone()[0] == "keep"
    assert tuple(db.execute(
        "SELECT decision,duplicate_feedback_id FROM junk_decision_log ORDER BY id DESC LIMIT 1"
    ).fetchone()) == ("keep", feedback_id)
    db.close()


def test_deliberate_junk_acknowledgment_retires_only_the_current_conflict(client, library):
    db = connect("migrate", library[0])
    eid = evaluation(db)
    url = "/photos/api/duplicate-preview"
    client.post("/photos/api/decisions", json={"photo_ids": [3], "decision": "junk"})
    fid = client.post(f"{url}/{eid}/feedback", json={"label": "keep_both"}).json()["id"]
    # An unrelated junk decision is not an acknowledgment of the pair review.
    client.post("/photos/api/decisions", json={"photo_ids": [3], "decision": "junk"})
    assert client.get("/photos/api/contributions").json()["tasks"]["conflicts"] == 1
    before = dict(db.execute("SELECT * FROM photos WHERE id=3").fetchone())
    response = client.post(f"{url}/feedback/{fid}/decision",
                           json={"decision": "junk", "resolve_conflict": True})
    assert response.status_code == 200
    result = client.get(url + "?view=reviewed").json()["items"][0]
    assert not result["keep_both_conflict"] and result["rejected"] and not result["proposal"]
    assert client.get(url + "?view=conflicts").json()["items"] == []
    assert client.get("/photos/api/contributions").json()["tasks"]["conflicts"] == 0
    after = dict(db.execute("SELECT * FROM photos WHERE id=3").fetchone())
    for column in ("decision", "junk_tier", "visibility", "junk_tiered_at"):
        assert after[column] == before[column]
    assert tuple(db.execute("""SELECT decision,duplicate_feedback_id FROM junk_decision_log
        ORDER BY id DESC LIMIT 1""").fetchone()) == ("junk", fid)
    assert db.execute("SELECT count(*) FROM duplicate_feedback").fetchone()[0] == 1
    logs = db.execute("SELECT count(*) FROM junk_decision_log").fetchone()[0]
    assert client.post(f"{url}/feedback/{fid}/decision",
                       json={"decision": "junk", "resolve_conflict": True}).status_code == 409
    assert db.execute("SELECT count(*) FROM junk_decision_log").fetchone()[0] == logs
    # New shadow output cannot erase the human rejection or reopen its acknowledgment.
    client.post(f"{url}/{eid}/retry")
    evaluation(db)
    assert client.get("/photos/api/contributions").json()["tasks"]["conflicts"] == 0
    # New human feedback reopens the conflict; stale or repeated actions must not write.
    latest = client.post(f"{url}/{eid}/feedback", json={"label": "keep_both"}).json()["id"]
    assert client.get("/photos/api/contributions").json()["tasks"]["conflicts"] == 1
    logs = db.execute("SELECT count(*) FROM junk_decision_log").fetchone()[0]
    assert client.post(f"{url}/feedback/{fid}/decision",
                       json={"decision": "junk", "resolve_conflict": True}).status_code == 409
    assert db.execute("SELECT count(*) FROM junk_decision_log").fetchone()[0] == logs
    client.post("/photos/api/photos/3/restore")
    assert client.post(f"{url}/feedback/{latest}/decision",
                       json={"decision": "junk", "resolve_conflict": True}).status_code == 409
    assert db.execute("SELECT decision FROM photos WHERE id=3").fetchone()[0] == "keep"
    db.execute("""INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at)
        VALUES (6,2,?,'jpg',1,?)""", ("6" * 64, utcnow()))
    private = evaluation(db, 5, 6)
    foreign = db.execute("""INSERT INTO duplicate_feedback
        (evaluation_id,owner_id,decision,reviewed_at,candidate_decision,keeper_decision)
        VALUES (?,2,'false_positive',?,'junk','undecided')""", (private, utcnow())).lastrowid
    assert client.post(f"{url}/feedback/{foreign}/decision",
                       json={"decision": "junk", "resolve_conflict": True}).status_code == 404
    db.close()


def test_prefer_b_keeps_candidate_and_junks_keeper_in_one_linked_decision(client, library):
    db = connect("migrate", library[0])
    eid = evaluation(db)
    url = "/photos/api/duplicate-preview"
    fid = client.post(f"{url}/{eid}/feedback", json={"label": "keep_both"}).json()["id"]
    logs = db.execute("SELECT max(id) FROM junk_decision_log").fetchone()[0] or 0
    response = client.post(f"{url}/feedback/{fid}/decision", json={"decision": "prefer_candidate"})
    assert response.status_code == 200
    assert response.json() == {"status": "preferred", "kept": 3, "junk": 2}
    assert dict(db.execute("SELECT id,decision FROM photos WHERE id IN (2,3)").fetchall()) == {2: "junk", 3: "keep"}
    assert [tuple(row) for row in db.execute(
        "SELECT photo_id,decision,duplicate_feedback_id FROM junk_decision_log WHERE id>? ORDER BY id",
        (logs,))] == [(3, "keep", fid), (2, "junk", fid)]
    # An unrecoverable B cannot be kept, so nothing is written for either photo.
    db.execute("UPDATE photos SET original_state='unrecoverable',decision=NULL WHERE id=3")
    db.execute("UPDATE photos SET decision=NULL WHERE id=2")
    db.commit()
    assert client.post(f"{url}/feedback/{fid}/decision",
                       json={"decision": "prefer_candidate"}).status_code == 409
    assert [row[0] for row in db.execute("SELECT decision FROM photos WHERE id IN (2,3)")] == [None, None]
    db.close()


def test_relabeling_an_unresolved_conflict_refuses_the_old_client_loop(client, library):
    db = connect("migrate", library[0])
    eid = evaluation(db)
    url = "/photos/api/duplicate-preview"
    client.post("/photos/api/decisions", json={"photo_ids": [3], "decision": "junk"})
    fid = client.post(f"{url}/{eid}/feedback", json={"label": "keep_both"}).json()["id"]
    for body in ({"label": "keep_both"}, {"decision": "false_positive"}):
        response = client.post(f"{url}/{eid}/feedback", json=body)
        assert response.status_code == 409
        assert "Keep B or Leave B as junk" in response.json()["detail"]
    assert db.execute("SELECT count(*) FROM duplicate_feedback").fetchone()[0] == 1
    assert db.execute("SELECT decision FROM photos WHERE id=3").fetchone()[0] == "junk"
    assert client.post(f"{url}/feedback/{fid}/decision",
                       json={"decision": "junk", "resolve_conflict": True}).status_code == 200
    assert client.get(url + "?view=conflicts").json()["items"] == []
    db.close()


def test_lightweight_preview_preserves_queue_and_group_local_keeper_lookup(client, library):
    db = connect("migrate", library[0])
    evaluation(db)
    full = client.get("/photos/api/duplicate-preview?view=ready").json()
    light = client.get("/photos/api/duplicate-preview?view=ready&include_summary=false").json()
    assert full["summary"] and light["summary"] == []
    assert light["items"] == full["items"]
    assert light["keep_both_junk"] == full["keep_both_junk"]
    # Avoid the owner-wide photo scan for every candidate before finding its keeper.
    plan = [r[3] for r in db.execute(
        "EXPLAIN QUERY PLAN SELECT pair.* FROM v_duplicate_pairs pair WHERE pair.owner_id=1")]
    assert any("SEARCH kd USING INDEX ix_dup_group" in step for step in plan)
    assert any("SEARCH k USING INTEGER PRIMARY KEY" in step for step in plan)
    assert not any("SEARCH k USING INDEX ix_photos_timeline" in step for step in plan)
    db.close()

# Every answer a review queue offers must retire the item from that queue (or be refused),
# otherwise people loop on the same items. Add new views/actions here when the UI gains them.
QUEUE_EXITS = [
    ("ready", False, ("label", "exact_duplicate")),
    ("ready", False, ("label", "redundant_near_duplicate")),
    ("ready", False, ("label", "keep_both")),
    ("ready", True, ("label", "keep_both")),
    ("unreviewed", False, ("label", "exact_duplicate")),
    ("unreviewed", True, ("label", "keep_both")),
    ("conflicts", True, ("resolve", "keep")),
    ("conflicts", True, ("resolve", "junk")),
    ("conflicts", True, ("resolve", "prefer_candidate")),
]
# Outcomes a person may legitimately want for each queue. The original conflicts page offered
# only Keep, so "B really is junk" had no exit; checking offered answers alone cannot see that.
REQUIRED_EXITS = {
    ("ready", False): {"exact_duplicate", "redundant_near_duplicate", "keep_both"},
    ("ready", True): {"keep_both"},
    ("conflicts", True): {"keep", "junk", "prefer_candidate"},
}


def test_every_required_outcome_has_a_queue_exit():
    offered = {}
    for view, junk, (_, value) in QUEUE_EXITS:
        offered.setdefault((view, junk), set()).add(value)
    for key, required in REQUIRED_EXITS.items():
        assert required <= offered.get(key, set()), f"{key} lacks an exit for {required - offered.get(key, set())}"


@pytest.mark.parametrize("view,junk,action", QUEUE_EXITS)
def test_every_offered_answer_retires_the_item_from_its_queue(client, library, view, junk, action):
    db = connect("migrate", library[0])
    eid = evaluation(db)
    url = "/photos/api/duplicate-preview"
    if junk:
        client.post("/photos/api/decisions", json={"photo_ids": [3], "decision": "junk"})
    fid = None
    if view == "conflicts":
        fid = client.post(f"{url}/{eid}/feedback", json={"label": "keep_both"}).json()["id"]
    ids = lambda: [p["evaluation_id"] for p in client.get(f"{url}?view={view}").json()["items"]]
    assert ids() == [eid]
    kind, value = action
    if kind == "label":
        response = client.post(f"{url}/{eid}/feedback", json={"label": value})
    else:
        response = client.post(f"{url}/feedback/{fid}/decision",
                               json={"decision": value, "resolve_conflict": True})
    assert response.status_code == 200
    assert eid not in ids()
    db.close()
