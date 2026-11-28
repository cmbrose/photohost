import json
from typing import get_args

import pytest

from api.app import ProposalAnswer
from api.face_proposals import eligible_proposals, person_fingerprint
from api.tests.test_http import client, library, queue_client  # noqa: F401
from contracts import connect, utcnow
from contracts.constants import FACE_VERSION


URL = "/photos/api/face-proposals"
REQUIRED_EXITS = {
    "confirm one face": "yes", "identify someone else": "no_other", "reject only the suggested person": "not_this_person",
    "explicit unknown": "no_unknown", "cannot identify": "unsure", "move on without deciding": "skipped",
}
# (action, saved label, explicitly rejected the suggestion)
ANSWERS = [("yes", "suggested", False), ("no_other", "other", True), ("not_this_person", "none", True),
           ("no_unknown", "unknown", True), ("unsure", "none", False), ("skipped", "none", False)]


def test_every_required_outcome_has_a_queue_exit():
    assert set(REQUIRED_EXITS.values()) == {a for a, _, _ in ANSWERS}
    assert set(get_args(ProposalAnswer.model_fields["response"].annotation)) == set(REQUIRED_EXITS.values())


@pytest.fixture
def proposals(library):
    with connect("migrate", library[0]) as db:
        db.executemany("INSERT INTO people(id,owner_id,name,created_at) VALUES (?,?,?,'now')",
                       [(10, 1, "Alex"), (11, 1, "Blair"), (12, 2, "Other")])
        db.executemany("INSERT INTO faces VALUES (?,1,.1,.1,.2,.2,.99,2,?)",
                       [(face, FACE_VERSION) for face in range(31, 37)])
    path = library[1] / "models" / "face-name-proposals.json"
    path.parent.mkdir(exist_ok=True)
    entries = [{"owner_id": 1, "face_id": i, "person_id": 10, "photo_sha256": f"{1:064x}",
                "person_sha256": person_fingerprint(1, 10, "now", "Alex")} for i in range(31, 37)]
    manifest = {"version": 1, "model": "fixture:1", "generated_at": utcnow(), "entries": entries}
    path.write_text(json.dumps(manifest))
    return path, manifest


def queue(client, limit=10):
    response = client.post(URL + "/queue", json={"limit": limit})
    assert response.status_code == 200
    return response.json()["items"]


def test_preparing_more_preserves_unanswered_offers_without_exposing_them(queue_client, library, proposals, monkeypatch):
    client = queue_client
    first = queue(client, 2)
    held = [i["face_id"] for i in first]
    assert client.post(URL + "/queue", json={"in_hand": [36]}).status_code == 422
    def heartbeat_during_selection(*args):
        items = eligible_proposals(*args)
        with connect("api", library[0]) as writer:
            writer.execute("INSERT INTO service_status VALUES ('api',?,'running','{}')", (utcnow(),))
        return items
    body = {"limit": 2, "in_hand": held}
    with monkeypatch.context() as m:
        m.setattr("api.app.eligible_proposals", heartbeat_during_selection)
        assert client.post(URL + "/queue", json=body).status_code == 412
    with connect("api", library[0]) as db:
        assert db.execute("SELECT count(*) FROM face_proposal_events").fetchone()[0] == 2
    result = client.post(URL + "/queue", json=body)
    result.raise_for_status()
    more = result.json()
    assert more["eligible"] == 4 and [i["face_id"] for i in more["items"]] == [33, 34]
    assert queue(client, 4) == first + more["items"]
    with connect("api", library[0]) as db:
        assert [tuple(r) for r in db.execute("SELECT event,count(*) FROM face_proposal_events GROUP BY event")] == [("offered", 4)]


def test_every_offered_answer_retires_the_item_from_its_queue(client, library, proposals):
    assert client.get("/photos/api/contributions").json()["tasks"]["face_proposals"] == 6
    with connect("api", library[0]) as db:
        assert db.execute("SELECT count(*) FROM face_proposal_events").fetchone()[0] == 0
    for i, (action, label, reject) in enumerate(ANSWERS, 31):
        items = queue(client)
        assert [row["face_id"] for row in items] == list(range(i, 37))
        token = {"proposal_key": items[0]["proposal_key"]}
        assert client.post(f"{URL}/{i}/exposed", json=token).status_code == 204
        assert client.post(f"{URL}/{i}/exposed", json=token).status_code == 204
        body = {**token, "response": action, **({"person_id": 11} if action == "no_other" else {})}
        assert client.post(f"{URL}/{i}/answer", json=body).status_code == 200
        assert client.post(f"{URL}/{i}/answer", json=body).status_code == 409
        with connect("api", library[0]) as db:
            expected = {"suggested": [(10,)], "other": [(11,)], "unknown": [(None,)], "none": []}[label]
            assert [tuple(r) for r in db.execute("SELECT person_id FROM face_labels WHERE verified=1 AND face_id=?", (i,))] == expected
            assert [tuple(r) for r in db.execute("SELECT person_id FROM face_overrides WHERE face_id=?", (i,))] == expected
            assert bool(db.execute("SELECT 1 FROM face_label_rejections WHERE face_id=? AND person_id=10", (i,)).fetchone()) == reject
            assert [r[0] for r in db.execute("SELECT event FROM face_proposal_events WHERE face_id=? ORDER BY id", (i,))] == [
                "offered", "exposed", action]
            assert not db.execute("SELECT 1 FROM cluster_person WHERE cluster_id=2").fetchone()
            assert not db.execute("SELECT 1 FROM face_check_events").fetchone()
            assert not db.execute("SELECT 1 FROM face_labels WHERE face_id=3").fetchone()  # another face in cluster 2
    assert queue(client) == []
    assert "face_proposals" not in client.get("/photos/api/contributions").json()["tasks"]


def test_failed_second_lookahead_offer_rolls_back_the_first(queue_client, library, proposals):
    held = [item["face_id"] for item in queue(queue_client, 2)]
    with connect("migrate", library[0]) as db:
        db.execute("""CREATE TRIGGER refuse_second_offer BEFORE INSERT ON face_proposal_events
            WHEN NEW.face_id=34 BEGIN SELECT RAISE(ABORT,'test refusing second offer'); END""")
    response = queue_client.post(URL + "/queue", json={"limit": 2, "in_hand": held})
    assert response.status_code == 409
    with connect("api", library[0]) as db:
        assert [r[0] for r in db.execute("SELECT face_id FROM face_proposal_events ORDER BY id")] == held


def test_offer_binding_rechecks_owner_photo_identity_and_current_state(client, library, proposals):
    path, m = proposals
    entries = m["entries"]
    entries[1]["photo_sha256"] = f"{2:064x}"
    entries[2]["owner_id"] = 2
    entries[3].update(person_id=12, person_sha256=person_fingerprint(2, 12, "now", "Other"))
    entries[4]["person_sha256"] = person_fingerprint(1, 10, "older", "Alex")
    path.write_text(json.dumps(m))
    assert [r["face_id"] for r in queue(client)] == [31, 36]
    key = queue(client)[0]["proposal_key"]
    def answer():
        return client.post(f"{URL}/31/answer", json={"proposal_key": key, "response": "yes"})
    assert client.post(f"{URL}/36/answer", json={"proposal_key": key, "response": "yes"}).status_code == 409
    assert client.post(f"{URL}/31/answer", json={"proposal_key": key, "response": "no_other", "person_id": 12}).status_code == 404
    m["model"] = "fixture:2"
    path.write_text(json.dumps(m))
    assert answer().status_code == 409
    m["model"] = "fixture:1"
    path.write_text(json.dumps(m))
    with connect("migrate", library[0]) as db:
        db.execute("UPDATE people SET name='Renamed' WHERE id=10")
    assert answer().status_code == 409
    with connect("migrate", library[0]) as db:
        db.execute("UPDATE people SET name='Alex' WHERE id=10")
        db.execute("INSERT INTO cluster_person VALUES (2,11)")
    assert answer().status_code == 409 and queue(client) == []
    with connect("api", library[0]) as db:
        assert not db.execute("SELECT 1 FROM face_overrides WHERE face_id=31").fetchone()
        assert not db.execute("SELECT 1 FROM face_proposal_events WHERE event<>'offered'").fetchone()


def test_failed_proposal_label_does_not_save_feedback_or_retire_the_face(client, library, proposals):
    item = queue(client)[0]
    with connect("migrate", library[0]) as db:
        db.execute("""CREATE TRIGGER test_fail_label BEFORE INSERT ON face_labels
            BEGIN SELECT RAISE(ABORT,'test refusing label'); END""")
    response = client.post(f"{URL}/{item['face_id']}/answer", json={
        "proposal_key": item["proposal_key"], "response": "no_other", "person_id": 11})
    assert response.status_code == 409
    with connect("api", library[0]) as db:
        assert not db.execute("SELECT 1 FROM face_proposal_events WHERE event<>'offered'").fetchone()
        assert not db.execute("SELECT 1 FROM face_overrides").fetchone()
        assert not db.execute("SELECT 1 FROM face_label_rejections").fetchone()
    assert queue(client)[0] == item


def test_pause_disable_and_malformed_file_never_create_labels(client, library, proposals):
    path, m = proposals
    key = queue(client, limit=1)[0]["proposal_key"]
    assert client.put("/photos/api/settings", json={"values": {"feedback.face_v1": False}}).status_code == 200
    assert queue(client) == []
    assert client.post(f"{URL}/31/answer", json={"proposal_key": key, "response": "yes"}).status_code == 409
    assert client.put("/photos/api/settings", json={"values": {"feedback.face_v1": True}}).status_code == 200
    m["entries"].append(m["entries"][0])
    path.write_text(json.dumps(m))
    assert client.post(URL + "/queue", json={}).status_code == 503
    contrib = client.get("/photos/api/contributions")
    assert contrib.status_code == 200 and contrib.json()["proposal_error"]
    path.unlink()
    assert queue(client) == []
    assert client.post(f"{URL}/31/answer", json={"proposal_key": key, "response": "yes"}).status_code == 409
