import sqlite3
import struct

import pytest

from api.tests.test_http import client, library  # noqa: F401
from contracts import connect
from contracts.constants import FACE_VERSION
from worker.audit_feedback import scorecard
from worker.train_faces import labeled_rows


@pytest.fixture
def photo(library):
    with connect("migrate", library[0]) as db:
        db.executemany("INSERT INTO people(id,owner_id,name,hidden,created_at) VALUES (?,1,?,?,'now')",
                       [(10, "Alex", 0), (11, "Blair", 0), (12, "Hidden", 1)])
        db.execute("INSERT INTO face_clusters VALUES (7,?,'now')", (FACE_VERSION,))
        db.executemany("INSERT INTO cluster_person VALUES (?,?)", [(1, 10), (2, 11), (7, 12)])
        for face, cluster in [(21, 2), (22, None), (23, 7), (24, None), (25, None)]:
            db.execute("INSERT INTO faces VALUES (?,1,.1,.2,.3,.4,.99,?,?)", (face, cluster, FACE_VERSION))
            db.execute("INSERT INTO vec_faces VALUES (?,?)", (face, struct.pack("<512f", 1, *([0.] * 511))))
        db.execute("INSERT INTO face_overrides VALUES (24,NULL)")
        db.execute("INSERT INTO face_labels VALUES (24,NULL,'older',1)")
        db.execute("INSERT INTO face_label_rejections VALUES (25,10,'older')")
    return library[0]


def token(client):
    return client.get("/photos/api/photos/1").json()["photo_face_token"]


def pick(client, face, previous, person, view=None):
    return client.patch(f"/photos/api/faces/{face}/label", json={
        "picker_prior_person_id": previous, "person_id": person, **({"photo_face_token": view} if view else {})})


def test_unchanged_named_and_unknown_confirm_once_and_explicit_edits_win(client, photo, monkeypatch):
    from api import app as api_module
    monkeypatch.setattr(api_module, "utcnow", lambda: "2026-01-01T00:00:00Z")
    view = token(client)
    with connect("api", photo) as db:
        assert not db.execute("SELECT 1 FROM photo_face_confirmations").fetchone()
    result = pick(client, 1, 10, 11, view)
    assert result.status_code == 200 and result.json()["other_faces_confirmed"] == 2
    with connect("worker", photo) as db:
        receipts = [tuple(r) for r in db.execute(
            "SELECT face_id,person_id,edit_key FROM photo_face_confirmations WHERE edited_face_id=1 ORDER BY face_id")]
        assert [row[:2] for row in receipts] == [(21, 11), (22, None)]
        assert receipts[0][2] == receipts[1][2]
        assert [tuple(r) for r in db.execute("SELECT face_id,person_id FROM face_overrides ORDER BY face_id")] == [
            (1, 11), (21, 11), (22, None), (24, None)]
        assert db.execute("SELECT labeled_at FROM face_labels WHERE face_id=24").fetchone()[0] == "older"
        assert db.execute("SELECT count(*) FROM face_check_events").fetchone()[0] == 0
        assert dict((r["id"], r["supervision"]) for r in labeled_rows(db) if r["id"] in (21, 22)) == {
            21: "photo_context", 22: "photo_context"}
        with pytest.raises(sqlite3.DatabaseError, match="authorized"):
            db.execute("DELETE FROM photo_face_confirmations")
    # A second tab still has the old view. Do not lose its valid direct edit or
    # reconfirm a stale sibling. Matching timestamps do not keep the old evidence current.
    result = pick(client, 21, 11, None, view)
    assert result.status_code == 200 and result.json()["photo_context_changed"] is True
    assert pick(client, 22, None, 10).status_code == 200
    with connect("worker", photo) as db:
        assert not db.execute("SELECT 1 FROM photo_face_confirmations WHERE superseded_at IS NULL").fetchone()
        assert [tuple(r) for r in db.execute("SELECT face_id,person_id FROM face_labels WHERE face_id IN (21,22) ORDER BY face_id")] == [(21, None), (22, 10)]
        assert [tuple(r) for r in db.execute("SELECT face_id,prior_basis FROM face_correction_events ORDER BY id")] == [
            (1, "cluster_mapping"), (21, "cluster_mapping"), (22, "unassigned")]
        assert all(r["supervision"] == "individual" for r in labeled_rows(db) if r["id"] in (21, 22))
        assert db.execute("SELECT count(*) FROM photo_face_confirmations").fetchone()[0] == 2
    with sqlite3.connect(photo) as db:
        counts = scorecard(db)["counts"]["photo_context_confirmations"]
        assert counts == [[0, 0, 1, 1], [0, 1, 1, 1]]


@pytest.mark.parametrize("reason", ["new_face", "renamed_sibling", "other_photo", "legacy", "feedback_off"])
def test_stale_or_missing_photo_context_never_certifies_an_unseen_identity(client, photo, reason):
    view = token(client)
    if reason == "new_face":
        with connect("migrate", photo) as db:
            db.execute("INSERT INTO faces VALUES (30,1,0,0,.2,.2,.9,1,?)", (FACE_VERSION,))
    if reason == "renamed_sibling":
        client.patch("/photos/api/people/11", json={"name": "New display name"}).raise_for_status()
    if reason == "feedback_off":
        client.put("/photos/api/settings", json={"values": {"feedback.face_v1": False}}).raise_for_status()
        assert "photo_face_token" not in client.get("/photos/api/photos/1").json()
    target = 2 if reason == "other_photo" else 1
    if reason == "legacy":
        assert client.patch("/photos/api/faces/1/label", json={"person_id": 11, "photo_face_token": view}).status_code == 422
    result = pick(client, target, 10, None, None if reason == "legacy" else view)
    assert result.status_code == 200 and result.json()["person_id"] is None
    if reason in ("new_face", "renamed_sibling", "other_photo"):
        assert result.json()["photo_context_changed"]
    with connect("api", photo) as db:
        assert not db.execute("SELECT 1 FROM photo_face_confirmations").fetchone()
        assert {r[0] for r in db.execute("SELECT face_id FROM face_overrides")} == {24, target}


def test_failed_stale_or_foreign_edit_cannot_leave_peer_labels(client, photo):
    view = token(client)
    assert pick(client, 4, None, 11, view).status_code == 404
    assert pick(client, 1, 11, None, view).status_code == 409
    with connect("migrate", photo) as db:
        db.execute("""CREATE TRIGGER refuse_direct_label BEFORE INSERT ON face_labels
            WHEN NEW.face_id=1 BEGIN SELECT RAISE(ABORT,'test refusing direct save'); END""")
    assert pick(client, 1, 10, None, view).status_code == 409
    with connect("api", photo) as db:
        assert not db.execute("SELECT 1 FROM photo_face_confirmations").fetchone()
        assert [r[0] for r in db.execute("SELECT face_id FROM face_overrides")] == [24]
        assert not db.execute("SELECT 1 FROM face_correction_events").fetchone()


def test_context_retires_a_pending_check_without_answering_it_and_same_name_can_be_picked(client, photo, monkeypatch):
    from api import app as api_module
    monkeypatch.setattr(api_module, "utcnow", lambda: "2026-01-01T00:00:00Z")
    queue = "/photos/api/face-check/queue"
    assert 21 in {r["face_id"] for r in client.post(queue, json={}).json()["items"]}
    pick(client, 1, 10, None, token(client)).raise_for_status()
    assert 21 not in {r["face_id"] for r in client.post(queue, json={}).json()["items"]}
    assert client.post("/photos/api/face-check/21/answer", json={"response": "yes", "prior_person_id": 11}).status_code == 409
    # A legacy no-op is not a new verification. An actual picker choice is.
    client.patch("/photos/api/faces/21/label", json={"person_id": 11}).raise_for_status()
    with connect("api", photo) as db:
        assert db.execute("SELECT superseded_at FROM photo_face_confirmations WHERE face_id=21").fetchone()[0] is None
    pick(client, 21, 11, 11).raise_for_status()
    with connect("api", photo) as db:
        assert db.execute("SELECT superseded_at FROM photo_face_confirmations WHERE face_id=21").fetchone()[0] is not None
        assert not db.execute("SELECT 1 FROM face_check_events WHERE event='response'").fetchone()


def test_split_from_one_photo_confirms_only_unselected_automatic_faces(client, photo):
    view = token(client)

    def split(ids):
        return client.post("/photos/api/people/split", json={"face_ids": ids, "name": "New person", "photo_face_token": view})
    assert split([1, 2]).status_code == 422  # mixed photos
    assert split([1, 4]).status_code == 404  # different owner
    result = split([1, 22])
    assert result.status_code == 201 and result.json()["other_faces_confirmed"] == 1
    assert split([1, 22]).status_code == 409  # stale multi-face selection
    with connect("api", photo) as db:
        assert [tuple(r) for r in db.execute("SELECT face_id,person_id FROM photo_face_confirmations")] == [(21, 11)]
        assert [r[0] for r in db.execute("SELECT face_id FROM face_batch_label_events ORDER BY face_id")] == [1, 22]
