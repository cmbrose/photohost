import sqlite3
import struct
from typing import get_args

import pytest

from api.app import SuggestionReview
from api.tests.test_http import client, library
from contracts import connect
from contracts.constants import FACE_VERSION
from contracts.group_replay import gallery_inputs
from worker import group_replay
from worker.audit_feedback import scorecard

START = "2026-01-01T00:00:00Z"
LATER = "2026-01-01T02:00:00Z"
REQUIRED_EXITS = {"confirm the displayed name": "yes", "reject the displayed name": "no"}


def vector(axis):
    return struct.pack("<512f", *(float(i == axis) for i in range(512)))


def add_face(db, face, cluster, day, axis=0):
    db.execute("""INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at,taken_at_local,thumbs_ready_at)
                  VALUES (?,1,?,'jpg',1,?,?,?)""", (face, f"{face:064x}", START, day, START))
    db.execute("INSERT OR IGNORE INTO face_clusters VALUES (?,?,?)", (cluster, FACE_VERSION, START))
    db.execute("INSERT INTO faces VALUES (?,?,.1,.1,.3,.3,.99,?,?)", (face, face, cluster, FACE_VERSION))
    db.execute("INSERT INTO vec_faces VALUES (?,?)", (face, vector(axis)))


@pytest.fixture
def scene(client, library, monkeypatch):
    path = library[0]
    monkeypatch.setattr("api.app.utcnow", lambda: START)
    with connect("migrate", path) as db:
        db.execute("UPDATE faces SET model_version=? WHERE id IN (1,2,3)", (FACE_VERSION,))
        db.execute("UPDATE photos SET taken_at_local=printf('2024-01-%02d', id)")
        add_face(db, 6, 6, "2024-03-01")
        add_face(db, 7, 6, "2024-03-02")
        add_face(db, 8, 8, "2024-04-01", axis=1)
    person = client.post("/photos/api/people/clusters/1", json={"name": "Alex", "preview_faces": {"1": 1}}).json()["id"]
    assert client.patch("/photos/api/faces/8/label", json={"picker_prior_person_id": None, "person_id": None}).is_success
    return path, person, f"/photos/api/people/{person}/suggestions"


def page(path, now=START):
    db = connect("worker", path)
    try:
        return group_replay.replay_page(db, now)
    finally:
        db.close()


def second_reference(client, person):
    assert client.patch("/photos/api/faces/3/label", json={"picker_prior_person_id": None, "person_id": person}).is_success


def items(client, url):
    response = client.get(url)
    assert response.is_success
    return {item["cluster_id"]: item for item in response.json()["items"]}


def test_new_individual_and_exact_group_preview_replay_existing_unnamed_group(client, scene):
    path, person, url = scene
    page(path)
    assert items(client, url)[6]["source"] == "visual_match"  # two cluster writes, one reviewed crop
    second_reference(client, person)
    with connect("api", path) as db:
        refs, _, _ = gallery_inputs(db, 1)
        assert [(r["face_id"], r["person_id"]) for r in refs] == [(1, person), (3, person), (8, None)]
    assert page(path, START) == 0  # persisted wait survives opening a fresh connection
    before = items(client, url)
    assert page(path, LATER) > 0
    after = items(client, url)
    assert list(before) == list(after)
    assert all((before[c]["face_id"], before[c]["similarity"]) == (r["face_id"], r["similarity"]) for c, r in after.items())
    hit = after[6]
    assert (hit["source"], hit["face_id"]) == ("reviewed_examples", 6)
    with connect("api", path) as db:
        assert not db.execute("SELECT 1 FROM cluster_person WHERE cluster_id=6").fetchone()
        assert not db.execute("SELECT 1 FROM face_labels WHERE face_id IN (6,7)").fetchone()
        assert not db.execute("SELECT 1 FROM face_suggestion_reviews").fetchone()
        with pytest.raises(sqlite3.DatabaseError, match="authorized"):
            db.execute("DELETE FROM group_replay_suggestions")
        with pytest.raises(sqlite3.DatabaseError, match="authorized"):
            db.execute("DELETE FROM group_replay_cursor")


@pytest.mark.parametrize("change", ["new_member", "opposing_member", "changed_crop", "duplicate_bridge",
                                   "same_day", "unknown_rival", "named_rival", "rejection", "paused"])
def test_stale_replays_never_consume_owner_decisions(client, scene, change):
    path, person, url = scene
    second_reference(client, person)
    page(path)
    hit = items(client, url)[6]
    if change == "named_rival":
        rival = client.post("/photos/api/people/split", json={"face_ids": [8], "name": "Taylor"}).json()["id"]
        assert rival != person
    with connect("migrate", path) as db:
        if change in ("new_member", "opposing_member"):
            add_face(db, 9, 6, "2025-03-02", axis=int(change == "opposing_member"))
        elif change == "changed_crop":
            db.execute("UPDATE faces SET x=.2 WHERE id=7")
        elif change == "duplicate_bridge":
            # Neither direct reference has to be the photo bridging the two capture days.
            db.execute("INSERT INTO dup_group_members VALUES (1,100,0)")
        elif change == "same_day":
            db.execute("UPDATE photos SET taken_at_local='2024-03-01' WHERE id=1")
        elif change in ("unknown_rival", "named_rival"):
            db.execute("UPDATE vec_faces SET embedding=? WHERE face_id=8", (vector(0),))
        elif change == "rejection":
            db.execute("INSERT INTO face_label_rejections VALUES (7,?,?)", (person, START))
        else:
            db.execute("UPDATE settings SET value='false' WHERE key='review.group_replay_v1'")
    body = {"decision": "yes", "preview_face_id": hit["face_id"], "replay_token": hit["replay_token"]}
    assert client.post(url + "/6", json=body).status_code == 409
    assert items(client, url).get(6, {}).get("source") != "reviewed_examples"
    page(path, LATER)
    current = items(client, url)
    if change in ("new_member", "changed_crop"):
        assert current[6]["source"] == "reviewed_examples"
        assert current[6]["replay_token"] != hit["replay_token"]
    else:
        assert current.get(6, {}).get("source") != "reviewed_examples"
    with connect("api", path) as db:
        assert not db.execute("SELECT 1 FROM face_suggestion_reviews WHERE cluster_id=6").fetchone()


def test_every_required_outcome_has_a_queue_exit():
    assert set(REQUIRED_EXITS.values()) == set(get_args(SuggestionReview.model_fields["decision"].annotation))


def test_supplement_does_not_change_default_top_twelve_order_membership_crops_or_scores(client, scene):
    path, person, url = scene
    second_reference(client, person)
    with connect("migrate", path) as db:
        db.execute("UPDATE vec_faces SET embedding=? WHERE face_id=2", (vector(2),))  # imputed member
        weaker = struct.pack("<512f", .8, 0, 0, .6, *([0] * 508))
        db.execute("UPDATE vec_faces SET embedding=? WHERE face_id IN (6,7)", (weaker,))
        for i in range(10, 23):
            add_face(db, i, i, "2024-05-01", axis=2)
    original = client.get(url).json()
    directory = "/photos/api/people/additional-groups"
    assert client.get(directory).json() == {"enabled": True, "items": [], "next_cursor": None}
    assert 6 not in {r["cluster_id"] for r in original["items"]} and original["additional_items"] == []
    page(path)
    output = client.get(url).json()
    assert len(output["items"]) == 12 and output["items"] == original["items"]
    extra, = output["additional_items"]
    assert extra["cluster_id"] == 6 and extra["source"] == "reviewed_examples"
    assert client.get(directory).json() == {"enabled": True, "items": [{"person_id": person, "name": "Alex", "count": 1}],
                                            "next_cursor": None}
    with connect("migrate", path) as db:
        db.execute("INSERT INTO face_label_rejections VALUES (7,?,?)", (person, START))
    assert client.get(url).json() == original
    assert client.get(directory).json()["items"] == []
    assert client.post(url + "/6", json={"decision": "no", "replay_token": extra["replay_token"]}).status_code == 409


def test_additional_group_directory_excludes_usual_matches_and_pages_owner_candidates(client, scene):
    path, person, url = scene
    second_reference(client, person)
    page(path)
    assert items(client, url)[6]["source"] == "reviewed_examples"
    directory = "/photos/api/people/additional-groups"
    assert client.get(directory).json()["items"] == []
    with connect("migrate", path) as db:
        for i, owner, hidden in ((80, 2, 0), (81, 1, 1), (82, 1, 0), (83, 1, 0)):
            db.execute("INSERT INTO people(id,owner_id,hidden,name,created_at) VALUES (?,?,?,'Fixture',?)", (i, owner, hidden, START))
            db.execute("INSERT INTO face_clusters VALUES (?,?,?)", (i, FACE_VERSION, START))
            db.execute("""INSERT INTO group_replay_suggestions
                SELECT ?,?,?,face_id,version,gallery_digest,members_digest,score FROM group_replay_suggestions
                WHERE cluster_id=6""", (i, owner, i))
    assert client.get(directory).json() == {"enabled": True, "items": [], "next_cursor": 82}
    assert client.get(directory + "?after=82").json() == {"enabled": True, "items": [], "next_cursor": None}
    assert client.put("/photos/api/settings", json={"values": {"review.group_replay_v1": False}}).is_success
    assert client.get(directory).json() == {"enabled": False, "items": [], "next_cursor": None}
    with connect("api", path) as db:
        assert not db.execute("SELECT 1 FROM face_suggestion_reviews").fetchone()
        assert not db.execute("SELECT 1 FROM group_replay_answers").fetchone()


@pytest.mark.parametrize("bound", ["MAX_REFERENCES", "MAX_MEMBERS", "MAX_DUPLICATES"])
def test_truncated_inputs_never_become_reviewed_examples(client, scene, monkeypatch, bound):
    from contracts import group_replay as inputs
    path, person, url = scene
    second_reference(client, person)
    page(path)
    assert items(client, url)[6]["source"] == "reviewed_examples"
    monkeypatch.setattr(inputs, bound, 1)
    assert items(client, url)[6]["source"] == "visual_match"
    page(path, LATER)
    with connect("api", path) as db:
        assert not db.execute("SELECT 1 FROM group_replay_suggestions").fetchone()


@pytest.mark.parametrize("decision", REQUIRED_EXITS.values())
def test_every_offered_answer_retires_the_item_from_its_queue(client, scene, decision):
    path, person, url = scene
    second_reference(client, person)
    page(path)
    hit = items(client, url)[6]
    body = {"decision": decision, "replay_token": hit["replay_token"]}
    if decision == "yes":
        assert client.post(url + "/6", json=body).status_code == 409
        assert client.post(url + "/6", json={**body, "preview_face_id": 7}).status_code == 409
        body["preview_face_id"] = hit["face_id"]
        body["replay_list"] = "usual"
    saved = client.post(url + "/6", json=body)
    assert saved.is_success
    page(path, LATER)
    assert 6 not in items(client, url)
    assert client.post(url + "/6", json=body).status_code == 409
    with connect("api", path) as db:
        direct = {r["face_id"] for r in gallery_inputs(db, 1)[0]}
        assert direct & {6, 7} == ({6} if decision == "yes" else set())
    assert client.post(url + "/6/undo", json={"review_id": saved.json()["review_id"]}).is_success
    page(path, "2026-01-01T04:00:00Z")
    assert items(client, url)[6]["source"] == "visual_match"  # legacy undo explicitly restores the dialog
    with connect("api", path) as db:
        assert not ({6, 7} & {r["face_id"] for r in gallery_inputs(db, 1)[0]})
        row, = db.execute("SELECT review_id,face_id,decision,score,replay_token FROM group_replay_answers")
        assert tuple(row) == (saved.json()["review_id"], hit["face_id"], decision, hit["similarity"], hit["replay_token"])
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("DELETE FROM group_replay_answers")
    with sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True) as db:
        counts = scorecard(db)["counts"]
        assert counts["group_replay_answers_by_source"] == [
            [group_replay.VERSION, body.get("replay_list"), decision, int(decision == "yes"), 1, 1]]
        assert [row for row in counts["face_batch_preview_receipts"] if row[0] == "confirm_suggestion"] == (
            [["confirm_suggestion", 1, 1, 1, 1]] if decision == "yes" else [])


def test_replay_receipt_is_opt_in_atomic_and_never_inferred_from_ordinary_answers(client, scene):
    path, person, url = scene
    second_reference(client, person)
    page(path)
    hit = items(client, url)[6]
    answer = {"decision": "yes", "replay_token": hit["replay_token"], "preview_face_id": 6, "replay_list": "additional"}
    assert client.post(url + "/6", json={"decision": "no", "replay_list": "additional"}).status_code == 422
    assert client.post(url + "/6", json={**answer, "decision": "no", "preview_face_id": 7}).status_code == 409
    with connect("migrate", path) as db:
        db.execute("""CREATE TRIGGER fail_replay_receipt BEFORE INSERT ON group_replay_answers
                      BEGIN SELECT RAISE(ABORT,'cannot store evidence'); END""")
    assert client.post(url + "/6", json=answer).status_code == 409
    with connect("api", path) as db:
        for table in ("face_suggestion_undo", "face_suggestion_reviews", "cluster_person", "face_batch_label_events"):
            assert db.execute(f"SELECT count(*) FROM {table} WHERE cluster_id=6").fetchone()[0] == 0
        assert not db.execute("SELECT 1 FROM face_labels WHERE face_id IN (6,7)").fetchone()
    assert client.put("/photos/api/settings", json={"values": {"feedback.face_v1": False}}).is_success
    assert client.post(url + "/6", json=answer).is_success
    assert client.put("/photos/api/settings", json={"values": {"feedback.face_v1": True}}).is_success
    assert client.post(url + "/8", json={"decision": "no"}).is_success
    with connect("api", path) as db:
        assert not db.execute("SELECT 1 FROM group_replay_answers").fetchone()


def test_page_failure_rolls_back_cursor_and_cache_then_restarts(client, scene, monkeypatch):
    path, person, url = scene
    second_reference(client, person)
    monkeypatch.setattr(group_replay, "CLUSTERS_PER_PAGE", 2)
    assert page(path) == 2  # 1 and 2, original high-water mark 8
    with connect("migrate", path) as db:
        add_face(db, 12, 12, "2025-01-01")
        db.execute("""CREATE TRIGGER stop_page BEFORE INSERT ON group_replay_cursor
                      BEGIN SELECT RAISE(ABORT,'interrupt checkpoint'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupt checkpoint"):
        page(path, LATER)
    with connect("migrate", path) as db:
        assert tuple(db.execute("SELECT after_cluster,through_cluster FROM group_replay_cursor").fetchone()) == (2, 8)
        assert not db.execute("SELECT 1 FROM group_replay_suggestions").fetchone()
        db.execute("DROP TRIGGER stop_page")
    assert page(path, LATER) == 2
    assert items(client, url)[6]["source"] == "reviewed_examples"
    assert page(path, "2026-01-01T02:01:00Z") == 1
    # New IDs cannot move the end of a running sweep, and a restart cannot skip old groups.
    assert items(client, url)[12]["source"] == "visual_match"
    with connect("migrate", path) as db:
        assert tuple(db.execute("SELECT after_cluster,through_cluster FROM group_replay_cursor").fetchone()) == (0, 0)


def test_slow_gallery_yields_without_publishing_or_skipping_the_group(client, scene, monkeypatch, caplog):
    path, person, url = scene
    second_reference(client, person)
    with monkeypatch.context() as m:
        m.setattr(group_replay, "GALLERY_READ_SECONDS", 0)
        assert page(path) == 3
    assert "gallery read budget reached" in caplog.text
    assert items(client, url)[6]["source"] == "visual_match"
    assert page(path, LATER) == 2
    assert items(client, url)[6]["source"] == "reviewed_examples"
