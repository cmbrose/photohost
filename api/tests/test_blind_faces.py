import json
import sqlite3
from typing import get_args

import pytest

from api.blind_faces import Answer, Manifest, SUBJECTS, fingerprint, offer_binding, roster
from api.tests.test_http import client, library  # noqa: F401
from contracts import connect, utcnow
from contracts.constants import FACE_VERSION


URL = "/photos/api/blind-faces"
REQUIRED_EXITS = {"name a listed person": "named", "no listed identity": "none",
                 "bad detection": "not_face", "cannot decide": "unsure", "move on": "skipped"}


@pytest.fixture
def manifest(library):
    with connect("migrate", library[0]) as db:
        db.executemany("INSERT INTO people(id,owner_id,name,created_at) VALUES (?,?,?,'now')",
                       [(10, 1, "Blair"), (11, 1, "Alex"), (12, 2, "Private")])
        db.execute("INSERT INTO cluster_person VALUES (2,10)")
        db.executemany("INSERT INTO faces VALUES (?,?,.1,.1,.2,.3,.99,2,?)",
                       [(i, 2 if i == 32 else 1, FACE_VERSION) for i in range(31, 36)])
        rows = list(db.execute(SUBJECTS.format(marks="?,?,?,?,?"), [31, 32, 33, 34, 35, 1, FACE_VERSION]))
        value = {"version": 1, "generated_at": utcnow(), "owner_id": 1, "study": "test:1",
                 "roster_sha256": fingerprint(roster(db, 1)),
                 "entries": [{"face_id": r["face_id"], "item_key": f"{r['face_id']:032x}",
                              "state_sha256": fingerprint(tuple(r))} for r in rows]}
    path = library[1] / "models" / "face-blind-review.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(value))
    return path, value


def current_library(db):
    return {t: [dict(r) for r in db.execute(f"SELECT * FROM {t} ORDER BY 1")]
            for t in ("faces", "people", "cluster_person", "face_labels", "face_overrides",
                      "face_label_rejections", "face_check_events", "face_proposal_events",
                      "photos", "junk_decision_log", "duplicate_feedback")}


def test_every_required_outcome_has_a_queue_exit():
    assert set(REQUIRED_EXITS.values()) == set(get_args(Answer.model_fields["response"].annotation))


def test_every_offered_answer_retires_the_item_from_its_queue(client, library, manifest):
    assert client.get("/photos/api/contributions").json()["tasks"]["blind_faces"] == 5
    with connect("api", library[0]) as db:
        original = current_library(db)
        assert db.execute("SELECT count(*) FROM face_blind_events").fetchone()[0] == 0
    remaining = [e["item_key"] for e in manifest[1]["entries"]]
    for action in REQUIRED_EXITS.values():
        res = client.post(URL + "/queue")
        assert res.status_code == 200
        batch = res.json()
        assert batch["people"] == [{"id": 11, "name": "Alex"}, {"id": 10, "name": "Blair"}]
        assert [x["item_key"] for x in batch["items"]] == remaining
        assert all(set(x) == {"item_key", "crop_url", "thumbnail_url", "capture_day"} for x in batch["items"])
        # A missing crop is not a detector false positive. This fixture has no 1600px source preview.
        assert client.get(batch["items"][0]["crop_url"]).status_code == 409
        key = remaining.pop(0)
        assert client.post(f"{URL}/{key}/exposed").status_code == 204
        assert client.post(f"{URL}/{key}/exposed").status_code == 204
        body = {"response": action, **({"person_id": 11, "save_to_library": True} if action == "named" else {})}
        assert client.post(f"{URL}/{key}/answer", json=body).status_code == 204
        assert client.post(f"{URL}/{key}/answer", json=body).status_code == 409
        with connect("api", library[0]) as db:
            if action == "named":
                assert tuple(db.execute("SELECT person_id,verified FROM face_labels WHERE face_id=31").fetchone()) == (11, 1)
                assert db.execute("SELECT person_id FROM face_overrides WHERE face_id=31").fetchone()[0] == 11
                assert db.execute("SELECT person_id FROM face_label_rejections WHERE face_id=31").fetchone()[0] == 10
                assert [tuple(r) for r in db.execute("SELECT source,prior_person_id FROM face_blind_name_applications")] == [("answer", 10)]
                updated = current_library(db)
                photo_id, stamp = db.execute("SELECT f.photo_id,t.labeled_at FROM faces f JOIN face_label_times t "
                                             "ON t.face_id=f.id WHERE f.id=31").fetchone()
                next(p for p in original["photos"] if p["id"] == photo_id)["library_updated_at"] = stamp
                assert all(updated[t] == original[t] for t in original if t not in ("face_labels", "face_overrides", "face_label_rejections"))
                original = updated
            else:
                assert current_library(db) == original
            assert [tuple(x) for x in db.execute("SELECT event,chosen_person_id FROM face_blind_events WHERE item_key=? ORDER BY id", (key,))] == [
                ("offered", None), ("exposed", None), (action, body.get("person_id"))]
    assert client.post(URL + "/queue").json()["items"] == []
    assert "blind_faces" not in client.get("/photos/api/contributions").json()["tasks"]
    assert client.get("/photos/api/contributions").json()["progress"]["face_corrections"] == 1
    assert not {x["face_id"] for x in client.post("/photos/api/face-check/queue", json={}).json()["items"]} & set(range(31, 36))
    with connect("api", library[0]) as db, pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute("DELETE FROM face_blind_events")


def test_capture_day_is_local_presentation_context_not_frozen_identity(client, library, manifest):
    key = manifest[1]["entries"][0]["item_key"]

    def cards():
        res = client.post(URL + "/queue")
        assert res.status_code == 200
        return {x["item_key"]: x for x in res.json()["items"]}

    original = cards()[key]
    assert original["capture_day"] is None  # The photo has an ingestion date, not a capture date.
    with connect("migrate", library[0]) as db:
        db.execute("""UPDATE photos SET taken_at_local='2020-02-29T23:50:00',taken_at_utc='2020-03-01T04:50:00Z'
                      WHERE id=1""")
    batch = cards()
    assert batch[key] == {**original, "capture_day": "2020-02-29"}
    assert batch[f"{32:032x}"]["capture_day"] is None
    with connect("migrate", library[0]) as db:
        db.execute("UPDATE photos SET taken_at_local='2020-02-31' WHERE id=1")
    assert cards()[key] == original
    assert client.post(f"{URL}/{key}/answer", json={"response": "unsure"}).status_code == 204


def test_stale_disabled_unoffered_and_cross_owner_never_save(client, library, manifest):
    path, m = manifest
    key = m["entries"][0]["item_key"]
    answer = lambda body: client.post(f"{URL}/{key}/answer", json=body)
    assert answer({"response": "none"}).status_code == 409
    client.post(URL + "/queue")
    assert answer({"response": "named", "person_id": 12, "save_to_library": True}).status_code == 422
    assert answer({"response": "named", "person_id": 10}).status_code == 409  # pre-upgrade tab
    assert answer({"response": "none", "person_id": 10}).status_code == 422
    assert client.put("/photos/api/settings", json={"values": {"feedback.face_v1": False}}).status_code == 200
    assert client.post(URL + "/queue").json()["enabled"] is False
    assert answer({"response": "none"}).status_code == 409
    client.put("/photos/api/settings", json={"values": {"feedback.face_v1": True}})
    with connect("migrate", library[0]) as db:
        db.execute("UPDATE people SET name='Changed' WHERE id=11")
    assert answer({"response": "named", "person_id": 11, "save_to_library": True}).status_code == 409
    assert client.get("/photos/api/contributions").json()["blind_error"]
    with connect("migrate", library[0]) as db:
        db.execute("UPDATE people SET name='Alex' WHERE id=11")
        db.execute("UPDATE faces SET x=.3 WHERE id=31")
        db.execute("INSERT INTO face_overrides VALUES (32,11)")
        db.execute("INSERT INTO face_check_events(study,owner_id,event,surface,face_id,sample_rank,created_at) "
                   "VALUES ('face_check_v1',1,'assigned','page',33,'rank','now')")
    assert answer({"response": "none"}).status_code == 409
    assert len(client.post(URL + "/queue").json()["items"]) == 2
    m["entries"][0]["baseline_prediction"] = 10
    path.write_text(json.dumps(m))
    assert client.post(URL + "/queue").status_code == 503
    assert client.get("/photos/api/contributions").status_code == 200
    path.unlink()
    assert client.post(URL + "/queue").json()["items"] == []


def insert_legacy_names(db, manifest, people):
    m = Manifest.model_validate(manifest)
    for s, chosen in zip(m.entries, people):
        db.execute("""INSERT INTO face_blind_events(owner_id,face_id,study,item_key,binding,event,chosen_person_id,created_at)
                      VALUES (?,?,?,?,?,'named',?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))""",
                   (m.owner_id, s.face_id, m.study, s.item_key, offer_binding(m, s), chosen))


def test_failed_named_label_rolls_back_both_receipt_and_comparison(client, library, manifest):
    item = client.post(URL + "/queue").json()["items"][0]
    with connect("migrate", library[0]) as db:
        db.execute("""CREATE TRIGGER test_fail_label BEFORE INSERT ON face_labels
            BEGIN SELECT RAISE(ABORT,'test refusing label'); END""")
    res = client.post(f"{URL}/{item['item_key']}/answer", json={"response": "named", "person_id": 11, "save_to_library": True})
    assert res.status_code == 409 and "conflicts with an existing item" in res.json()["detail"]
    with connect("api", library[0]) as db:
        assert not db.execute("SELECT 1 FROM face_blind_events WHERE event='named'").fetchone()
        assert not db.execute("SELECT 1 FROM face_blind_name_applications").fetchone()
        assert not db.execute("SELECT 1 FROM face_overrides").fetchone()


def answer_originals(client, responses):
    cards = client.post(URL + "/queue").json()["items"]
    for card, response in zip(cards, responses):
        body = {"response": response}
        if response == "named":
            body.update(person_id=11, save_to_library=True)
        assert client.post(f"{URL}/{card['item_key']}/answer", json=body).status_code == 204
    return cards


def test_renaming_a_person_after_blind_review_finishes_keeps_help_improve_clear(client, library, manifest):
    cards = answer_originals(client, ["named", "none", "not_face", "unsure", "skipped"])
    priorities = "/photos/api/contributions"
    original_tasks = client.get(priorities).json()["tasks"]
    assert "blind_faces" not in original_tasks
    assert client.patch("/photos/api/people/11", json={"name": "New display name"}).is_success
    with connect("api", library[0]) as db:
        def history():
            return {table: [tuple(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY 1")]
                    for table in ("face_blind_events", "face_blind_name_applications", "face_labels", "people")}
        saved = history()
        dashboard = client.get(priorities).json()
        assert "blind_error" not in dashboard
        assert dashboard["tasks"] == original_tasks
        assert client.post(URL + "/queue").json() == {"enabled": True, "items": [], "eligible": 0, "people": []}
        assert client.post(f"{URL}/{cards[0]['item_key']}/answer", json={"response": "none"}).status_code == 409
        assert history() == saved


def test_retired_workflows_never_write_or_reinterpret_historical_answers(client, library, manifest):
    cards = answer_originals(client, ["none", "unsure", "named"])
    with connect("migrate", library[0]) as db:
        # Historical completed and open corrections, plus an applied and unapplied legacy name.
        answers = list(db.execute("SELECT id,binding FROM face_blind_events WHERE event IN ('none','unsure') ORDER BY id"))
        for answer in answers:
            for step in ("reopened", "offered"):
                db.execute("INSERT INTO face_blind_redo_events(answer_id,event,created_at) VALUES (?,?,'now')",
                           (answer["id"], step))
        db.execute("""INSERT INTO face_blind_redo_events(answer_id,event,chosen_person_id,created_at)
                      VALUES (?,'named',11,'now')""", (answers[0]["id"],))
        insert_legacy_names(db, {**manifest[1], "entries": manifest[1]["entries"][3:]}, [11, 11])
        db.execute("""INSERT INTO face_blind_name_applications(answer_id,source,prior_person_id,applied_at)
                      SELECT id,'earlier_names',10,'now' FROM face_blind_events WHERE face_id=34 AND event='named'""")
        db.execute("INSERT INTO face_overrides VALUES (34,11)")
        db.execute("INSERT INTO face_labels VALUES (34,11,'now',1)")
        redo_key = fingerprint(["redo", answers[0]["id"], answers[0]["binding"]])[:32]
        tables = ("face_blind_events", "face_blind_redo_events", "face_blind_name_applications",
                  "face_label_times", "photos", "junk_decision_log", "duplicate_feedback")
        snapshot = lambda: {**current_library(db), **{
            t: list(map(tuple, db.execute(f"SELECT * FROM {t} ORDER BY 1"))) for t in tables}}
        before = snapshot()

        model = client.get("/photos/api/contributions").json()
        assert "earlier_blind_names" not in model and "blind_redo" not in model
        for path, body in [
            ("/earlier-names/apply", {"preview_key": "a" * 64}),
            ("/reopen", {"preview_key": "a" * 64}),
            ("/redo-queue", None),
            (f"/{redo_key}/redo-exposed", None),
            (f"/{redo_key}/redo-answer", {"response": "named", "person_id": 11}),
            (f"/{cards[3]['item_key']}/redo-answer", {"response": "named", "person_id": 11, "save_to_library": True}),
        ]:
            response = client.post(URL + path, json=body)
            assert response.status_code == 410
            assert "retired" in response.json()["detail"]
            assert snapshot() == before
        assert client.post(f"{URL}/{redo_key}/answer", json={
            "response": "named", "person_id": 11, "save_to_library": True}).status_code == 409
        assert client.post(URL + "/queue").json()["items"] == []
        assert snapshot() == before
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("DELETE FROM face_blind_redo_events")


@pytest.mark.parametrize("consent", [{}, {"save_to_library": False}])
def test_comparison_only_named_clients_cannot_change_consent(client, library, manifest, consent):
    item = client.post(URL + "/queue").json()["items"][0]
    with connect("api", library[0]) as db:
        before = current_library(db)
        events = list(map(tuple, db.execute("SELECT * FROM face_blind_events ORDER BY id")))
    response = client.post(f"{URL}/{item['item_key']}/answer", json={"response": "named", "person_id": 11, **consent})
    assert response.status_code == 409 and "Nothing was saved" in response.json()["detail"]
    with connect("api", library[0]) as db:
        assert current_library(db) == before
        assert list(map(tuple, db.execute("SELECT * FROM face_blind_events ORDER BY id"))) == events
        assert not db.execute("SELECT 1 FROM face_blind_name_applications").fetchone()
    assert client.post(URL + "/queue").json()["items"][0] == item
