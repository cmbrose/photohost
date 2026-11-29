import hashlib
import io
import json
import logging
import os
import re
import sqlite3
import struct
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from api.app import create_app
from api.backup import nightly_backup
from api.changelog import PATH as CHANGELOG_PATH
from api.search import ModelUnavailable
from contracts import connect, original_path, thumbnail_path, transaction, utcnow
from contracts.constants import FACE_VERSION
from contracts.migrate import migrate


PHOTO_SORTS = ["date", "date_asc", "added", "added_asc", "updated", "recently_labeled"]


@pytest.fixture
def library(tmp_path):
    database = tmp_path / "photos.sqlite"
    migrate(database)
    db = connect("migrate", database)
    db.execute("INSERT INTO users VALUES (2,'Other owner',?)", (utcnow(),))
    for pid, owner, month, tier, reason in [
        (1, 1, "2024-08", "none", None), (2, 1, "2024-07", "triage", "near-duplicate"),
        (3, 1, "2024-07", "triage", "near-duplicate"), (4, 1, "2024-06", "auto", "screenshot"),
        (5, 2, "2024-09", "triage", "private"),
    ]:
        db.execute("INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at,width,height,junk_tier,junk_score,junk_reason,junk_tiered_at,country,region,city) "
                   "VALUES (?,?,?,'jpg',100,?,640,480,?,0.8,?,?,'France','Île-de-France','Paris')",
                   (pid, owner, f"{pid:064x}", month + "-12T12:00:00Z", tier, reason, utcnow()))
        path = original_path(f"{pid:064x}", "jpg", tmp_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (20, 10), (pid * 20, 60, 80)).save(path)
        thumb = thumbnail_path(f"{pid:064x}", 256, tmp_path)
        thumb.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (20, 10)).save(thumb, "WEBP")
        db.execute("INSERT INTO vec_photos VALUES (?,?)", (pid, struct.pack("<768f", 1.0, *([0.0] * 767))))
    db.execute("UPDATE photos SET thumbs_ready_at=?", (utcnow(),))
    db.executemany("INSERT INTO dup_group_members VALUES (?,100,?)", [(2, 1), (3, 0), (5, 0)])
    for cluster in (1, 2, 3):
        db.execute("INSERT INTO face_clusters VALUES (?,'test',?)", (cluster, utcnow()))
    for face, pid, cluster in [(1, 1, 1), (2, 2, 1), (3, 3, 2), (4, 5, 3)]:
        db.execute("INSERT INTO faces VALUES (?,?,0.1,0.1,0.3,0.3,0.99,?,'test')", (face, pid, cluster))
        db.execute("INSERT INTO vec_faces VALUES (?,?)", (face, struct.pack("<512f", 1.0, *([0.0] * 511))))
    label = db.execute("SELECT id FROM labels ORDER BY id LIMIT 1").fetchone()[0]
    db.executemany("INSERT INTO photo_labels VALUES (?,?,0.9)", [(1, label), (5, label)])
    db.execute("INSERT INTO sources(id,owner_id,kind,drive_id,folder_item_id,path,added_at) VALUES (10,2,'onedrive','private','private','/private',?)", (utcnow(),))
    db.execute("INSERT INTO albums(id,owner_id,name,created_at) VALUES (99,2,'Private album',?)", (utcnow(),))
    db.close()
    return database, tmp_path


@pytest.fixture
def client(library):
    database, root = library

    def fake_sync(request):
        if request.url.path.endswith("device-code"):
            return httpx.Response(200, json={"user_code": "TEST-CODE", "verification_uri": "https://microsoft.com/devicelogin", "expires_in": 900, "message": "Test sign in"})
        return httpx.Response(200, json={"folders": [{"id": "folder1", "name": "Pictures", "drive_id": "drive1", "path": "/Pictures"}],
                                         "parent": request.url.params.get("parent"), "path": request.url.path,
                                         "params": dict(request.url.params)})

    app = create_app(db_path=database, store_root=root, sync_transport=httpx.MockTransport(fake_sync),
                     text_encoder=lambda q: [1.0] + [0.0] * 767)
    with TestClient(app) as client:
        yield client


def test_timeline_filters_detail_and_owner_boundary(client):
    assert client.get("/photos", follow_redirects=False).headers["location"] == "/photos/"
    assert client.get("/photos/api/health").json() == {"status": "ok"}
    months = client.get("/photos/api/timeline").json()["months"]
    assert months == [{"month": "2024-08", "count": 1}, {"month": "2024-07", "count": 2}]
    result = client.get("/photos/api/photos?limit=1").json()
    assert result["total"] == 3 and result["items"][0]["id"] == 1
    assert client.get("/photos/api/photos?offset=1&limit=1").json()["items"][0]["id"] == 3
    assert client.get("/photos/api/photos?month=2024-07").json()["total"] == 2
    assert client.get("/photos/api/photos?month=bad").status_code == 422
    detail = client.get("/photos/api/photos/1").json()
    assert detail["faces"][0]["id"] == 1 and detail["labels"]
    assert detail["thumbnail_url"] == f"/photos/media/thumb/{1:064x}/256"
    assert client.get("/photos/api/photos/5").status_code == 404
    assert client.get("/photos/api/photos?album_id=99").status_code == 404
    assert client.get("/photos/api/photos?cluster_id=3").status_code == 404
    assert client.get("/photos/api/places").json()["items"][0]["photo_count"] == 3
    assert sum(c["photo_count"] for c in client.get("/photos/api/categories").json()["items"]) == 1
    assert client.get("/photos/api/no-such-endpoint").status_code == 404
    assert all(getattr(route, "path", "").startswith("/photos") for route in client.app.routes)


def test_readiness_checks_table_reads_not_just_liveness(client, library):
    from api.app import database

    assert client.get("/photos/api/ready").json() == {"status": "ok"}

    async def unreadable_photos():
        db = connect("api", library[0])
        db.set_authorizer(lambda action, table, *args:
                          sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and table == "photos"
                          else sqlite3.SQLITE_OK)
        try:
            yield db
        finally:
            db.close()

    client.app.dependency_overrides[database] = unreadable_photos
    try:
        with TestClient(client.app, raise_server_exceptions=False) as failing:
            assert failing.get("/photos/api/health").json() == {"status": "ok"}
            assert failing.get("/photos/api/ready").status_code == 500
    finally:
        client.app.dependency_overrides.clear()


def test_photos_without_thumbnails_are_hidden_until_ready(client, library):
    with connect("migrate", library[0]) as db:
        db.execute("UPDATE photos SET thumbs_ready_at=NULL WHERE id IN (1,2)")
    assert client.get("/photos/api/timeline").json()["months"] == [{"month": "2024-07", "count": 1}]
    assert [p["id"] for p in client.get("/photos/api/photos").json()["items"]] == [3]
    assert client.get("/photos/api/search", params={"q": "beach"}).json()["total"] == 1
    assert client.get("/photos/api/places").json()["items"][0]["photo_count"] == 1
    assert sum(c["photo_count"] for c in client.get("/photos/api/categories").json()["items"]) == 0
    triage = client.get("/photos/api/triage").json()
    assert [p["id"] for p in triage["items"]] == [3] and triage["total"] == 1
    assert [p["id"] for p in triage["groups"]["100"]] == [3]
    people = client.get("/photos/api/people").json()["items"]
    assert {group["cluster_id"] for group in people} == {2}
    assert client.get("/photos/api/people/unknown").json()["total"] == 1
    with connect("migrate", library[0]) as db:
        db.execute("UPDATE photos SET thumbs_ready_at=? WHERE id IN (1,2)", (utcnow(),))
    assert client.get("/photos/api/photos").json()["total"] == 3
    assert {group["cluster_id"] for group in client.get("/photos/api/people").json()["items"]} == {1, 2}


def test_timeline_date_range_includes_both_days_and_uses_sort_date(client, library):
    with connect("migrate", library[0]) as db:
        db.execute("UPDATE photos SET taken_at_local='2024-07-12T00:00:00' WHERE id=1")
        db.execute("UPDATE photos SET ingested_at='2024-07-12T23:59:59.999Z' WHERE id=2")
        db.execute("UPDATE photos SET ingested_at='2024-07-13T00:00:00Z' WHERE id=3")

    def matching(**params):
        response = client.get("/photos/api/photos", params=params)
        assert response.status_code == 200
        result = response.json()
        return result["total"], [photo["id"] for photo in result["items"]]

    assert matching(start_date="2024-07-12", end_date="2024-07-12") == (2, [2, 1])
    assert matching(start_date="2024-07-12", end_date="2024-07-13", limit=1, offset=1) == (3, [2])
    assert matching(end_date="2024-07-11") == (0, [])
    for params in [
        {"start_date": "2024-07-13", "end_date": "2024-07-12"},
        {"end_date": "2024-02-30"},
        {"start_date": "2024-07-12T00:00:00"},
    ]:
        assert client.get("/photos/api/photos", params=params).status_code == 422


def test_people_filters_match_every_face_tag_and_respect_corrections(client, library):
    alex = client.post("/photos/api/people/clusters/1", json={"name": "Alex"}).json()["id"]
    taylor = client.post("/photos/api/people/clusters/2", json={"name": "Taylor"}).json()["id"]
    db = connect("migrate", library[0])
    db.executemany("INSERT INTO faces VALUES (?,?,.1,.1,.3,.3,.99,2,'test')",
                   [(5, 1), (6, 2), (7, 4), (8, 2)])
    private = db.execute("INSERT INTO people(owner_id,name,created_at) VALUES (2,'Private',?)", (utcnow(),)).lastrowid

    def matching(*ids, **filters):
        response = client.get("/photos/api/photos", params=[("person_ids", id) for id in ids] + list(filters.items()))
        assert response.status_code == 200
        return response.json()

    assert [photo["id"] for photo in matching(alex, taylor)["items"]] == [1, 2]
    assert matching(alex, taylor, alex)["total"] == 2
    result = matching(alex, taylor, limit=1, offset=1)
    assert result["total"] == 2 and [photo["id"] for photo in result["items"]] == [2]
    assert matching(alex, taylor, month="2024-07")["total"] == 1
    assert matching(taylor, person_id=alex)["total"] == 2
    assert matching(taylor)["total"] == 3  # Junk and another owner's photos are excluded.
    for id in (private, 999):
        assert client.get("/photos/api/photos", params=[("person_ids", alex), ("person_ids", id)]).status_code == 404
    assert client.get("/photos/api/photos?person_ids=invalid").status_code == 422
    assert client.get("/photos/api/photos", params=[("person_ids", alex)] * 101).status_code == 422
    assert client.patch("/photos/api/faces/5/label", json={"person_id": alex}).status_code == 200
    assert [photo["id"] for photo in matching(alex, taylor)["items"]] == [2]
    assert client.patch(f"/photos/api/people/{taylor}", json={"hidden": True}).status_code == 200
    assert matching(alex, taylor)["total"] == 0
    db.close()


def test_exact_place_filters_and_incomplete_locations(client, library):
    db = connect("migrate", library[0])
    locations = [
        (1, "United States", "Illinois", "Springfield"),
        (2, "United States", "Illinois", None),
        (3, "United States", "Illinois", ""),
        (6, "United States", None, "Paris"),
        (7, "United States", "", "Paris"),
        (8, None, "Illinois", "Springfield"),
        (9, "", "Illinois", "Springfield"),
        (10, "United States", "Illinois", "Chicago"),
        (11, None, None, None),
        (12, None, "", "Paris"),
    ]
    for pid, country, region, city in locations:
        if pid > 5:
            db.execute("INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at,thumbs_ready_at) VALUES (?,1,?,'jpg',100,?,?)",
                       (pid, f"{pid:064x}", utcnow(), utcnow()))
        db.execute("UPDATE photos SET country=?,region=?,city=? WHERE id=?", (country, region, city, pid))
    db.close()

    def matching_ids(**params):
        response = client.get("/photos/api/photos", params=params)
        assert response.status_code == 200
        return {photo["id"] for photo in response.json()["items"]}

    us_illinois = {"country": "United States", "region": "Illinois"}
    assert matching_ids(**us_illinois) == {1, 2, 3, 10}
    assert matching_ids(**us_illinois, city="") == {3}
    assert matching_ids(**us_illinois, city="Springfield", exact_place="true") == {1}
    assert matching_ids(**us_illinois, exact_place="true") == {2, 3}
    assert matching_ids(**us_illinois, city="", exact_place="true") == {2, 3}
    assert matching_ids(country="United States", city="Paris", exact_place="true") == {6, 7}
    assert matching_ids(region="Illinois", city="Springfield", exact_place="true") == {8, 9}
    assert matching_ids(country="United States", exact_region="true") == {6, 7}
    assert matching_ids(region="Illinois", exact_region="true") == {8, 9}
    assert matching_ids(exact_region="true") == {12}
    places = client.get("/photos/api/places").json()["items"]
    assert sum(place["photo_count"] for place in places) == 9
    assert any(place["country"] is None and place["city"] == "Springfield" for place in places)
    assert client.post("/photos/api/decisions", json={"photo_ids": [12], "decision": "junk"}).is_success

    def has_city_only(params):
        return any(not p["country"] and not p["region"] and p["city"] == "Paris"
                   for p in client.get("/photos/api/places", params=params).json()["items"])

    assert not has_city_only({})
    assert has_city_only({"include_junk": "true"})


def test_bulk_decisions_are_atomic_logged_and_reversible(client, library):
    with connect("migrate", library[0]) as db:
        db.execute("INSERT INTO labels(name,prompts) VALUES ('provenance-test','[]')")
        db.execute("""INSERT INTO photo_label_predictions(photo_id,label_id,score,model_version,label_name,prompts,predicted_at)
                      SELECT 2,id,.7,'classify:test','provenance-test','[]','2026-01-01T00:00:00Z' FROM labels
                      WHERE name='provenance-test'""")
    assert client.post("/photos/api/decisions", json={"photo_ids": [1, 5], "decision": "junk"}).status_code == 404
    assert client.get("/photos/api/photos/1").json()["decision"] is None
    assert client.post("/photos/api/decisions", json={"photo_ids": [1, 1, 2], "decision": "junk"}).json() == {"updated": 2}
    assert client.get("/photos/api/photos").json()["total"] == 1
    assert client.post("/photos/api/decisions", json={"photo_ids": [1], "decision": "keep"}).status_code == 200
    assert client.get("/photos/api/photos/1").json()["visibility"] == "active"
    assert client.post("/photos/api/decisions", json={"photo_ids": [1], "decision": "cleared"}).status_code == 200
    assert client.get("/photos/api/photos/1").json()["decision"] is None
    db = connect("migrate", library[0])
    assert db.execute("SELECT count(*) FROM junk_decision_log").fetchone()[0] == 4
    assert db.execute("SELECT count(*) FROM junk_decision_log WHERE photo_id=5").fetchone()[0] == 0
    assert [tuple(row) for row in db.execute(
        "SELECT decision,prior_decision FROM junk_decision_log WHERE photo_id=1 ORDER BY id")] == [
        ("junk", "undecided"), ("keep", "junk"), ("cleared", "keep")]
    assert [row[0] for row in db.execute(
        "SELECT score_model_version FROM junk_decision_log WHERE photo_id IN (1,2) ORDER BY photo_id,id")] == [
        None, None, None, "classify:test"]
    db.close()


@pytest.mark.parametrize("path,body", [
    ("/decisions", {"photo_ids": [2, 3], "decision": "junk"}),
    ("/triage/groups/100", {"action": "keep_selected", "keep_ids": [2]}),
])
def test_triage_feedback_failure_rolls_back_every_photo_decision(client, library, path, body):
    with connect("migrate", library[0]) as db:
        db.execute("""CREATE TRIGGER test_fail_decision BEFORE INSERT ON junk_decision_log
            WHEN NEW.photo_id=3 BEGIN SELECT RAISE(ABORT,'test refusing feedback'); END""")
    assert client.post("/photos/api" + path, json=body).status_code == 409
    with connect("api", library[0]) as db:
        assert [tuple(r) for r in db.execute("SELECT decision,decided_at FROM photos WHERE id IN (2,3)")] == [
            (None, None), (None, None)]
        assert not db.execute("SELECT 1 FROM junk_decision_log").fetchone()
    assert {p["id"] for p in client.get("/photos/api/triage").json()["items"]} == {2, 3}


def test_junk_decision_records_the_pair_before_a_group_edit_not_the_later_keeper(client, library):
    with connect("migrate", library[0]) as db:
        inputs = db.execute("SELECT inputs FROM v_duplicate_pairs WHERE photo_id=3").fetchone()[0]
    assert client.post("/photos/api/triage/groups/100", json={"action": "junk_all"}).status_code == 200
    with connect("migrate", library[0]) as db:
        old = [tuple(r) for r in db.execute("""SELECT photo_id,duplicate_keeper_id,duplicate_inputs_sha256,
            duplicate_keeper_visibility FROM junk_decision_log ORDER BY photo_id""")]
        assert old == [(2, None, None, None), (3, 2, hashlib.sha256(inputs.encode()).hexdigest(), "active")]
        # A retry changes the detector inputs; the earlier decision must remain interpretable.
        db.execute("INSERT INTO duplicate_retries(photo_id,keeper_id,requested_at) VALUES (3,2,'later')")
        after = db.execute("SELECT inputs FROM v_duplicate_pairs WHERE photo_id=3").fetchone()[0]
        assert after != inputs
    assert client.post("/photos/api/decisions", json={"photo_ids": [3], "decision": "cleared"}).status_code == 200
    with connect("migrate", library[0]) as db:
        db.execute("UPDATE dup_group_members SET suggested_keeper=(photo_id=3) WHERE photo_id IN (2,3)")
    assert client.post("/photos/api/decisions", json={"photo_ids": [2], "decision": "keep"}).status_code == 200
    with connect("api", library[0]) as db:
        assert [tuple(r) for r in db.execute("""SELECT duplicate_keeper_id,duplicate_inputs_sha256,duplicate_keeper_visibility
            FROM junk_decision_log WHERE photo_id=3 ORDER BY id""")] == [
            (2, hashlib.sha256(inputs.encode()).hexdigest(), "active"),
            (2, hashlib.sha256(after.encode()).hexdigest(), "junk_user")]
        assert db.execute("SELECT duplicate_keeper_id FROM junk_decision_log ORDER BY id DESC LIMIT 1").fetchone()[0] == 3


@pytest.mark.parametrize("local_keepers", [0, 2])
def test_junk_decision_does_not_invent_an_ambiguous_or_foreign_keeper(client, library, local_keepers):
    with connect("migrate", library[0]) as db:
        db.execute("INSERT INTO dup_group_members VALUES (1,100,?)", (int(local_keepers == 2),))
        db.execute("UPDATE dup_group_members SET suggested_keeper=? WHERE photo_id=2", (int(local_keepers == 2),))
        # Photo 5 belongs to another owner but shares the group ID.
        db.execute("UPDATE dup_group_members SET suggested_keeper=1 WHERE photo_id=5")
    assert client.post("/photos/api/decisions", json={"photo_ids": [3], "decision": "keep"}).status_code == 200
    with connect("api", library[0]) as db:
        assert [tuple(r) for r in db.execute("""SELECT duplicate_keeper_id,duplicate_inputs_sha256,duplicate_keeper_visibility
            FROM junk_decision_log WHERE photo_id=3""")] == [(None, None, None)]
        assert not db.execute("SELECT 1 FROM duplicate_feedback").fetchone()


def test_triage_shows_duplicate_groups_before_single_suggestions(client, library):
    db = connect("migrate", library[0])
    db.execute("UPDATE photos SET junk_tier='triage',junk_reason='food' WHERE id=1")
    db.close()
    result = client.get("/photos/api/triage?limit=1").json()
    assert result["total"] == 3
    assert result["items"][0]["group_id"] == 100
    assert {p["id"] for p in result["groups"]["100"]} == {2, 3}


def test_triage_shows_face_free_duplicate_groups_first(client, library):
    # Owners kept 1 of 321 face-free duplicates versus 70 of 853 with faces, so these clear fastest.
    db = connect("migrate", library[0])
    db.execute("UPDATE photos SET junk_tier='triage',junk_reason='near-duplicate' WHERE id=4")
    db.execute("INSERT INTO dup_group_members(photo_id,group_id,suggested_keeper) VALUES (4,200,0)")
    db.close()
    assert [p["group_id"] for p in client.get("/photos/api/triage").json()["items"]] == [200, 100, 100]


def test_triage_group_members_are_found_through_the_group_index(library):
    # Without this, SQLite scanned every owner photo once per displayed group (~2.7s per triage load).
    from api.app import TRIAGE_GROUP_MEMBERS
    db = connect("migrate", library[0])
    plan = " | ".join(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + TRIAGE_GROUP_MEMBERS, (100, 1)))
    db.close()
    assert "ix_dup_group" in plan and "ix_photos_timeline" not in plan, plan


def test_duplicate_group_actions_are_owner_scoped(client, library):
    db = connect("migrate", library[0])
    db.execute("UPDATE photos SET junk_tier='none' WHERE id=2")
    db.close()
    result = client.get("/photos/api/triage").json()
    assert result["total"] == 1
    assert [p["id"] for p in result["items"]] == [3]
    assert {p["id"] for p in result["groups"]["100"]} == {2, 3}
    keeper = next(p for p in result["groups"]["100"] if p["suggested_keeper"])
    assert keeper["id"] == 2 and keeper["junk_tier"] == "none"
    assert keeper["preview_url"].endswith("/1600")
    assert client.post("/photos/api/triage/groups/100", json={"action": "keep_selected", "keep_ids": [5]}).status_code == 422
    assert client.post("/photos/api/triage/groups/100", json={"action": "keep_selected", "keep_ids": [2]}).json() == {"updated": 2}
    assert client.get("/photos/api/photos/2").json()["decision"] == "keep"
    assert client.get("/photos/api/photos/3").json()["decision"] == "junk"
    assert client.get("/photos/api/triage").json()["total"] == 0


REQUIRED_EXITS = {"keep every undecided photo", "use the suggested keeper", "choose my own keeper", "junk every undecided photo"}
GROUP_EXITS = [
    ("keep every undecided photo", "keep_all", [], ["keep", "keep"]),
    ("use the suggested keeper", "keep_selected", [2], ["keep", "junk"]),
    ("choose my own keeper", "keep_selected", [3], ["junk", "keep"]),
    ("junk every undecided photo", "junk_all", [], ["junk", "junk"]),
]


def test_every_required_outcome_has_a_queue_exit():
    assert {outcome for outcome, *_ in GROUP_EXITS} == REQUIRED_EXITS


@pytest.mark.parametrize("outcome,action,keepers,expected", GROUP_EXITS)
def test_every_offered_answer_retires_the_item_from_its_queue(client, library, outcome, action, keepers, expected):
    with connect("migrate", library[0]) as db:
        db.executemany("INSERT INTO dup_group_members VALUES (?,100,0)", [(1,), (4,)])
        db.executemany("UPDATE photos SET decision=?,decided_at='earlier' WHERE id=?", [("keep", 1), ("junk", 4)])
    group = "/photos/api/triage/groups/100"
    body = {"action": action, "keep_ids": keepers}
    assert client.post(group, json=body).json() == {"updated": 2}
    assert not client.get("/photos/api/triage").json()["groups"]
    assert client.post(group, json=body).status_code == 409
    with connect("api", library[0]) as db:
        assert [tuple(p) for p in db.execute("SELECT decision,decided_at FROM photos WHERE id IN (1,4) ORDER BY id")] == [
            ("keep", "earlier"), ("junk", "earlier")]
        assert [tuple(p) for p in db.execute("SELECT photo_id,decision FROM junk_decision_log ORDER BY photo_id")] == list(zip([2, 3], expected))


def test_stale_selected_keeper_does_not_junk_the_rest(client):
    assert client.post("/photos/api/decisions", json={"photo_ids": [2], "decision": "junk"}).is_success
    result = client.post("/photos/api/triage/groups/100", json={"action": "keep_selected", "keep_ids": [2]})
    assert result.status_code == 409 and "Refresh Triage" in result.json()["detail"]
    assert [p["id"] for p in client.get("/photos/api/triage").json()["items"]] == [3]


def test_album_crud_membership_order_and_owner_boundary(client):
    assert client.post("/photos/api/albums", json={"name": "   "}).status_code == 422
    album = client.post("/photos/api/albums", json={"name": "Summer"}).json()["id"]
    assert client.post(f"/photos/api/albums/{album}/photos", json={"photo_ids": [1, 5]}).status_code == 404
    assert client.get(f"/photos/api/photos?album_id={album}").json()["total"] == 0
    client.post(f"/photos/api/albums/{album}/photos", json={"photo_ids": [1, 2, 3]})
    client.post(f"/photos/api/albums/{album}/photos", json={"photo_ids": [1]})
    assert client.put(f"/photos/api/albums/{album}/order", json={"photo_ids": [3, 1]}).status_code == 422
    assert client.put(f"/photos/api/albums/{album}/order", json={"photo_ids": [3, 1, 2]}).status_code == 200
    assert [p["id"] for p in client.get(f"/photos/api/photos?album_id={album}").json()["items"]] == [3, 1, 2]
    assert client.post(f"/photos/api/albums/{album}/move", json={"photo_ids": [1, 2], "direction": "earlier"}).status_code == 200
    assert [p["id"] for p in client.get(f"/photos/api/photos?album_id={album}").json()["items"]] == [1, 2, 3]
    assert client.post(f"/photos/api/albums/{album}/move", json={"photo_ids": [5], "direction": "later"}).status_code == 422
    assert client.post("/photos/api/albums/99/move", json={"photo_ids": [1], "direction": "later"}).status_code == 404
    assert client.patch(f"/photos/api/albums/{album}", json={"name": "Paris"}).status_code == 200
    assert client.get("/photos/api/albums").json()["items"][0]["name"] == "Paris"
    response = client.request("DELETE", f"/photos/api/albums/{album}/photos", json={"photo_ids": [1]})
    assert response.status_code == 200
    assert client.get(f"/photos/api/photos?album_id={album}").json()["total"] == 2
    assert client.delete("/photos/api/albums/99").status_code == 404
    assert client.delete(f"/photos/api/albums/{album}").status_code == 204
    assert client.get("/photos/api/albums").json()["items"] == []


def test_album_hides_junk_counts_and_covers_without_losing_membership(client, library):
    album = client.post("/photos/api/albums", json={"name": "Favorites"}).json()["id"]
    client.post(f"/photos/api/albums/{album}/photos", json={"photo_ids": [1, 2, 4]})
    db = connect("migrate", library[0])
    db.execute("UPDATE albums SET cover_photo_id=1 WHERE id=?", (album,))
    card = client.get("/photos/api/albums").json()["items"][0]
    assert card["photo_count"] == 2 and card["resolved_cover_id"] == 1
    client.post("/photos/api/decisions", json={"photo_ids": [1], "decision": "junk"})
    card = client.get("/photos/api/albums").json()["items"][0]
    assert card["photo_count"] == 1 and card["resolved_cover_id"] == 2
    client.post("/photos/api/decisions", json={"photo_ids": [2], "decision": "junk"})
    card = client.get("/photos/api/albums").json()["items"][0]
    assert card["photo_count"] == 0 and card["resolved_cover_id"] is None
    assert db.execute("SELECT count(*) FROM album_photos WHERE album_id=?", (album,)).fetchone()[0] == 3
    assert client.post("/photos/api/photos/1/restore").status_code == 200
    card = client.get("/photos/api/albums").json()["items"][0]
    assert card["photo_count"] == 1 and card["resolved_cover_id"] == 1
    assert db.execute("SELECT count(*) FROM album_photos WHERE album_id=?", (album,)).fetchone()[0] == 3
    db.close()


def test_large_album_move_updates_only_changed_sparse_positions(client, library, monkeypatch):
    import api.app as app_module

    album = client.post("/photos/api/albums", json={"name": "Large album"}).json()["id"]
    db = connect("migrate", library[0])
    db.executemany("INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at,thumbs_ready_at) VALUES (?,1,?,'jpg',100,?,?)",
                   [(pid, f"{pid:064x}", utcnow(), utcnow()) for pid in range(100, 700)])
    db.executemany("INSERT INTO album_photos VALUES (?,?,?)",
                   [(album, pid, index * 10) for index, pid in enumerate(range(100, 700))])
    original = app_module.connect
    updates = []

    def trace_connections(*args, **kwargs):
        connection = original(*args, **kwargs)
        connection.set_trace_callback(lambda sql: updates.append(sql) if sql.startswith("UPDATE album_photos SET position=") else None)
        return connection

    monkeypatch.setattr(app_module, "connect", trace_connections)
    assert client.post(f"/photos/api/albums/{album}/move", json={"photo_ids": [350], "direction": "earlier"}).status_code == 200
    assert len(updates) == 2
    assert db.execute("SELECT position FROM album_photos WHERE album_id=? AND photo_id=350", (album,)).fetchone()[0] == 2490
    assert db.execute("SELECT position FROM album_photos WHERE album_id=? AND photo_id=349", (album,)).fetchone()[0] == 2500
    assert db.execute("SELECT position FROM album_photos WHERE album_id=? AND photo_id=699", (album,)).fetchone()[0] == 5990
    updates.clear()
    assert client.post(f"/photos/api/albums/{album}/move", json={"photo_ids": [100], "direction": "earlier"}).status_code == 200
    assert updates == []
    assert db.execute("SELECT count(*) FROM album_photos WHERE album_id=?", (album,)).fetchone()[0] == 600
    db.close()


def test_bulk_photo_actions_are_bounded_to_500(client):
    too_many = [1] * 501
    assert client.post("/photos/api/decisions", json={"photo_ids": too_many, "decision": "keep"}).status_code == 422
    album = client.post("/photos/api/albums", json={"name": "Bounded selection"}).json()["id"]
    assert client.post(f"/photos/api/albums/{album}/photos", json={"photo_ids": too_many}).status_code == 422
    assert client.post(f"/photos/api/albums/{album}/move", json={"photo_ids": too_many, "direction": "earlier"}).status_code == 422
    assert client.post("/photos/api/triage/groups/100", json={"action": "keep_selected", "keep_ids": too_many}).status_code == 422
    assert client.post("/photos/api/decisions", json={"photo_ids": [1] * 500, "decision": "keep"}).json() == {"updated": 1}


def test_unnamed_people_name_merge_split_and_ownership(client):
    people = client.get("/photos/api/people").json()["items"]
    assert {p["cluster_id"] for p in people} == {1, 2}
    named = client.post("/photos/api/people/clusters/1", json={"name": "Alex"}).json()["id"]
    assert client.get(f"/photos/api/photos?person_id={named}").json()["total"] == 2
    assert client.post(f"/photos/api/people/{named}/merge", json={"cluster_ids": [2]}).status_code == 200
    assert client.get(f"/photos/api/photos?person_id={named}").json()["total"] == 3
    assert client.post("/photos/api/people/split", json={"face_ids": [1, 4], "name": "Invalid"}).status_code == 404
    split = client.post("/photos/api/people/split", json={"face_ids": [1], "name": "Taylor"}).json()["id"]
    assert client.get(f"/photos/api/photos?person_id={split}").json()["total"] == 1
    assert client.get(f"/photos/api/photos?person_id={named}").json()["total"] == 2
    cards = {card["person_id"]: card for card in client.get("/photos/api/people").json()["items"]}
    assert (cards[named]["cover_face_id"], cards[named]["cover_photo_id"]) == (2, 2)
    assert (cards[split]["cover_face_id"], cards[split]["cover_photo_id"]) == (1, 1)
    assert client.post(f"/photos/api/people/{named}/merge", json={"person_ids": [split]}).status_code == 200
    assert client.get(f"/photos/api/photos?person_id={named}").json()["total"] == 3
    assert client.post("/photos/api/people/clusters/3", json={"name": "Private"}).status_code == 404
    assert client.post(f"/photos/api/people/{named}/merge", json={"cluster_ids": [3]}).status_code == 404


def test_face_relabel_updates_only_one_face_and_records_verified_negatives(client, library):
    alex = client.post("/photos/api/people/clusters/1", json={"name": "Alex"}).json()["id"]
    taylor = client.post("/photos/api/people/clusters/2", json={"name": "Taylor"}).json()["id"]
    response = client.patch("/photos/api/faces/1/label", json={"person_id": taylor, "picker_prior_person_id": alex})
    assert response.status_code == 200 and response.json()["name"] == "Taylor"
    assert client.get("/photos/api/photos/1").json()["faces"][0]["person_id"] == taylor
    assert client.get("/photos/api/photos/2").json()["faces"][0]["person_id"] == alex
    db = connect("migrate", library[0])
    assert tuple(db.execute("SELECT person_id,verified FROM face_labels WHERE face_id=1").fetchone()) == (taylor, 1)
    assert [r[0] for r in db.execute("SELECT person_id FROM face_label_rejections WHERE face_id=1")] == [alex]
    assert client.patch("/photos/api/faces/1/label", json={"person_id": None, "picker_prior_person_id": taylor}).status_code == 200
    face = client.get("/photos/api/photos/1").json()["faces"][0]
    assert face["person_id"] is None and face["unnamed_cluster_id"] is None
    assert tuple(db.execute("SELECT person_id,verified FROM face_labels WHERE face_id=1").fetchone()) == (None, 1)
    assert {r[0] for r in db.execute("SELECT person_id FROM face_label_rejections WHERE face_id=1")} == {alex, taylor}
    # Undoing a correction removes that identity's rejection and still verifies the face.
    assert client.patch("/photos/api/faces/1/label", json={"person_id": alex, "picker_prior_person_id": None}).status_code == 200
    assert [r[0] for r in db.execute("SELECT person_id FROM face_label_rejections WHERE face_id=1")] == [taylor]
    # A merge remaps negatives without breaking foreign keys or retaining self-rejections.
    assert client.post(f"/photos/api/people/{alex}/merge", json={"person_ids": [taylor]}).status_code == 200
    assert db.execute("SELECT count(*) FROM face_label_rejections").fetchone()[0] == 0
    db.close()


def test_face_relabel_is_explicit_atomic_and_owner_scoped(client, library):
    alex = client.post("/photos/api/people/clusters/1", json={"name": "Alex"}).json()["id"]
    taylor = client.post("/photos/api/people/clusters/2", json={"name": "Taylor"}).json()["id"]
    db = connect("migrate", library[0])
    private = db.execute("INSERT INTO people(owner_id,name,created_at) VALUES (2,'Private',?)", (utcnow(),)).lastrowid
    hidden = db.execute("INSERT INTO people(owner_id,name,hidden,created_at) VALUES (1,'Hidden',1,?)", (utcnow(),)).lastrowid
    for face, body, status in [
        (4, {"person_id": alex}, 404), (999, {"person_id": alex}, 404),
        (1, {"person_id": private}, 404), (1, {"person_id": hidden}, 422),
        (1, {}, 422), (1, {"person_id": None, "all_faces": True}, 422),
    ]:
        assert client.patch(f"/photos/api/faces/{face}/label", json=body).status_code == status
    assert client.get("/photos/api/photos/1").json()["faces"][0]["person_id"] == alex
    assert db.execute("SELECT count(*) FROM face_label_rejections").fetchone()[0] == 0
    db.execute("UPDATE face_labels SET labeled_at='2024-01-01T00:00:00Z' WHERE person_id=?", (alex,))
    db.execute("UPDATE face_labels SET labeled_at='2024-02-01T00:00:00Z' WHERE person_id=?", (taylor,))
    choices = client.get("/photos/api/faces/1/people").json()["items"]
    assert [p["person_id"] for p in choices] == [taylor, alex]
    assert client.patch("/photos/api/faces/1/label", json={"person_id": alex, "picker_prior_person_id": alex}).status_code == 200
    assert client.get("/photos/api/faces/1/people").json()["items"][0]["person_id"] == alex
    assert client.get("/photos/api/faces/4/people").status_code == 404
    assert client.get("/photos/api/faces/999/people").status_code == 404
    db.close()


@pytest.mark.parametrize("flow", [
    "cluster_name", "cluster_merge", "person_merge", "suggestion", "picker", "legacy_picker",
    "split", "photo_tag", "face_check_yes", "face_check_other",
])
def test_recently_labeled_tracks_every_person_labeling_flow(client, library, flow):
    a = client.post("/photos/api/people/clusters/1", json={"name": "A"}).json()["id"]
    with connect("migrate", library[0]) as db:
        b = db.execute("INSERT INTO people(owner_id,name,created_at) VALUES (1,'B',?)", (utcnow(),)).lastrowid
        if flow in ("person_merge", "face_check_yes", "face_check_other"):
            db.execute("INSERT INTO cluster_person VALUES (2,?)", (a if flow == "face_check_yes" else b,))
        db.execute("UPDATE face_label_times SET labeled_at='2000-01-01T00:00:00.000Z'")
    if flow == "cluster_name":
        response = client.post("/photos/api/people/clusters/2", json={"name": "C"})
        a = response.json()["id"]
    elif flow in ("cluster_merge", "person_merge"):
        response = client.post(f"/photos/api/people/{a}/merge",
                               json={"cluster_ids": [2]} if flow == "cluster_merge" else {"person_ids": [b]})
    elif flow == "suggestion":
        response = client.post(f"/photos/api/people/{a}/suggestions/2", json={"decision": "yes"})
    elif flow in ("picker", "legacy_picker"):
        response = client.patch("/photos/api/faces/3/label",
                                json={"person_id": a, **({"picker_prior_person_id": None} if flow == "picker" else {})})
    elif flow == "split":
        response = client.post("/photos/api/people/split", json={"face_ids": [3], "name": "C"})
        a = response.json()["id"]
    elif flow == "photo_tag":
        response = client.post("/photos/api/photos/3/people", json={"person_id": a})
    else:
        assert client.post("/photos/api/face-check/queue", json={}).status_code == 200
        response = client.post("/photos/api/face-check/3/answer", json={
            "response": "yes" if flow == "face_check_yes" else "no_other",
            "prior_person_id": a if flow == "face_check_yes" else b,
            **({"person_id": a} if flow == "face_check_other" else {}),
        })
    assert response.status_code in (200, 201), response.text
    with connect("api", library[0]) as db:
        table, column, condition = ("photo_people", "added_at", "photo_id=3") if flow == "photo_tag" else (
            "face_label_times", "labeled_at", "face_id=3")
        assert db.execute(f"SELECT {column} FROM {table} WHERE {condition}").fetchone()[0] > "2000-01-01T00:00:00.000Z"
        assert db.execute("SELECT labeled_at FROM face_label_times WHERE face_id=1").fetchone()[0] == "2000-01-01T00:00:00.000Z"
    recent = client.get("/photos/api/photos", params={"person_id": a, "sort": "recently_labeled", "limit": 1})
    assert recent.status_code == 200, recent.text
    assert [p["id"] for p in recent.json()["items"]] == [3]
    if flow not in ("cluster_name", "split"):
        assert client.get("/photos/api/photos", params={"person_id": a}).json()["items"][0]["id"] == 1
        second = client.get("/photos/api/photos", params={
            "person_id": a, "sort": "recently_labeled", "limit": 1, "offset": 1,
        }).json()
        assert [p["id"] for p in second["items"]] == [1]
        assert second["total"] == 3


def test_recently_labeled_uses_current_person_and_preserves_filters(client, library):
    a = client.post("/photos/api/people/clusters/1", json={"name": "A"}).json()["id"]
    with connect("migrate", library[0]) as db:
        db.execute("UPDATE face_label_times SET labeled_at='2000-01-01T00:00:00.000Z'")
        db.execute("INSERT INTO face_overrides VALUES (3,?)", (a,))
        db.execute("INSERT INTO albums(id,owner_id,name,created_at) VALUES (1,1,'Test',?)", (utcnow(),))
        db.executemany("INSERT INTO album_photos(album_id,photo_id,position) VALUES (1,?,?)",
                       [(1, 0), (3, 1)])
    params = {"person_id": a, "sort": "recently_labeled", "album_id": 1}
    assert [p["id"] for p in client.get("/photos/api/photos", params=params).json()["items"]] == [3, 1]
    assert [p["id"] for p in client.get("/photos/api/search", params={"q": "@A", **params}).json()["items"]] == [3, 1]
    # A person search is the person page: the mention alone scopes the sort, and both
    # responses declare the same ordering choices for the UI to render.
    by_id = client.get("/photos/api/photos", params={"person_id": a, "sort": "recently_labeled"}).json()
    by_name = client.get("/photos/api/search", params={"q": "@A", "sort": "recently_labeled"}).json()
    assert [p["id"] for p in by_name["items"]] == [p["id"] for p in by_id["items"]]
    assert by_name["people"] == [{"id": a, "name": "A"}] and by_name["text"] == ""
    for result in (by_id, by_name):
        assert (result["sort"], result["sorts"]) == ("recently_labeled", PHOTO_SORTS)
    dated = client.get("/photos/api/search", params={"q": "@A"}).json()
    assert (dated["sort"], dated["sorts"]) == ("date", PHOTO_SORTS)
    assert client.get("/photos/api/photos").json()["sorts"] == PHOTO_SORTS
    mixed = client.get("/photos/api/search", params={"q": "@A beach", "sort": "recently_labeled"}).json()
    assert mixed["sorts"] == ["relevance", *PHOTO_SORTS]
    assert mixed["items"][0]["id"] == 3
    b = client.post("/photos/api/people/clusters/2", json={"name": "B"}).json()["id"]
    assert client.post("/photos/api/photos/2/people", json={"person_id": b}).status_code == 201
    with connect("migrate", library[0]) as db:
        db.execute("UPDATE face_label_times SET labeled_at='2001-01-01T00:00:00.000Z' WHERE face_id=3")
    for path, selectors in (("search", {"q": "@A @B"}), ("photos", {"person_ids": [a, b]})):
        multi = client.get(f"/photos/api/{path}", params={**selectors, "sort": "recently_labeled"}).json()
        assert multi["sorts"] == PHOTO_SORTS and [p["id"] for p in multi["items"]] == [2]
    assert client.get("/photos/api/photos", params={**params, "start_date": "2024-08-01"}).json()["total"] == 1
    assert client.get("/photos/api/photos", params={**params, "album_id": 99}).status_code == 404
    assert client.get("/photos/api/photos?sort=recently_labeled").json()["items"][0]["id"] == 2
    assert client.get(f"/photos/api/photos?person_id={a}&sort=invalid").status_code == 422
    # A corrected label leaves the old person's results, even though its timestamp is retained.
    assert client.patch("/photos/api/faces/3/label", json={"person_id": None, "picker_prior_person_id": a}).status_code == 200
    assert [p["id"] for p in client.get("/photos/api/photos", params=params).json()["items"]] == [1]


def test_photo_sorts_distinguish_capture_import_album_and_review_order(client, library):
    with connect("migrate", library[0]) as db:
        db.execute("UPDATE photos SET taken_at_local='1999-05-01' WHERE id=1")
        db.execute("UPDATE photos SET taken_at_local='2001-02-01' WHERE id=3")
        db.execute("INSERT INTO albums VALUES (1,1,'Sorted',NULL,?)", (utcnow(),))
        db.executemany("INSERT INTO album_photos VALUES (1,?,?)", [(2, 0), (1, 1), (3, 2)])
        db.execute("UPDATE photos SET library_updated_at='2000-01-01T00:00:00.000Z'")
    assert client.post("/photos/api/decisions", json={"photo_ids": [3], "decision": "junk"}).is_success
    assert client.post("/photos/api/decisions", json={"photo_ids": [3], "decision": "cleared"}).is_success
    for endpoint, extra in (("photos", {}), ("search", {"q": "beach"})):
        for sort, expected in (("date", [2, 3, 1]), ("date_asc", [1, 3, 2]), ("added", [1, 3, 2]),
                               ("added_asc", [2, 3, 1]), ("updated", [3, 2, 1]), ("album", [2, 1, 3])):
            found = []
            for offset in range(3):
                result = client.get(f"/photos/api/{endpoint}", params={
                    **extra, "album_id": 1, "sort": sort, "limit": 1, "offset": offset,
                }).json()
                assert result["total"] == 3 and result["sort"] == sort
                found.append(result["items"][0]["id"])
            assert found == expected
    assert client.get("/photos/api/photos", params={"album_id": 1}).json()["sort"] == "album"
    assert client.get("/photos/api/photos?sort=album").status_code == 422
    assert client.get("/photos/api/photos?sort=relevance").status_code == 422


def test_text_sort_reranks_best_matches_before_paging(client, monkeypatch):
    import api.app as app_module
    # All three active vectors tie: primary-key ordering picks 1 and 2, never 3.
    monkeypatch.setattr(app_module, "SORTED_TEXT_MATCHES", 2)
    for cap in (4096, 1):
        monkeypatch.setattr(app_module, "VEC_KNN_MAX", cap)
        params = {"q": "beach", "sort": "date_asc", "limit": 1}
        pages = [client.get("/photos/api/search", params={**params, "offset": i}).json() for i in range(3)]
        assert [p["id"] for page in pages for p in page["items"]] == [2, 1]
        assert all(page["total"] == 2 and page["match_pool_limited"] for page in pages)
    assert client.get("/photos/api/search?q=beach").json()["total"] == 3


def test_face_feedback_distinguishes_picker_from_legacy_and_links_only_actual_matches(client, library):
    a = client.post("/photos/api/people/clusters/1", json={"name": "A"}).json()["id"]
    b = client.post("/photos/api/people/clusters/2", json={"name": "B"}).json()["id"]
    # A new worker-assigned face, not one of the faces present when cluster 1 was named.
    with connect("migrate", library[0]) as db:
        db.execute("INSERT INTO faces VALUES (9,1,.1,.1,.2,.2,.99,1,'test')")
        prediction = db.execute("""INSERT INTO face_named_predictions VALUES
            (NULL,9,1,?,'test','named-exemplar:1',.76,.42,.6,.05,'now')""", (a,)).lastrowid
    url = "/photos/api/faces/9/label"
    assert client.patch(url, json={"person_id": None, "picker_prior_person_id": b}).status_code == 409
    assert client.patch(url, json={"person_id": None, "picker_prior_person_id": a}).status_code == 200
    assert client.patch(url, json={"person_id": a}).status_code == 200
    # Unspecified clients change the effective override, not verified evidence.
    with connect("api", library[0]) as db:
        assert tuple(db.execute("SELECT person_id,verified FROM face_labels WHERE face_id=9").fetchone()) == (a, 0)
        assert db.execute("SELECT person_id FROM face_label_rejections WHERE face_id=9").fetchone()[0] == a
    # Merges must not rewrite the IDs captured in the event.
    assert client.post(f"/photos/api/people/{b}/merge", json={"person_ids": [a]}).status_code == 200
    with connect("api", library[0]) as db:
        assert [tuple(r) for r in db.execute("""SELECT source,prior_person_id,new_person_id,prior_basis,prediction_id
            FROM face_correction_events ORDER BY id""")] == [
            ("picker_v1", a, None, "cluster_mapping", prediction), ("unspecified", None, a, "verified_label", None)]
        assert not db.execute("SELECT 1 FROM face_label_rejections WHERE face_id=9").fetchone()
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("DELETE FROM face_correction_events")
    # Rollback disables new events, not the underlying picker or its existing decisions.
    assert client.put("/photos/api/settings", json={"values": {"feedback.face_v1": False}}).status_code == 200
    assert client.patch(url, json={"person_id": None, "picker_prior_person_id": b}).status_code == 200
    with connect("worker", library[0]) as db:
        assert db.execute("SELECT count(*) FROM face_correction_events").fetchone()[0] == 2
        assert tuple(db.execute("SELECT verified,person_id FROM face_labels WHERE face_id=9").fetchone()) == (1, None)
        with pytest.raises(sqlite3.DatabaseError, match="authorized"):
            db.execute("UPDATE face_correction_events SET source='picker_v1'")


def face_check_rank(face_id, owner=1):
    import hashlib
    return hashlib.sha256(f"face_check_v1:{owner}:{face_id}".encode()).hexdigest()


@pytest.fixture
def queue_client(library):
    # These tests schedule their own WAL writers; don't also race the lifespan heartbeat.
    client = TestClient(create_app(db_path=library[0], store_root=library[1], text_encoder=lambda _: []))
    try:
        yield client
    finally:
        client.close()


def test_face_check_lookahead_yields_to_an_answer_and_resumes_unseen_assignments(queue_client, library, monkeypatch, caplog):
    client = queue_client
    client.post("/photos/api/people/clusters/1", json={"name": "A"}).raise_for_status()
    with connect("migrate", library[0]) as db:
        db.executemany("INSERT INTO faces VALUES (?,1,.1,.1,.2,.2,.99,1,'test')", [(i,) for i in range(9, 15)])
    base = "/photos/api/face-check"
    ids = lambda result: [i["face_id"] for i in result["items"]]
    held = ids(client.post(base + "/queue", json={"limit": 2}).json())
    assert client.post(base + "/queue", json={"in_hand": [99]}).status_code == 422
    caplog.set_level(logging.INFO, logger="api.app")
    caplog.clear()

    def concurrent_answer(root):
        response = client.post(base + "/events", json={"event": "skipped", "surface": "page", "face_id": held[0]})
        response.raise_for_status()
        return set()

    with monkeypatch.context() as m:
        m.setattr("api.app.load_face_priority", concurrent_answer)
        refused = client.post(base + "/queue", json={"in_hand": held, "limit": 2})
        assert refused.status_code == 412 and "No new batch was saved" in refused.json()["detail"]
    assert not any(message.startswith("Face check queue ") for message in caplog.messages)
    with connect("api", library[0]) as db:
        assert db.execute("SELECT count(*) FROM face_check_events WHERE event='assigned'").fetchone()[0] == 2
    result = client.post(base + "/queue", json={"in_hand": held, "limit": 2})
    result.raise_for_status()
    more = result.json()
    assert more["eligible"] == 4 and len(more["items"]) == 2 and not set(held).intersection(ids(more))
    assert not any(message.startswith("Face check queue ") for message in caplog.messages)
    assert set(ids(client.post(base + "/queue", json={"limit": 3}).json())) == {held[1], *ids(more)}
    with connect("api", library[0]) as db:
        assert [tuple(r) for r in db.execute("SELECT event,count(*) FROM face_check_events GROUP BY event ORDER BY event")] == [
            ("assigned", 4), ("skipped", 1)]


@pytest.mark.parametrize("when", ["during_selection", "before_assignment"])
def test_face_check_selection_retries_after_a_concurrent_answer(queue_client, library, monkeypatch, when, caplog):
    import contextlib
    import api.app as app_module

    client = queue_client
    client.post("/photos/api/people/clusters/1", json={"name": "A"}).raise_for_status()
    with connect("migrate", library[0]) as db:
        db.executemany("INSERT INTO faces VALUES (?,1,.1,.1,.2,.2,.99,1,'test')", [(i,) for i in range(9, 15)])
    base = "/photos/api/face-check"
    first = client.post(base + "/queue", json={"limit": 2}).json()["items"]
    caplog.set_level(logging.INFO, logger="api.app")
    caplog.clear()
    calls = []
    answered = False

    def concurrent_answer(root):
        nonlocal answered
        calls.append(root)
        if when == "during_selection" and not answered:
            answered = True
            client.post(base + "/events", json={
                "event": "skipped", "surface": "page", "face_id": first[0]["face_id"]}).raise_for_status()
        return set()

    original = app_module.transaction

    @contextlib.contextmanager
    def before_assignment(db):
        nonlocal answered
        if not answered:
            answered = True
            client.post(base + "/events", json={
                "event": "skipped", "surface": "page", "face_id": first[0]["face_id"]}).raise_for_status()
        with original(db):
            yield

    monkeypatch.setattr("api.app.load_face_priority", concurrent_answer)
    if when == "before_assignment":
        monkeypatch.setattr(app_module, "transaction", before_assignment)
    result = client.post(base + "/queue", json={"limit": 2})
    result.raise_for_status()
    ids = {item["face_id"] for item in result.json()["items"]}
    assert len(calls) == 2
    diagnostics = [message for message in caplog.messages if message.startswith("Face check queue ")]
    assert len(diagnostics) == 1
    assert re.fullmatch(r"Face check queue mode=optimistic attempts=2 selection_s=\d+\.\d{3} "
                       r"transaction_s=\d+\.\d{3} total_s=\d+\.\d{3}", diagnostics[0])
    assert first[0]["face_id"] not in ids and first[1]["face_id"] in ids
    with connect("api", library[0]) as db:
        assert db.execute("SELECT count(*) FROM face_check_events WHERE event='assigned'").fetchone()[0] == 3


def test_face_check_selection_falls_back_after_every_optimistic_attempt_is_invalidated(queue_client, library, monkeypatch, caplog):
    client = queue_client
    client.post("/photos/api/people/clusters/1", json={"name": "A"}).raise_for_status()
    with connect("migrate", library[0]) as db:
        db.executemany("INSERT INTO faces VALUES (?,1,.1,.1,.2,.2,.99,1,'test')", [(i,) for i in range(9, 15)])
        before = db.execute("SELECT count(*) FROM face_check_events WHERE event='assigned'").fetchone()[0]
    calls = []

    def concurrent_setting(root):
        calls.append(root)
        if len(calls) <= 2:
            client.put("/photos/api/settings", json={"values": {
                "feedback.face_check_targeted_v1": len(calls) % 2 == 0}}).raise_for_status()
        else:
            with connect("migrate", library[0]) as writer:
                writer.execute("PRAGMA busy_timeout=0")
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    writer.execute("BEGIN IMMEDIATE")
        return set()

    monkeypatch.setattr("api.app.load_face_priority", concurrent_setting)
    caplog.set_level(logging.INFO, logger="api.app")
    caplog.clear()
    response = client.post("/photos/api/face-check/queue", json={"limit": 2})
    response.raise_for_status()
    ids = {item["face_id"] for item in response.json()["items"]}
    assert len(ids) == 2
    assert len(calls) == 3
    diagnostics = [message for message in caplog.messages if message.startswith("Face check queue ")]
    assert len(diagnostics) == 1
    assert re.fullmatch(r"Face check queue mode=locked attempts=3 selection_s=\d+\.\d{3} "
                       r"transaction_s=\d+\.\d{3} total_s=\d+\.\d{3}", diagnostics[0])
    with connect("api", library[0]) as db:
        assigned = [r[0] for r in db.execute("SELECT face_id FROM face_check_events WHERE event='assigned'")]
        assert len(assigned) == before + 2 and set(assigned) == ids


def test_face_check_ordinary_diagnostic_is_emitted_only_after_commit(queue_client, library, monkeypatch, caplog):
    import contextlib
    import api.app as app_module

    queue_client.post("/photos/api/people/clusters/1", json={"name": "Private name"}).raise_for_status()
    with connect("migrate", library[0]) as db:
        db.execute("INSERT INTO faces VALUES (9,1,.1,.1,.2,.2,.99,1,'test')")
    caplog.set_level(logging.INFO, logger="api.app")
    caplog.clear()
    original = app_module.transaction

    @contextlib.contextmanager
    def check_commit(db):
        with original(db):
            yield
            assert not any(message.startswith("Face check queue ") for message in caplog.messages)

    monkeypatch.setattr(app_module, "transaction", check_commit)
    result = queue_client.post("/photos/api/face-check/queue", json={"limit": 2})
    result.raise_for_status()
    diagnostics = [message for message in caplog.messages if message.startswith("Face check queue ")]
    assert len(diagnostics) == 1
    assert re.fullmatch(r"Face check queue mode=optimistic attempts=1 selection_s=\d+\.\d{3} "
                       r"transaction_s=\d+\.\d{3} total_s=\d+\.\d{3}", diagnostics[0])
    with connect("api", library[0]) as db:
        assert db.execute("SELECT count(*) FROM face_check_events WHERE event='assigned'").fetchone()[0] == 1


def test_api_entrypoint_emits_application_info_without_enabling_library_info():
    result = subprocess.run([sys.executable, "-c", """
import logging.config
import runpy
import uvicorn
def configure(*args, **kwargs):
    logging.config.dictConfig(kwargs["log_config"])
uvicorn.run = configure
runpy.run_module("api", run_name="__main__")
logging.getLogger("api.app").info("Face check queue diagnostic")
logging.getLogger("httpx").info("private library request")
"""], capture_output=True, text=True, check=True)
    assert "Face check queue diagnostic" in result.stderr
    assert "private library request" not in result.stderr + result.stdout


def test_face_check_samples_only_automatic_assignments_and_records_each_step(client, library):
    a = client.post("/photos/api/people/clusters/1", json={"name": "A"}).json()["id"]
    b = client.post("/photos/api/people/clusters/2", json={"name": "B"}).json()["id"]
    with connect("migrate", library[0]) as db:
        # Faces joining named clusters later inherit an identity nobody checked.
        for face, photo, cluster in [(9, 1, 1), (10, 2, 1), (11, 3, 1), (12, 3, 2), (13, 2, 1), (14, 5, 3)]:
            db.execute("INSERT INTO faces VALUES (?,?,.1,.1,.2,.2,.99,?,'test')", (face, photo, cluster))
        db.execute("INSERT INTO face_overrides VALUES (13,?)", (a,))  # an explicit human decision
    base = "/photos/api/face-check"
    status = client.get(base).json()
    assert status == {"enabled": True, "eligible": 4, "show_banner": True}
    ranked = sorted([9, 10, 11, 12], key=face_check_rank)
    queue = client.post(base + "/queue", json={"limit": 3}).json()
    assert [item["face_id"] for item in queue["items"]] == ranked[:3] and queue["eligible"] == 4
    assert client.post(base + "/queue", json={"limit": 3}).json()["items"] == queue["items"]
    first, second, third = queue["items"]
    unassigned = ranked[3]
    who = {9: a, 10: a, 11: a, 12: b}

    assert client.post(f"{base}/{unassigned}/answer", json={"response": "yes", "prior_person_id": a}).status_code == 409
    for body in [{"event": "exposed", "surface": "page"}, {"event": "skipped", "surface": "banner"},
                 {"event": "completed", "surface": "page", "face_id": 9}]:
        assert client.post(base + "/events", json=body).status_code == 422
    assert client.post(base + "/events", json={"event": "exposed", "surface": "page", "face_id": unassigned}).status_code == 409
    assert client.post(base + "/events", json={"event": "exposed", "surface": "page", "face_id": first["face_id"]}).status_code == 204
    assert client.get(base).json()["show_banner"] is True  # page views are not banner exposures
    assert client.post(base + "/events", json={"event": "exposed", "surface": "banner"}).status_code == 204
    assert client.get(base).json()["show_banner"] is False  # at most once a day

    other = b if first["person_id"] == a else a
    assert client.post(f"{base}/{first['face_id']}/answer",
                       json={"response": "yes", "prior_person_id": other}).status_code == 409
    assert client.post(f"{base}/{first['face_id']}/answer",
                       json={"response": "yes", "prior_person_id": first["person_id"]}).status_code == 200
    assert client.post(f"{base}/{first['face_id']}/answer",
                       json={"response": "yes", "prior_person_id": first["person_id"]}).status_code == 409
    assert client.post(f"{base}/{second['face_id']}/answer",
                       json={"response": "no_other", "prior_person_id": second["person_id"]}).status_code == 422
    target = b if second["person_id"] == a else a
    assert client.post(f"{base}/{second['face_id']}/answer", json={
        "response": "no_other", "prior_person_id": second["person_id"], "person_id": target}).status_code == 200
    assert client.post(f"{base}/{third['face_id']}/answer",
                       json={"response": "no_unknown", "prior_person_id": third["person_id"]}).status_code == 200
    assert client.post(base + "/queue", json={"limit": 3}).json()["items"][0]["face_id"] == unassigned
    assert client.post(base + "/events", json={"event": "skipped", "surface": "page", "face_id": unassigned}).status_code == 204
    assert client.post(base + "/queue", json={"limit": 3}).json() == {"enabled": True, "items": [], "eligible": 0}
    assert client.post(base + "/events", json={"event": "completed", "surface": "page"}).status_code == 204

    with connect("api", library[0]) as db:
        labels = {r[0]: tuple(r[1:]) for r in db.execute("SELECT face_id,person_id,verified FROM face_labels WHERE face_id>8")}
        assert labels == {first["face_id"]: (first["person_id"], 1), second["face_id"]: (target, 1),
                          third["face_id"]: (None, 1)}
        assert {tuple(r) for r in db.execute("SELECT face_id,person_id FROM face_label_rejections")} == {
            (second["face_id"], second["person_id"]), (third["face_id"], third["person_id"])}
        assert [tuple(r) for r in db.execute("""SELECT face_id,source,prior_person_id,new_person_id,prior_basis
            FROM face_correction_events ORDER BY id""")] == [
            (first["face_id"], "face_check_v1", first["person_id"], first["person_id"], "cluster_mapping"),
            (second["face_id"], "face_check_v1", second["person_id"], target, "cluster_mapping"),
            (third["face_id"], "face_check_v1", third["person_id"], None, "cluster_mapping")]
        events = [tuple(r) for r in db.execute("""SELECT event,surface,face_id,prior_person_id,response,
            new_person_id,sample_rank FROM face_check_events ORDER BY id""")]
        assert events == [
            *[("assigned", "page", item["face_id"], item["person_id"], None, None, face_check_rank(item["face_id"]))
              for item in queue["items"]],
            ("exposed", "page", first["face_id"], first["person_id"], None, None, face_check_rank(first["face_id"])),
            ("exposed", "banner", None, None, None, None, None),
            ("response", "page", first["face_id"], first["person_id"], "yes", None, face_check_rank(first["face_id"])),
            ("response", "page", second["face_id"], second["person_id"], "no_other", target, face_check_rank(second["face_id"])),
            ("response", "page", third["face_id"], third["person_id"], "no_unknown", None, face_check_rank(third["face_id"])),
            ("assigned", "page", unassigned, who[unassigned], None, None, face_check_rank(unassigned)),
            ("skipped", "page", unassigned, who[unassigned], None, None, face_check_rank(unassigned)),
            ("completed", "page", None, None, None, None, None)]
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("DELETE FROM face_check_events")
    # The explicit override and the other owner's face never enter the sample.
    assert client.get(base).json() == {"enabled": True, "eligible": 0, "show_banner": False}


def test_face_check_unsure_dismissal_and_pause_never_change_identity(client, library):
    a = client.post("/photos/api/people/clusters/1", json={"name": "A"}).json()["id"]
    with connect("migrate", library[0]) as db:
        db.execute("INSERT INTO faces VALUES (9,1,.1,.1,.2,.2,.99,1,'test')")
    base = "/photos/api/face-check"
    assert client.post(base + "/events", json={"event": "dismissed", "surface": "banner"}).status_code == 204
    assert client.get(base).json() == {"enabled": True, "eligible": 1, "show_banner": False}
    assert [i["face_id"] for i in client.post(base + "/queue", json={}).json()["items"]] == [9]
    assert client.post(f"{base}/9/answer", json={"response": "unsure", "prior_person_id": a}).status_code == 200
    with connect("api", library[0]) as db:
        assert not db.execute("SELECT 1 FROM face_labels WHERE face_id=9").fetchone()
        assert not db.execute("SELECT 1 FROM face_overrides WHERE face_id=9").fetchone()
        assert not db.execute("SELECT 1 FROM face_correction_events").fetchone()
    assert {f["id"]: f["person_id"] for f in client.get("/photos/api/photos/1").json()["faces"]}[9] == a
    # Pausing stops sampling and answers without touching recorded evidence.
    assert client.put("/photos/api/settings", json={"values": {"feedback.face_check_v1": False}}).status_code == 200
    assert client.put("/photos/api/settings", json={"values": {"feedback.face_check_v1": "no"}}).status_code == 422
    assert client.get(base).json() == {"enabled": False, "eligible": 0, "show_banner": False}
    assert client.post(base + "/queue", json={}).json() == {"enabled": False, "items": []}
    assert client.post(base + "/events", json={"event": "completed", "surface": "page"}).status_code == 409
    with connect("api", library[0]) as db:
        assert db.execute("SELECT count(*) FROM face_check_events").fetchone()[0] == 3


def test_failed_face_check_label_rolls_back_answer_and_correction(client, library):
    person = client.post("/photos/api/people/clusters/1", json={"name": "A"}).json()["id"]
    with connect("migrate", library[0]) as db:
        db.execute("INSERT INTO faces VALUES (9,1,.1,.1,.2,.2,.99,1,'test')")
        db.execute("""CREATE TRIGGER test_fail_label BEFORE INSERT ON face_labels
            BEGIN SELECT RAISE(ABORT,'test refusing label'); END""")
    base = "/photos/api/face-check"
    item = client.post(base + "/queue", json={}).json()["items"][0]
    assert client.post(base + "/9/answer", json={"response": "no_unknown", "prior_person_id": person}).status_code == 409
    with connect("api", library[0]) as db:
        assert not db.execute("SELECT 1 FROM face_check_events WHERE event='response'").fetchone()
        assert not db.execute("SELECT 1 FROM face_correction_events").fetchone()
        assert not db.execute("SELECT 1 FROM face_overrides WHERE face_id=9").fetchone()
        assert not db.execute("SELECT 1 FROM face_label_rejections WHERE face_id=9").fetchone()
    assert client.post(base + "/queue", json={}).json()["items"] == [item]


def test_face_check_low_margin_arm_is_recorded_and_never_touches_decided_faces(client, library):
    def vector(axis):
        return struct.pack("<512f", *[1.0 if i == axis else 0.0 for i in range(512)])

    a = client.post("/photos/api/people/clusters/1", json={"name": "A"}).json()["id"]
    b = client.post("/photos/api/people/clusters/2", json={"name": "B"}).json()["id"]
    with connect("migrate", library[0]) as db:
        db.execute("DELETE FROM vec_faces WHERE face_id=3")
        db.execute("INSERT INTO vec_faces VALUES (3,?)", (vector(1),))  # B's verified face differs from A's
        db.execute("UPDATE faces SET model_version=? WHERE id IN (1,2,3)", (FACE_VERSION,))
        # Cluster A inherits faces that look like B (low margin), like A, or have no embedding.
        for face, axis in [(9, 1), (10, 1), (11, 1), (12, 0), (13, 0), (14, 0), (15, 0), (16, None), (17, 1)]:
            db.execute("INSERT INTO faces VALUES (?,1,.1,.1,.2,.2,.99,1,?)", (face, FACE_VERSION))
            if axis is not None:
                db.execute("INSERT INTO vec_faces VALUES (?,?)", (face, vector(axis)))
        db.execute("INSERT INTO face_overrides VALUES (17,?)", (a,))  # explicitly decided: never sampled
    base = "/photos/api/face-check"
    eligible = [9, 10, 11, 12, 13, 14, 15, 16]
    low = sorted([9, 10, 11], key=face_check_rank)
    pool = sorted(eligible, key=face_check_rank)
    expected, picked = [], set()
    for arm in ("low_margin", "low_margin", "low_margin", "uniform"):
        face = next(f for f in (low if arm == "low_margin" else pool) if f not in picked)
        picked.add(face)
        expected.append((face, arm))
    queue = client.post(base + "/queue", json={"limit": 4}).json()
    assert [item["face_id"] for item in queue["items"]] == sorted(picked, key=face_check_rank)
    assert set(queue["items"][0]) == {"face_id", "photo_id", "person_id", "name", "taken_at_local", "thumbnail_url"}
    margin = {9: -1.0, 10: -1.0, 11: -1.0, 12: 1.0, 13: 1.0, 14: 1.0, 15: 1.0, 16: None}
    with connect("api", library[0]) as db:
        assigned = [tuple(r) for r in db.execute(
            "SELECT face_id,arm,margin,selector FROM face_check_events WHERE event='assigned' ORDER BY id")]
        assert assigned == [(face, arm, margin[face], "margin:2") for face, arm in expected]
        rivals = [tuple(r) for r in db.execute(
            "SELECT face_id,rival_person_id,rival_cosine FROM face_check_events WHERE event='assigned' ORDER BY id")]
        assert rivals == [(face, b, float(face in low)) if margin[face] is not None else (face, None, None)
                          for face, _ in expected]
        with pytest.raises(sqlite3.IntegrityError, match="arm fields"):
            db.execute("""INSERT INTO face_check_events(study,owner_id,event,surface,face_id,sample_rank,
                prior_person_id,response,created_at,arm,selector)
                VALUES ('face_check_v1',1,'response','page',9,'r',?,'yes','now','low_margin','margin:1')""", (a,))
    # Unanswered assignments come back before new picks; pausing the arm falls back to uniform.
    assert client.put("/photos/api/settings", json={"values": {"feedback.face_check_targeted_v1": 1}}).status_code == 422
    assert client.put("/photos/api/settings", json={"values": {"feedback.face_check_targeted_v1": False}}).status_code == 200
    queue = client.post(base + "/queue", json={"limit": 6}).json()
    fresh = [f for f in pool if f not in picked][:2]
    assert [item["face_id"] for item in queue["items"]] == sorted([*picked, *fresh], key=face_check_rank)
    with connect("api", library[0]) as db:
        assert [tuple(r) for r in db.execute(
            "SELECT face_id,arm FROM face_check_events WHERE event='assigned' ORDER BY id LIMIT -1 OFFSET 4")] == [
            (face, "uniform") for face in fresh]
        assert not db.execute("SELECT 1 FROM face_check_events WHERE face_id=17").fetchone()
        assert not db.execute("SELECT 1 FROM face_labels WHERE face_id>8").fetchone()


def test_face_check_zero_margin_is_outside_the_low_margin_stratum(client, library):
    def vector(*axes):
        return struct.pack("<512f", *[len(axes) ** -0.5 if i in axes else 0.0 for i in range(512)])

    client.post("/photos/api/people/clusters/1", json={"name": "A"})
    client.post("/photos/api/people/clusters/2", json={"name": "B"})
    with connect("migrate", library[0]) as db:
        db.execute("DELETE FROM vec_faces WHERE face_id=3")
        db.execute("INSERT INTO vec_faces VALUES (3,?)", (vector(1),))
        db.execute("UPDATE faces SET model_version=? WHERE id IN (1,2,3)", (FACE_VERSION,))
        # Face 10 is equally close to A's and B's verified faces, so its margin is exactly 0.
        db.execute("INSERT INTO faces VALUES (10,1,.1,.1,.2,.2,.99,1,?)", (FACE_VERSION,))
        db.execute("INSERT INTO vec_faces VALUES (10,?)", (vector(0, 1),))
    # The first pick is the low-margin arm's turn; a tie falls through to the uniform arm.
    queue = client.post("/photos/api/face-check/queue", json={"limit": 1}).json()
    assert [item["face_id"] for item in queue["items"]] == [10]
    with connect("api", library[0]) as db:
        arm, margin = db.execute("SELECT arm,margin FROM face_check_events WHERE event='assigned'").fetchone()
    assert arm == "uniform" and margin == pytest.approx(0.0, abs=1e-6)


def test_face_check_cached_rival_tracks_a_tie_then_a_new_unique_winner(client, library):
    a = client.post("/photos/api/people/clusters/1", json={"name": "A"}).json()["id"]
    b = client.post("/photos/api/people/clusters/2", json={"name": "B"}).json()["id"]
    base = "/photos/api/face-check"

    def vector(x, y, z):
        return struct.pack("<512f", x, y, z, *([0.] * 509))

    with connect("migrate", library[0]) as db:
        db.execute("INSERT INTO people(id,owner_id,name,created_at) VALUES (310,1,'C','now')")
        db.execute("UPDATE faces SET model_version=? WHERE id IN (1,2,3)", (FACE_VERSION,))
        db.execute("DELETE FROM vec_faces WHERE face_id=3")
        db.execute("INSERT INTO vec_faces VALUES (3,?)", (vector(0, .8, .6),))
        for i in (9, 10, 11):
            db.execute("INSERT INTO faces VALUES (?,1,.1,.1,.2,.2,.99,1,?)", (i, FACE_VERSION))
            db.execute("INSERT INTO vec_faces VALUES (?,?)", (i, vector(0, 1, 0)))

    for step, (rival, score) in enumerate([(b, .8), (None, .8), (310, 1.)]):
        if step:
            with connect("migrate", library[0]) as db:
                i = 20 + step
                db.execute("INSERT INTO faces VALUES (?,1,.1,.1,.2,.2,.99,NULL,?)", (i, FACE_VERSION))
                db.execute("INSERT INTO face_overrides VALUES (?,310)", (i,))
                db.execute("INSERT INTO face_labels VALUES (?,310,'now',1)", (i,))
                db.execute("INSERT INTO vec_faces VALUES (?,?)", (i, vector(0, .8, .6) if step == 1 else vector(0, 1, 0)))
        item = client.post(base + "/queue", json={"limit": 1}).json()["items"][0]
        assert set(item) == {"face_id", "photo_id", "person_id", "name", "taken_at_local", "thumbnail_url"}
        with connect("api", library[0]) as db:
            recorded = db.execute("SELECT prior_person_id,rival_person_id,rival_cosine,margin FROM face_check_events "
                                  "WHERE event='assigned' AND face_id=?", (item["face_id"],)).fetchone()
            assert tuple(recorded) == (a, rival, pytest.approx(score), pytest.approx(-score))
        assert client.post(base + "/events", json={"surface": "page", "event": "skipped", "face_id": item["face_id"]}).status_code == 204


def test_face_check_targets_lowest_margin_first_with_four_targeted_per_uniform(client, library):
    def vector(a, b):
        return struct.pack("<512f", a, b, *[0.0] * 510)

    client.post("/photos/api/people/clusters/1", json={"name": "A"})
    client.post("/photos/api/people/clusters/2", json={"name": "B"})
    with connect("migrate", library[0]) as db:
        db.execute("DELETE FROM vec_faces WHERE face_id=3")
        db.execute("INSERT INTO vec_faces VALUES (3,?)", (vector(0, 1),))
        db.execute("UPDATE faces SET model_version=? WHERE id IN (1,2,3)", (FACE_VERSION,))
        # Cluster A inherits faces leaning toward B by different amounts, plus clearly-A faces.
        leaning = {9: (.6, .8), 10: (0, 1), 11: (.3, .95), 12: (.5, .87), 13: (.65, .76)}
        for face, (a, b) in {**leaning, 14: (1, 0), 15: (1, 0), 16: (1, 0)}.items():
            db.execute("INSERT INTO faces VALUES (?,1,.1,.1,.2,.2,.99,1,?)", (face, FACE_VERSION))
            db.execute("INSERT INTO vec_faces VALUES (?,?)", (face, vector(a, b)))
    queue = client.post("/photos/api/face-check/queue", json={"limit": 6}).json()
    assert len(queue["items"]) == 6
    with connect("api", library[0]) as db:
        assigned = [tuple(r) for r in db.execute(
            "SELECT face_id,arm FROM face_check_events WHERE event='assigned' ORDER BY id")]
    by_margin = sorted(leaning, key=lambda face: leaning[face][0] - leaning[face][1])
    ranked = sorted([*leaning, 14, 15, 16], key=face_check_rank)
    expected, low, uniform = [], 0, 0
    while len(expected) < 6:
        face = next((f for f in by_margin if f not in {e[0] for e in expected}), None) if low < 4 * (uniform + 1) else None
        arm = "low_margin"
        if face is None:
            face, arm = next(f for f in ranked if f not in {e[0] for e in expected}), "uniform"
        low, uniform = low + (arm == "low_margin"), uniform + (arm == "uniform")
        expected.append((face, arm))
    assert expected[:4] == [(face, "low_margin") for face in by_margin[:4]] and expected[4][1] == "uniform"
    assert assigned == expected


@pytest.mark.parametrize("pool_size,near_ties", [(4201, False), (4201, True), (32769, False)])
def test_face_check_large_pool_fetches_vectors_in_bounded_id_order(client, library, monkeypatch, pool_size, near_ties):
    import inspect
    import api.app as app_module

    def vector(axis):
        return struct.pack("<512f", *[float(i == axis) for i in range(512)])

    client.post("/photos/api/people/clusters/1", json={"name": "A"})
    client.post("/photos/api/people/clusters/2", json={"name": "B"})
    pool = list(range(9, 9 + pool_size))
    with connect("migrate", library[0]) as db:
        db.execute("BEGIN")
        db.execute("DELETE FROM vec_faces WHERE face_id=3")
        db.execute("INSERT INTO vec_faces VALUES (3,?)", (vector(1),))
        db.execute("UPDATE faces SET model_version=? WHERE id IN (1,2,3)", (FACE_VERSION,))
        db.executemany("INSERT INTO faces VALUES (?,1,.1,.1,.2,.2,.99,1,?)",
                       [(face, FACE_VERSION) for face in pool])
        db.executemany("INSERT INTO vec_faces VALUES (?,?)",
                       [(face, struct.pack("<512f", 1 + (face % 5 - 2) * 1e-6, 1, *([0.0] * 510))
                         if near_ties else vector(face % 2)) for face in pool])

    original = app_module.connect
    queries = []
    resident = 0
    peak_resident = 0

    class TrackedEmbedding(bytes):
        def __new__(cls, value):
            nonlocal resident, peak_resident
            result = super().__new__(cls, value)
            resident += 1
            peak_resident = max(peak_resident, resident)
            return result

        def __del__(self):
            nonlocal resident
            resident -= 1

    class VectorCursor:
        def __init__(self, cursor):
            self.cursor = cursor

        def fetchall(self):
            return [(row[0], TrackedEmbedding(row[1])) for row in self.cursor.fetchall()]

    class TracedConnection:
        def __init__(self, db):
            self.db = db

        def __getattr__(self, name):
            return getattr(self.db, name)

        def __enter__(self):
            self.db.__enter__()
            return self

        def __exit__(self, *args):
            return self.db.__exit__(*args)

        def execute(self, sql, *args):
            if sql.startswith("SELECT f.id,v.embedding FROM faces"):
                assert resident == 0, "Previous vector batch must be released before fetching the next"
                return VectorCursor(self.db.execute(sql, *args))
            return self.db.execute(sql, *args)

    def trace_connections(*args, **kwargs):
        db = original(*args, **kwargs)
        db.set_trace_callback(lambda sql: queries.append(sql)
                              if sql.startswith("SELECT f.id,v.embedding FROM faces") else None)
        return TracedConnection(db)

    monkeypatch.setattr(app_module, "connect", trace_connections)
    ranked = sorted(pool, key=face_check_rank)
    low = (sorted([face for face in ranked if face % 5 < 2], key=lambda face: face % 5)
           if near_ties else [face for face in ranked if face % 2])
    chosen = set()
    expected = []
    for arm in ("low_margin",) * 4 + ("uniform",) + ("low_margin",) * 4 + ("uniform",):
        face = next(face for face in (low if arm == "low_margin" else ranked) if face not in chosen)
        chosen.add(face)
        expected.append((face, arm))
    base = "/photos/api/face-check"
    response = client.post(base + "/queue", json={"limit": 10})
    assert response.status_code == 200
    assert [item["face_id"] for item in response.json()["items"]] == sorted(chosen, key=face_check_rank)
    assert len(queries) == (pool_size + 4095) // 4096
    assert peak_resident == 4096 and resident == 0
    queue = next(route.endpoint for route in client.app.routes
                 if getattr(route, "path", "") == base + "/queue")
    picks = inspect.getclosurevars(queue).nonlocals["face_check_picks"]
    margins = inspect.getclosurevars(picks).nonlocals["face_check_margins"]
    cache = inspect.getclosurevars(margins).nonlocals["margin_cache"]
    assert len(cache["scores"]) == min(pool_size, 32768)
    fetched = []
    for query in queries:
        ids = [int(value) for value in query.rsplit("IN (", 1)[1].rstrip(")").split(",")]
        assert len(ids) <= 4096
        fetched.extend(ids)
    assert fetched == pool
    with connect("api", library[0]) as db:
        assert [tuple(row) for row in db.execute(
            "SELECT face_id,arm FROM face_check_events WHERE event='assigned' ORDER BY id")] == expected
    for item in response.json()["items"]:
        assert client.post(base + "/events", json={
            "event": "skipped", "surface": "page", "face_id": item["face_id"]}).status_code == 204
    next_batch = client.post(base + "/queue", json={"limit": 10}).json()["items"]
    assert len(next_batch) == 10
    assert not chosen.intersection(item["face_id"] for item in next_batch)
    for arm in ("low_margin",) * 4 + ("uniform",) + ("low_margin",) * 4 + ("uniform",):
        face = next(face for face in (low if arm == "low_margin" else ranked) if face not in chosen)
        chosen.add(face)
        expected.append((face, arm))
    with connect("api", library[0]) as db:
        assert [tuple(row) for row in db.execute(
            "SELECT face_id,arm FROM face_check_events WHERE event='assigned' ORDER BY id")] == expected
    assert len(cache["scores"]) <= 32768 and resident == 0


def test_startup_prewarm_fills_face_check_margins_without_changing_picks(client, library, monkeypatch, tmp_path):
    import inspect
    import time

    def vector(a, b):
        return struct.pack("<512f", a, b, *[0.0] * 510)

    client.post("/photos/api/people/clusters/1", json={"name": "A"})
    client.post("/photos/api/people/clusters/2", json={"name": "B"})
    with connect("migrate", library[0]) as db:
        db.execute("DELETE FROM vec_faces WHERE face_id=3")
        db.execute("INSERT INTO vec_faces VALUES (3,?)", (vector(0, 1),))
        db.execute("UPDATE faces SET model_version=? WHERE id IN (1,2,3)", (FACE_VERSION,))
        for face in range(9, 40):
            db.execute("INSERT INTO faces VALUES (?,1,.1,.1,.2,.2,.99,1,?)", (face, FACE_VERSION))
            db.execute("INSERT INTO vec_faces VALUES (?,?)", (face, vector(face % 7 / 7, 1 - face % 7 / 7)))
    base = "/photos/api/face-check"
    for item in client.post(base + "/queue", json={"limit": 4}).json()["items"]:
        assert client.post(base + "/events", json={
            "event": "skipped", "surface": "page", "face_id": item["face_id"]}).status_code == 204
    unwarmed = tmp_path / "unwarmed.sqlite"
    with connect("api", library[0]) as source, sqlite3.connect(unwarmed) as target:
        source.backup(target)

    def started(path, prewarm):
        monkeypatch.setenv("PHOTOHOST_FACE_CHECK_PREWARM", "1" if prewarm else "0")
        app = create_app(db_path=path, store_root=library[1], text_encoder=lambda q: [1.0] + [0.0] * 767)
        queue = next(r.endpoint for r in app.routes if getattr(r, "path", "") == base + "/queue")
        nonlocals = inspect.getclosurevars(queue).nonlocals
        margins = inspect.getclosurevars(nonlocals["face_check_picks"]).nonlocals["face_check_margins"]
        return app, inspect.getclosurevars(margins).nonlocals["margin_cache"], nonlocals["margin_lock"]

    def picks(app, path):
        with TestClient(app) as fresh:
            assert len(fresh.post(base + "/queue", json={"limit": 10}).json()["items"]) == 10
        with connect("api", path) as db:
            return [tuple(r) for r in db.execute(
                "SELECT face_id,arm FROM face_check_events WHERE event='assigned' ORDER BY id")]

    app, cache, lock = started(library[0], True)
    with TestClient(app):
        # The load owns the margin lock before serving starts, so no early request can score the pool cold.
        assert lock.locked() or cache["scores"]
        deadline = time.monotonic() + 5
        while not cache["scores"] and time.monotonic() < deadline:
            time.sleep(0.02)
        assert cache["owner"] == 1 and cache["scores"]
        warmed = dict(cache["scores"])
    expected_app, expected_cache, _ = started(unwarmed, False)
    assert picks(app, library[0]) == picks(expected_app, unwarmed)
    # The prewarm scores exactly what the first unwarmed queue request has to score.
    assert {face: score for face, score in expected_cache["scores"].items() if face in warmed} == {
        face: warmed[face] for face in expected_cache["scores"] if face in warmed}
    assert set(expected_cache["scores"]) <= set(warmed)

    monkeypatch.setenv("PHOTOHOST_FACE_CHECK_PREWARM", "0")
    app, cache, lock = started(library[0], False)
    with TestClient(app):
        time.sleep(0.2)
    assert cache["owner"] is None and not cache["scores"] and not lock.locked()


@pytest.mark.parametrize("enabled", [True, False])
def test_production_default_path_face_prewarm_before_slot_readiness(client, library, monkeypatch, tmp_path, enabled):
    import contextlib
    import inspect
    import api.app as app_module

    client.post("/photos/api/people/clusters/1", json={"name": "A"})
    with connect("migrate", library[0]) as db:
        db.execute("UPDATE faces SET model_version=?", (FACE_VERSION,))
        embedding = db.execute("SELECT embedding FROM vec_faces WHERE face_id=1").fetchone()[0]
        for face in range(9, 19):
            db.execute("INSERT INTO faces VALUES (?,1,.1,.1,.2,.2,.99,1,?)", (face, FACE_VERSION))
            db.execute("INSERT INTO vec_faces VALUES (?,?)", (face, embedding))
    assert client.post("/photos/api/face-check/queue", json={"limit": 1}).status_code == 200
    root = tmp_path / "production"
    (root / "db").mkdir(parents=True)
    path = root / "db" / "photos.sqlite"
    with contextlib.closing(connect("api", library[0])) as source, contextlib.closing(sqlite3.connect(path)) as target:
        source.backup(target)
    monkeypatch.setenv("PHOTOHOST_ROOT", str(root))
    monkeypatch.setenv("PHOTOHOST_SLOT", "test-prewarm")
    monkeypatch.setenv("PHOTOHOST_TEXT_PREWARM", "0")
    monkeypatch.setenv("PHOTOHOST_FACE_CHECK_PREWARM", "1" if enabled else "0")
    app = create_app()
    assert app.state.db_path is None
    queue = next(r.endpoint for r in app.routes if getattr(r, "path", "") == "/photos/api/face-check/queue")
    nonlocals = inspect.getclosurevars(queue).nonlocals
    margins = inspect.getclosurevars(nonlocals["face_check_picks"]).nonlocals["face_check_margins"]
    cache = inspect.getclosurevars(margins).nonlocals["margin_cache"]
    original = app_module.connect
    sizes = []

    def observe(*args, **kwargs):
        sizes.append(kwargs.get("cache_size_kib"))
        return original(*args, **kwargs)

    monkeypatch.setattr(app_module, "connect", observe)
    with TestClient(app):
        assert bool(cache["scores"]) == enabled
        assert not nonlocals["margin_lock"].locked()
    assert sizes == ([65536] if enabled else [])
    with connect("api", path) as db:
        assert db.execute("SELECT count(*) FROM face_check_events WHERE event='assigned'").fetchone()[0] == 1


def test_face_check_page_cache_is_scoped_to_queue_requests(client, monkeypatch):
    import api.app as app_module

    original = app_module.connect
    sizes = []

    def observe(*args, **kwargs):
        db = original(*args, **kwargs)
        sizes.append(db.execute("PRAGMA cache_size").fetchone()[0])
        return db

    monkeypatch.setattr(app_module, "connect", observe)
    assert client.post("/photos/api/face-check/queue", json={"limit": 10}).status_code == 200
    assert sizes == [-65536]
    sizes.clear()
    assert client.get("/photos/api/face-check").status_code == 200
    assert sizes == [-2000]
    sizes.clear()
    assert client.post("/photos/api/face-check/events",
                       json={"event": "dismissed", "surface": "banner"}).status_code == 204
    assert sizes == [-2000]


def write_face_priority(library, entries):
    path = library[1] / "models" / "face-review-priority.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"version": 1, "generated_at": utcnow(), "entries": entries}))
    return path


@pytest.mark.parametrize("change", ["unchanged", "added", "removed", "exemplar_vector", "candidate_vector", "mapping"])
@pytest.mark.parametrize("near_ties", [False, True])
def test_face_check_reuses_only_current_similarity_evidence(client, library, monkeypatch, change, near_ties):
    import numpy as np
    import api.app as app_module

    def vector(axis):
        return struct.pack("<512f", *[float(i == axis) for i in range(512)])

    a = client.post("/photos/api/people/clusters/1", json={"name": "A"}).json()["id"]
    b = client.post("/photos/api/people/clusters/2", json={"name": "B"}).json()["id"]
    with connect("migrate", library[0]) as db:
        db.execute("DELETE FROM vec_faces WHERE face_id=3")
        db.execute("INSERT INTO vec_faces VALUES (3,?)", (vector(1),))
        db.execute("UPDATE faces SET model_version=? WHERE id IN (1,2,3)", (FACE_VERSION,))
        for face in range(9, 70):
            db.execute("INSERT INTO faces VALUES (?,1,.1,.1,.2,.2,.99,1,?)", (face, FACE_VERSION))
            embedding = (struct.pack("<512f", 1 + (face % 5 - 2) * 1e-6, 1, *([0.0] * 510))
                         if near_ties else vector(face % 3))
            db.execute("INSERT INTO vec_faces VALUES (?,?)", (face, embedding))

    original = app_module.unit_rows
    products = []

    class TracedMatrix(np.ndarray):
        def __matmul__(self, other):
            products.append(self.shape[0] * other.shape[1])
            return super().__matmul__(other)

    monkeypatch.setattr(app_module, "unit_rows", lambda blobs: original(blobs).view(TracedMatrix))
    base = "/photos/api/face-check"
    first = client.post(base + "/queue", json={"limit": 10}).json()["items"]
    for index, item in enumerate(first):
        if change == "added" and index == 0:
            assert client.post(f"{base}/{item['face_id']}/answer",
                               json={"response": "yes", "prior_person_id": a}).status_code == 200
        else:
            assert client.post(base + "/events", json={
                "event": "skipped", "surface": "page", "face_id": item["face_id"]}).status_code == 204
    fresh = min(set(range(9, 70)) - {item["face_id"] for item in first})
    with connect("migrate", library[0]) as db:
        if change == "removed":
            db.execute("UPDATE face_labels SET verified=0 WHERE face_id=1")
        elif change == "exemplar_vector":
            db.execute("DELETE FROM vec_faces WHERE face_id=1")
            db.execute("INSERT INTO vec_faces VALUES (1,?)", (vector(2),))
        elif change == "candidate_vector":
            db.execute("DELETE FROM vec_faces WHERE face_id=?", (fresh,))
            db.execute("INSERT INTO vec_faces VALUES (?,?)", (fresh, vector(1)))
        elif change == "mapping":
            db.execute("UPDATE cluster_person SET person_id=? WHERE cluster_id=1", (b,))
        before = db.execute("SELECT max(id) FROM face_check_events").fetchone()[0]
        cold_path = library[1] / "cold.sqlite"
        with sqlite3.connect(cold_path) as cold:
            db.backup(cold)

    products.clear()
    warm = client.post(base + "/queue", json={"limit": 10})
    assert warm.status_code == 200
    warm_work = sum(products)
    products.clear()
    with TestClient(create_app(db_path=cold_path, store_root=library[1])) as cold:
        expected = cold.post(base + "/queue", json={"limit": 10})
    assert expected.status_code == 200 and warm.json() == expected.json()
    cold_work = sum(products)
    if change == "unchanged":
        assert warm_work == 0 and cold_work > 0
    elif change in ("added", "candidate_vector"):
        assert 0 < warm_work < cold_work
    else:
        assert warm_work == cold_work > 0
    with connect("api", library[0]) as warm_db, connect("api", cold_path) as cold_db:
        query = ("SELECT face_id,arm,margin,priority,rival_person_id,rival_cosine FROM face_check_events "
                 "WHERE event='assigned' AND id>? ORDER BY id")
        actual = [tuple(row) for row in warm_db.execute(query, (before,))]
        expected = [tuple(row) for row in cold_db.execute(query, (before,))]
        for row, other in zip(actual, expected):
            assert row[:2] == other[:2] and row[3:5] == other[3:5]
            for col in (2, 5):
                assert row[col] == pytest.approx(other[col], abs=1e-6) if other[col] is not None else row[col] is None
        assert len(actual) == len(expected)
    assert not {item["face_id"] for item in first}.intersection(item["face_id"] for item in warm.json()["items"])


@pytest.mark.parametrize("response", ["yes", "no_other", "no_unknown", "unsure", "skipped"])
def test_priority_face_is_blind_non_study_and_every_answer_retires_it(client, library, response):
    from worker.audit_feedback import ARM_ANSWERS

    a = client.post("/photos/api/people/clusters/1", json={"name": "A"}).json()["id"]
    b = client.post("/photos/api/people/clusters/2", json={"name": "B"}).json()["id"]
    with connect("migrate", library[0]) as db:
        for face in (9, 10, 11):
            db.execute("INSERT INTO faces VALUES (?,1,.1,.1,.2,.2,.99,1,'test')", (face,))
    target = max((9, 10, 11), key=face_check_rank)
    entry = {"owner_id": 1, "face_id": target, "person_id": a, "photo_sha256": f"{1:064x}"}
    write_face_priority(library, [
        entry,
        {**entry, "face_id": 1},  # human-confirmed faces remain excluded
        {**entry, "face_id": 4, "owner_id": 2, "photo_sha256": f"{5:064x}"},
        {**entry, "face_id": min((9, 10, 11), key=face_check_rank), "person_id": b},
    ])
    base = "/photos/api/face-check"
    item = client.post(base + "/queue", json={"limit": 1}).json()["items"][0]
    assert item["face_id"] == target
    assert set(item) == {"face_id", "photo_id", "person_id", "name", "taken_at_local", "thumbnail_url"}
    assert client.post(base + "/queue", json={"limit": 1}).json()["items"] == [item]
    with connect("api", library[0]) as db:
        assert tuple(db.execute("SELECT priority,arm,margin,selector FROM face_check_events "
                                "WHERE event='assigned'").fetchone()) == (1, None, None, None)
    if response == "skipped":
        assert client.post(base + "/events", json={"surface": "page", "event": response,
                                                   "face_id": target}).status_code == 204
    else:
        body = {"response": response, "prior_person_id": a}
        if response == "no_other":
            body["person_id"] = b
        assert client.post(f"{base}/{target}/answer", json=body).status_code == 200
        assert client.post(f"{base}/{target}/answer", json=body).status_code == 409
    next_items = client.post(base + "/queue", json={"limit": 10}).json()["items"]
    assert target not in {item["face_id"] for item in next_items}
    with connect("api", library[0]) as db:
        assert db.execute(ARM_ANSWERS).fetchall() == []
        if response in ("unsure", "skipped"):
            assert not db.execute("SELECT 1 FROM face_labels WHERE face_id=?", (target,)).fetchone()
        with pytest.raises(sqlite3.IntegrityError, match="priority belongs"):
            db.execute("""INSERT INTO face_check_events(study,owner_id,event,surface,face_id,sample_rank,
                created_at,priority) VALUES ('face_check_v1',1,'exposed','page',?,'rank',?,1)""",
                       (target, utcnow()))


def test_priority_preserves_pending_assignments_and_rejects_stale_hints(client, library):
    a = client.post("/photos/api/people/clusters/1", json={"name": "A"}).json()["id"]
    with connect("migrate", library[0]) as db:
        for face in (9, 10, 11):
            db.execute("INSERT INTO faces VALUES (?,1,.1,.1,.2,.2,.99,1,'test')", (face,))
    base = "/photos/api/face-check"
    first = client.post(base + "/queue", json={"limit": 1}).json()["items"][0]
    target = max((9, 10, 11), key=face_check_rank)
    entry = {"owner_id": 1, "face_id": target, "person_id": a, "photo_sha256": f"{1:064x}"}
    write_face_priority(library, [entry])
    assert client.post(base + "/queue", json={"limit": 1}).json()["items"] == [first]
    client.post(base + "/events", json={"surface": "page", "event": "skipped", "face_id": first["face_id"]})
    # Hash and current identity must both match; a stale hint falls back to normal ranking.
    write_face_priority(library, [{**entry, "photo_sha256": f"{2:064x}"}])
    next_item = client.post(base + "/queue", json={"limit": 1}).json()["items"][0]
    assert next_item["face_id"] == min(set((9, 10, 11)) - {first["face_id"]}, key=face_check_rank)
    with connect("api", library[0]) as db:
        assert db.execute("SELECT sum(priority) FROM face_check_events").fetchone()[0] == 0


def test_invalid_priority_file_fails_explicitly_without_assigning_faces(client, library, caplog):
    client.post("/photos/api/people/clusters/1", json={"name": "A"})
    with connect("migrate", library[0]) as db:
        db.execute("INSERT INTO faces VALUES (9,1,.1,.1,.2,.2,.99,1,'test')")
    path = write_face_priority(library, [])
    path.write_text('{"version":1,"entries":[{"private":"must-not-be-displayed"}]}')
    caplog.set_level(logging.INFO, logger="api.app")
    caplog.clear()
    response = client.post("/photos/api/face-check/queue", json={})
    assert response.status_code == 503
    assert "private" not in response.text
    assert "Face review priority is unavailable or invalid" in caplog.text
    assert not any(message.startswith("Face check queue ") for message in caplog.messages)
    with connect("api", library[0]) as db:
        assert db.execute("SELECT count(*) FROM face_check_events").fetchone()[0] == 0


def test_expired_priority_resumes_uniform_selection_and_oversized_file_is_refused(client, library):
    from datetime import datetime, timedelta, timezone
    from api.review_priority import MAX_BYTES

    a = client.post("/photos/api/people/clusters/1", json={"name": "A"}).json()["id"]
    with connect("migrate", library[0]) as db:
        for face in (9, 10):
            db.execute("INSERT INTO faces VALUES (?,1,.1,.1,.2,.2,.99,1,'test')", (face,))
    target = max((9, 10), key=face_check_rank)
    path = write_face_priority(library, [{"owner_id": 1, "face_id": target, "person_id": a,
                                        "photo_sha256": f"{1:064x}"}])
    expired = json.loads(path.read_text())
    expired["generated_at"] = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()
    path.write_text(json.dumps(expired))
    queue = client.post("/photos/api/face-check/queue", json={"limit": 1}).json()
    assert queue["items"][0]["face_id"] == min((9, 10), key=face_check_rank)
    path.write_bytes(b" " * (MAX_BYTES + 1))
    assert client.post("/photos/api/face-check/queue", json={}).status_code == 503
    with connect("api", library[0]) as db:
        assert db.execute("SELECT count(*) FROM face_check_events").fetchone()[0] == 1


def test_contributions_count_only_explicit_owner_reviews_and_never_assign(client, library):
    a = client.post("/photos/api/people/clusters/1", json={"name": "A"}).json()["id"]
    with connect("migrate", library[0]) as db:
        db.execute("INSERT INTO faces VALUES (9,1,.1,.1,.2,.2,.99,1,'test')")
        db.execute("INSERT INTO face_labels VALUES (4,NULL,?,1)", (utcnow(),))  # other owner
        db.execute("INSERT INTO face_labels VALUES (3,NULL,?,0)", (utcnow(),))  # inferred, not human
        db.execute("""INSERT INTO face_correction_events
            (face_id,source,prior_person_id,new_person_id,prior_basis,reviewed_at)
            VALUES (1,'unspecified',?,NULL,'override',?)""", (a, utcnow()))
        db.execute("""INSERT INTO face_correction_events
            (face_id,source,prior_person_id,new_person_id,prior_basis,reviewed_at)
            VALUES (2,'picker_v1',NULL,?,'unassigned',?)""", (a, utcnow()))
    first = client.get("/photos/api/contributions")
    assert first.status_code == 200
    data = first.json()
    assert data["tasks"] == {"faces": 1, "conflicts": 0, "triage": 2, "duplicates": 0}
    assert data["progress"] == {"faces_verified": 2, "face_checks": 0, "face_corrections": 0,
                                "duplicate_pairs": 0, "category_reviews": 0, "triaged_photos": 0}
    with connect("api", library[0]) as db:
        assert db.execute("SELECT count(*) FROM face_check_events").fetchone()[0] == 0
    client.post("/photos/api/face-check/queue", json={})
    client.post("/photos/api/face-check/9/answer", json={"response": "yes", "prior_person_id": a})
    for _ in range(2):
        client.post("/photos/api/decisions", json={"photo_ids": [1], "decision": "keep"})
        client.post("/photos/api/photos/1/categories", json={"name": "Test", "decision": "added"})
    after = client.get("/photos/api/contributions").json()
    assert after["tasks"]["faces"] == 0
    assert after["progress"] == {"faces_verified": 3, "face_checks": 1, "face_corrections": 0,
                                "duplicate_pairs": 0, "category_reviews": 1, "triaged_photos": 1}
    client.put("/photos/api/settings", json={"values": {"feedback.face_check_v1": False}})
    assert client.get("/photos/api/contributions").json()["tasks"]["faces"] == 0


@pytest.mark.parametrize("break_streak", ["targeted", "correction", "skip", "stale", "pending_batch"])
def test_contributions_prioritizes_triage_only_after_50_recent_bound_routine_confirmations(client, library, break_streak):
    a = client.post("/photos/api/people/clusters/1", json={"name": "A"}).json()["id"]
    with connect("migrate", library[0]) as db:
        db.executemany("INSERT INTO faces VALUES (?,1,.1,.1,.2,.2,.99,1,'test')", [(i,) for i in range(10, 71)])
        def append(face, event, *, arm=None, response=None, owner=1, stale=False):
            db.execute("""INSERT INTO face_check_events
                (study,owner_id,event,surface,face_id,sample_rank,prior_person_id,response,created_at,arm,selector)
                VALUES ('face_check_v1',?,?,'page',?,'r',?,?,?,?,?)""",
                       (owner, event, face, a, response, '2000-01-01T00:00:00Z' if stale else utcnow(),
                        arm, 'margin:2' if arm else None))
        def recent():
            return client.get("/photos/api/contributions").json().get("recent_routine_confirmations")
        for i in range(10, 59):
            append(i, "assigned", arm="uniform")
            append(i, "response", response="yes")
        append(4, "assigned", arm="uniform", owner=2)
        append(4, "response", response="yes", owner=2)
        assert recent() is None
        append(59, "assigned", arm="uniform")
        assert recent() is None
        if break_streak == "pending_batch":
            # The next batch can arrive before the last answer of the current one.
            for face in range(60, 70):
                append(face, "assigned", arm="uniform")
            assert recent() is None  # The ten pending faces do not complete 49 answers.
        append(59, "response", response="yes")
        count = db.execute("SELECT count(*) FROM face_check_events").fetchone()[0]
        assert recent() == 50 and db.execute("SELECT count(*) FROM face_check_events").fetchone()[0] == count
        if break_streak == "pending_batch":
            append(70, "assigned", arm="uniform")
            assert recent() is None
            return
        append(60, "assigned", arm="low_margin" if break_streak == "targeted" else "uniform", stale=break_streak == "stale")
        if break_streak in ("targeted", "stale"):
            assert recent() is None
        if break_streak == "skip":
            append(60, "skipped")
        else:
            append(60, "response", response="no_unknown" if break_streak == "correction" else "yes")
        assert recent() is None


def test_changelog_serves_entries_and_reports_an_unusable_file(client, library, tmp_path):
    assert client.get("/photos/api/changelog").json() == {"entries": json.loads(CHANGELOG_PATH.read_text(encoding="utf-8"))}
    database, root = library
    files = {"good": [{"date": "2026-11-02", "text": "B."}, {"date": "2026-11-01", "text": "A."}],
             "tagged": [{"date": "2026-11-01", "text": "[Mobile] A."}]}
    for name, entries in files.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(entries), encoding="utf-8")
    for name, status in (("good", 200), ("tagged", 503), ("missing", 503)):
        with TestClient(create_app(db_path=database, store_root=root, changelog=tmp_path / f"{name}.json")) as other:
            response = other.get("/photos/api/changelog")
            assert response.status_code == status
            assert (response.json() == {"entries": files["good"]}) == (name == "good")


def test_manual_photo_people_tag_missed_faces_without_face_training(client, library):
    alex = client.post("/photos/api/people/clusters/1", json={"name": "Alex"}).json()["id"]
    taylor = client.post("/photos/api/people/clusters/2", json={"name": "Taylor"}).json()["id"]
    db = connect("migrate", library[0])
    private = db.execute("INSERT INTO people(owner_id,name,created_at) VALUES (2,'Private',?)", (utcnow(),)).lastrowid
    hidden = db.execute("INSERT INTO people(owner_id,name,hidden,created_at) VALUES (1,'Hidden',1,?)", (utcnow(),)).lastrowid
    labels = db.execute("SELECT count(*) FROM face_labels").fetchone()[0]

    def together():
        return [p["id"] for p in client.get("/photos/api/photos", params=[("person_ids", alex), ("person_ids", taylor)]).json()["items"]]

    def count(person):
        return next(p["photo_count"] for p in client.get("/photos/api/people").json()["items"] if p["person_id"] == person)

    assert together() == [] and count(taylor) == 1
    assert {p["person_id"] for p in client.get("/photos/api/photos/4/people").json()["items"]} == {alex, taylor}
    response = client.post("/photos/api/photos/1/people", json={"person_id": taylor})
    assert response.status_code == 201 and [p["name"] for p in response.json()["items"]] == ["Taylor"]
    assert client.post("/photos/api/photos/1/people", json={"person_id": taylor}).status_code == 201
    assert [p["person_id"] for p in client.get("/photos/api/photos/1").json()["people"]] == [taylor]
    assert together() == [1] and count(taylor) == 2
    for photo, body, status in [
        (1, {"person_id": alex}, 409), (1, {"person_id": private}, 404), (1, {"person_id": hidden}, 422),
        (5, {"person_id": taylor}, 404), (999, {"person_id": taylor}, 404), (1, {}, 422),
    ]:
        assert client.post(f"/photos/api/photos/{photo}/people", json=body).status_code == status
    assert client.get("/photos/api/photos/5/people").status_code == 404
    assert db.execute("SELECT count(*) FROM face_labels").fetchone()[0] == labels
    with pytest.raises(sqlite3.IntegrityError, match="foreign person owner"):
        db.execute("INSERT INTO photo_people VALUES (1,?,?)", (private, utcnow()))
    # A tag stays visible with the identified face, but the unified view counts one person/photo.
    assert client.patch("/photos/api/faces/1/label", json={"person_id": taylor}).status_code == 200
    assert [p["person_id"] for p in client.get("/photos/api/photos/1").json()["people"]] == [taylor]
    assert count(taylor) == 2
    assert db.execute("SELECT photo_count FROM v_people WHERE person_id=?", (taylor,)).fetchone()[0] == 2
    assert client.patch("/photos/api/faces/1/label", json={"person_id": alex}).status_code == 200
    assert [p["person_id"] for p in client.get("/photos/api/photos/1").json()["people"]] == [taylor]
    assert count(taylor) == 2
    assert client.post(f"/photos/api/people/{alex}/merge", json={"person_ids": [taylor]}).status_code == 200
    assert [tuple(r) for r in db.execute("SELECT person_id FROM photo_people")] == [(alex,)]
    assert [p["person_id"] for p in client.get("/photos/api/photos/1").json()["people"]] == [alex]
    assert client.delete(f"/photos/api/photos/1/people/{alex}").json() == {"items": []}
    assert db.execute("SELECT count(*) FROM photo_people").fetchone()[0] == 0
    assert client.get("/photos/api/photos/1").json()["people"] == []
    assert client.delete(f"/photos/api/photos/1/people/{private}").status_code == 404
    db.close()


def test_face_labels_record_only_user_confirmed_faces(client, library):
    def setup(*statements):
        db = connect("migrate", library[0])
        for statement in statements:
            db.execute(statement, (utcnow(),) if "?" in statement else ())
        db.close()

    def labels():
        db = connect("migrate", library[0])
        try:
            return dict(db.execute("SELECT face_id,person_id FROM face_labels").fetchall())
        finally:
            db.close()

    alex = client.post("/photos/api/people/clusters/1", json={"name": "Alex"}).json()["id"]
    assert labels() == {1: alex, 2: alex}
    # The worker auto-assigns a later face into the named cluster; the user never reviewed it.
    setup("INSERT INTO faces VALUES (5,3,.1,.1,.3,.3,.99,1,'test')")
    assert client.post(f"/photos/api/people/{alex}/merge", json={"cluster_ids": [2]}).status_code == 200
    assert client.post("/photos/api/people/clusters/1", json={"name": "Alex"}).status_code == 201
    assert labels() == {1: alex, 2: alex, 3: alex}
    taylor = client.post("/photos/api/people/split", json={"face_ids": [2], "name": "Taylor"}).json()["id"]
    assert labels()[2] == taylor

    setup("INSERT INTO face_clusters VALUES (4,'test',?)", "INSERT INTO faces VALUES (6,3,.1,.1,.3,.3,.99,4,'test')",
          "INSERT INTO face_clusters VALUES (5,'test',?)", "INSERT INTO faces VALUES (7,3,.1,.1,.3,.3,.99,5,'test')",
          "INSERT INTO face_clusters VALUES (6,'test',?)", "INSERT INTO faces VALUES (8,3,.1,.1,.3,.3,.99,6,'test')")
    unknown = client.post("/photos/api/people/clusters/4/unknown").json()["id"]
    assert client.post(f"/photos/api/people/{alex}/merge", json={"person_ids": [unknown]}).status_code == 200
    assert 6 not in labels()
    hidden = client.post("/photos/api/people/clusters/5/unknown").json()["id"]
    assert 7 not in labels()
    assert client.patch(f"/photos/api/people/{hidden}", json={"name": "Sam", "hidden": False}).status_code == 200
    assert 7 not in labels()
    assert client.patch(f"/photos/api/people/{alex}", json={"hidden": True}).status_code == 200
    assert client.patch(f"/photos/api/people/{alex}", json={"hidden": False}).status_code == 200
    assert 5 not in labels()
    # Moving a named person's cluster does not relabel its unreviewed faces.
    jo = client.post("/photos/api/people/clusters/6", json={"name": "Jo", "cluster_ids": [1]}).json()["id"]
    assert labels() == {1: alex, 2: taylor, 3: alex, 8: jo}


def test_unknown_face_pages_sort_by_size_and_survive_assigning_earlier_groups(client, library):
    endpoint = "/photos/api/people/unknown"
    with connect("migrate", library[0]) as db:
        db.executemany("INSERT INTO face_clusters VALUES (?,'test',?)",
                       [(i, utcnow()) for i in range(4, 111)])
        db.executemany("INSERT INTO faces VALUES (?,?,.1,.1,.3,.3,.99,?,'test')",
                       [(i + 1, 4 if i == 110 else 1, i) for i in range(4, 111)])
        db.executemany("INSERT INTO faces VALUES (?,?,.1,.1,.3,.3,.99,?,'test')",
                       [(112, 2, 107), (113, 3, 107), (114, 2, 106), (115, 2, 106)])
    target = client.post("/photos/api/people/clusters/109", json={"name": "Alex"}).json()["id"]
    assert client.post("/photos/api/people/clusters/108/unknown").status_code == 200
    expected = [107, 1, 106, 2, *range(4, 106)]

    def page(**params):
        response = client.get(endpoint, params=params)
        assert response.status_code == 200
        data = response.json()
        return [card["cluster_id"] for card in data["items"]], data

    assert page(limit=100)[0] == expected[:100]
    items, first = page(limit=2)
    assert items == expected[:2]
    assert first["total"] == len(expected)
    assert [card["photo_count"] for card in first["items"]] == [3, 2]
    assert first["items"][1]["cover_face_id"] == 1
    assert client.post(f"/photos/api/people/{target}/merge", json={"cluster_ids": items}).status_code == 200
    middle, second = page(limit=4, after=first["next_cursor"])
    assert middle == expected[2:6]
    assert [card["photo_count"] for card in second["items"]] == [2, 1, 1, 1]
    remainder, final = page(limit=100, after=second["next_cursor"])
    assert remainder == expected[6:]
    assert final["next_cursor"] is None
    assert page(after=f"1:{expected[-1]}")[1] == {"items": [], "next_cursor": None}
    assert page()[1]["total"] == len(expected) - 2
    assert [card["person_id"] for card in client.get("/photos/api/people?named_only=true").json()["items"]] == [target]
    for params in [{"limit": 0}, {"limit": 101}, {"after": "-1:2"}, {"after": f"1:{2**63}"}, {"after": "not-a-cursor"}]:
        assert client.get(endpoint, params=params).status_code == 422


def test_click_to_name_assignment_is_eligible_for_training(client, library):
    from worker.train_faces import labeled_rows

    alex = client.post("/photos/api/people/clusters/2", json={"name": "Alex"}).json()["id"]
    with connect("migrate", library[0]) as db:
        db.execute("UPDATE faces SET model_version=? WHERE id IN (1,2)", (FACE_VERSION,))
        rejected = db.execute("INSERT INTO people(owner_id,name,created_at) VALUES (1,'Taylor',?)",
                              (utcnow(),)).lastrowid
        db.execute("INSERT INTO face_label_rejections VALUES (1,?,?)", (rejected, utcnow()))
        assert labeled_rows(db) == []

    assert client.post(f"/photos/api/people/{alex}/merge", json={"cluster_ids": [1], "preview_faces": {"1": 1}}).status_code == 200
    with connect("migrate", library[0]) as db:
        training = labeled_rows(db)
        assert [(row["id"], row["person_id"]) for row in training] == [(1, alex), (2, alex)]
        assert [row["supervision"] for row in training] == ["preview", "inherited"]
        assert json.loads(training[0]["rejected_people"]) == [rejected]


def test_person_suggestions_can_confirm_a_group_and_add_verified_labels(client, library):
    db = connect("migrate", library[0])
    now = utcnow()
    db.execute("UPDATE faces SET model_version=? WHERE id IN (1,2)", (FACE_VERSION,))
    db.execute("INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at,thumbs_ready_at) VALUES (6,1,?,'jpg',100,?,?)",
               ("6" * 64, now, now))
    db.execute("INSERT INTO face_clusters VALUES (4,'test',?)", (now,))
    db.execute("INSERT INTO faces VALUES (5,6,.1,.1,.3,.3,.99,4,?)", (FACE_VERSION,))
    db.execute("INSERT INTO vec_faces VALUES (5,?)", (struct.pack("<512f", 1.0, *([0.0] * 511)),))
    db.close()
    person = client.post("/photos/api/people/clusters/1", json={"name": "Alex"}).json()["id"]
    response = client.get(f"/photos/api/people/{person}/suggestions")
    assert response.status_code == 200
    assert [item["cluster_id"] for item in response.json()["items"]] == [4]
    endpoint = f"/photos/api/people/{person}/suggestions/4"
    review = client.post(endpoint, json={"decision": "yes"}).json()
    assert review["decision"] == "yes"
    db = connect("migrate", library[0])
    assert db.execute("SELECT person_id FROM cluster_person WHERE cluster_id=4").fetchone()[0] == person
    assert tuple(db.execute("SELECT person_id,verified FROM face_labels WHERE face_id=5").fetchone()) == (person, 1)
    assert db.execute("SELECT decision FROM face_suggestion_reviews WHERE cluster_id=4 AND person_id=?",
                      (person,)).fetchone()[0] == "yes"
    db.close()
    assert client.get(f"/photos/api/people/{person}/suggestions").json()["items"] == []
    assert client.post(endpoint + "/undo", json={"review_id": review["review_id"]}).status_code == 200
    assert [item["cluster_id"] for item in client.get(f"/photos/api/people/{person}/suggestions").json()["items"]] == [4]


def test_person_suggestions_remember_a_rejection(client, library):
    db = connect("migrate", library[0])
    now = utcnow()
    db.execute("UPDATE faces SET model_version=? WHERE id IN (1,2)", (FACE_VERSION,))
    db.execute("INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at,thumbs_ready_at) VALUES (6,1,?,'jpg',100,?,?)",
               ("6" * 64, now, now))
    db.execute("INSERT INTO face_clusters VALUES (4,'test',?)", (now,))
    db.execute("INSERT INTO faces VALUES (5,6,.1,.1,.3,.3,.99,4,?)", (FACE_VERSION,))
    db.execute("INSERT INTO vec_faces VALUES (5,?)", (struct.pack("<512f", 1.0, *([0.0] * 511)),))
    db.close()
    person = client.post("/photos/api/people/clusters/1", json={"name": "Alex"}).json()["id"]
    assert client.post(f"/photos/api/people/{person}/suggestions/4", json={"decision": "no"}).status_code == 200
    assert client.get(f"/photos/api/people/{person}/suggestions").json()["items"] == []


@pytest.mark.parametrize("decision", ["yes", "no"])
def test_suggestion_undo_restores_assignment_and_training_provenance(client, library, decision):
    from worker.audit_feedback import scorecard

    person = client.post("/photos/api/people/clusters/1", json={"name": "Alex"}).json()["id"]
    endpoint = f"/photos/api/people/{person}/suggestions/2"
    with connect("migrate", library[0]) as db:
        db.execute("INSERT INTO face_labels VALUES (3,NULL,?,0)", (utcnow(),))
        db.execute("INSERT INTO face_label_rejections VALUES (3,?,?)", (person, utcnow()))
        tables = ("cluster_person", "face_labels", "face_label_rejections", "face_suggestion_reviews")
        before = {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY 1,2")]
                  for table in tables}
    review = client.post(endpoint, json={"decision": decision}).json()
    if decision == "yes":
        with connect("migrate", library[0]) as db:
            assert tuple(db.execute("SELECT person_id,verified FROM face_labels WHERE face_id=3").fetchone()) == (person, 1)
            assert not db.execute("SELECT * FROM face_label_rejections WHERE face_id=3").fetchall()
    undo = client.post(endpoint + "/undo", json={"review_id": review["review_id"]})
    assert undo.status_code == 200
    with connect("migrate", library[0]) as db:
        assert {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY 1,2")]
                for table in tables} == before
        memberships = [tuple(row) for row in db.execute("""SELECT suggestion_review_id,face_id,person_id
            FROM face_batch_label_events WHERE action='confirm_suggestion'""")]
        assert memberships == ([(review["review_id"], 3, person)] if decision == "yes" else [])
        if decision == "yes":
            assert ["confirm_suggestion", 1, 1, 1, 1] in scorecard(db)["counts"]["face_batch_label_writes"]
        created, undone = db.execute("SELECT created_at,undone_at FROM face_suggestion_undo WHERE id=?",
                                     (review["review_id"],)).fetchone()
        assert created and undone and undone >= created
    assert client.post(endpoint + "/undo", json={"review_id": review["review_id"]}).status_code == 409


def test_suggestion_undo_rejects_conflicting_changes_and_unowned_reviews(client, library):
    person = client.post("/photos/api/people/clusters/1", json={"name": "Alex"}).json()["id"]
    endpoint = f"/photos/api/people/{person}/suggestions/2"
    review = client.post(endpoint, json={"decision": "yes"}).json()
    assert client.post(endpoint + "/undo", json={"review_id": review["review_id"] + 1}).status_code == 404
    assert client.post(f"/photos/api/people/{person}/suggestions/3/undo",
                       json={"review_id": review["review_id"]}).status_code == 404
    assert client.post(endpoint + "/undo", json={"review_id": review["review_id"], "person_id": person}).status_code == 422
    with connect("migrate", library[0]) as db:
        db.execute("INSERT INTO face_overrides VALUES (3,NULL)")
    assert client.post(endpoint + "/undo", json={"review_id": review["review_id"]}).status_code == 409
    with connect("migrate", library[0]) as db:
        assert db.execute("SELECT person_id FROM cluster_person WHERE cluster_id=2").fetchone()[0] == person
        assert db.execute("SELECT person_id FROM face_overrides WHERE face_id=3").fetchone()[0] is None


def test_suggestion_undo_requires_latest_review_and_preserves_existing_assignment(client):
    person = client.post("/photos/api/people/clusters/1", json={"name": "Alex"}).json()["id"]
    endpoint = f"/photos/api/people/{person}/suggestions/2"
    first = client.post(endpoint, json={"decision": "yes"}).json()["review_id"]
    second = client.post(endpoint, json={"decision": "yes"}).json()["review_id"]
    assert client.post(endpoint + "/undo", json={"review_id": first}).status_code == 409
    assert client.post(endpoint + "/undo", json={"review_id": second}).status_code == 200
    assert client.get(f"/photos/api/photos?person_id={person}").json()["total"] == 3
    assert client.post(endpoint + "/undo", json={"review_id": first}).status_code == 200
    assert client.get(f"/photos/api/photos?person_id={person}").json()["total"] == 2


def test_bulk_name_clusters_assigns_all_groups_to_one_person(client, library):
    response = client.post("/photos/api/people/clusters/1", json={"name": "Alex", "cluster_ids": [2, 1, 2]})
    assert response.status_code == 201
    person = response.json()["id"]
    assert client.get(f"/photos/api/photos?person_id={person}").json()["total"] == 3
    cards = client.get("/photos/api/people").json()["items"]
    assert len(cards) == 1
    assert (cards[0]["person_id"], cards[0]["name"], cards[0]["photo_count"]) == (person, "Alex", 3)
    with connect("api", library[0]) as db:
        rows = list(db.execute("SELECT batch_key,owner_id,cluster_id,face_id,person_id FROM face_batch_label_events "
                               "WHERE action='name_clusters' ORDER BY face_id"))
        assert len({row[0] for row in rows}) == 1
        assert [tuple(row)[1:] for row in rows] == [(1, 1, 1, person), (1, 1, 2, person), (1, 2, 3, person)]
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("DELETE FROM face_batch_label_events")


def test_batch_receipts_are_opt_in_and_track_only_faces_the_action_labels(client, library):
    assert client.put("/photos/api/settings", json={"values": {"feedback.face_v1": False}}).status_code == 200
    a = client.post("/photos/api/people/clusters/1", json={"name": "Alex"}).json()["id"]
    with connect("api", library[0]) as db:
        assert db.execute("SELECT count(*) FROM face_labels WHERE verified=1").fetchone()[0] == 2
        assert not db.execute("SELECT 1 FROM face_batch_label_events").fetchone()
    assert client.put("/photos/api/settings", json={"values": {"feedback.face_v1": True}}).status_code == 200
    b = client.post("/photos/api/people/split", json={"face_ids": [1, 3], "name": "Blair"}).json()["id"]
    with connect("migrate", library[0]) as db:
        db.execute("INSERT INTO faces VALUES (7,3,.1,.1,.2,.2,.99,2,'test')")
    assert client.post(f"/photos/api/people/{a}/merge", json={"cluster_ids": [2]}).status_code == 200
    # Already-owned clusters and an individual picker save must not create another batch receipt.
    assert client.post(f"/photos/api/people/{a}/merge", json={"cluster_ids": [2]}).status_code == 200
    assert client.patch("/photos/api/faces/1/label", json={"person_id": a, "picker_prior_person_id": b}).status_code == 200
    with connect("api", library[0]) as db:
        receipts = list(db.execute("SELECT batch_key,action,face_id,person_id FROM face_batch_label_events ORDER BY id"))
        assert len({row[0] for row in receipts}) == 2
        assert sorted(tuple(row)[1:] for row in receipts) == [
            ("merge_clusters", 7, a), ("select_faces", 1, b), ("select_faces", 3, b)]
        assert db.execute("SELECT person_id FROM face_labels WHERE face_id=1").fetchone()[0] == a
        assert db.execute("SELECT person_id FROM face_labels WHERE face_id=3").fetchone()[0] == b


def test_failed_batch_receipt_rolls_back_all_labels_and_group_mapping(client, library):
    with connect("migrate", library[0]) as db:
        db.execute("""CREATE TRIGGER test_fail_batch BEFORE INSERT ON face_batch_label_events
            WHEN NEW.face_id=2 BEGIN SELECT RAISE(ABORT,'test refusing receipt'); END""")
    response = client.post("/photos/api/people/clusters/1", json={"name": "Alex", "cluster_ids": [2]})
    assert response.status_code == 409
    with connect("api", library[0]) as db:
        for table in ("face_labels", "people", "cluster_person", "face_batch_label_events"):
            assert not db.execute(f"SELECT 1 FROM {table}").fetchone()


@pytest.mark.parametrize("route", ["name", "merge"])
def test_group_preview_requires_current_cover_and_binds_only_attested_members(client, library, route):
    endpoint = "/photos/api/people/clusters/1"
    body = {"name": "Alex", "cluster_ids": [2]}
    if route == "merge":
        person = client.post("/photos/api/people/clusters/2", json={"name": "Alex"}).json()["id"]
        endpoint, body = f"/photos/api/people/{person}/merge", {"cluster_ids": [1]}
    assert client.post(endpoint, json={**body, "preview_faces": {"1": 2}}).status_code == 409
    with connect("api", library[0]) as db:
        assert not db.execute("SELECT 1 FROM cluster_person WHERE cluster_id=1").fetchone()
    assert client.post(endpoint, json={**body, "preview_faces": {"1": 1}}).is_success
    with connect("api", library[0]) as db:
        assert [tuple(x) for x in db.execute("SELECT face_id,preview_confirmed FROM face_batch_label_events ORDER BY face_id")] == [
            (1, 1), (2, 0), (3, 0)]


def test_suggested_face_not_ordinary_cover_is_recorded_and_undo_preserves_receipt(client, library):
    person = client.post("/photos/api/people/clusters/2", json={"name": "Alex"}).json()["id"]
    endpoint = f"/photos/api/people/{person}/suggestions/1"
    assert client.post(endpoint, json={"decision": "yes", "preview_face_id": 3}).status_code == 409
    review = client.post(endpoint, json={"decision": "yes", "preview_face_id": 2}).json()
    assert client.post(endpoint + "/undo", json={"review_id": review["review_id"]}).is_success
    with connect("api", library[0]) as db:
        assert [tuple(x) for x in db.execute("""SELECT b.face_id,b.preview_confirmed,u.undone FROM face_batch_label_events b
            JOIN face_suggestion_undo u ON u.id=b.suggestion_review_id ORDER BY b.face_id""")] == [(1, 0, 1), (2, 1, 1)]


@pytest.mark.parametrize("invalid", [3, 999])
def test_bulk_name_clusters_rolls_back_on_invalid_or_unowned_group(client, library, invalid):
    response = client.post("/photos/api/people/clusters/1", json={"name": "Alex", "cluster_ids": [2, invalid]})
    assert response.status_code == 404
    assert {card["cluster_id"] for card in client.get("/photos/api/people").json()["items"]} == {1, 2}
    db = connect("migrate", library[0])
    assert db.execute("SELECT count(*) FROM people").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM cluster_person").fetchone()[0] == 0
    db.close()
    assert client.post("/photos/api/people/clusters/1", json={"name": "Alex", "cluster_ids": [2] * 100}).status_code == 422


def test_unknown_cluster_stays_out_of_people_filters_and_details(client, library):
    split = client.post("/photos/api/people/split", json={"face_ids": [1], "name": "Taylor"}).json()["id"]
    response = client.post("/photos/api/people/clusters/1/unknown")
    assert response.status_code == 200
    unknown = response.json()["id"]
    assert client.post("/photos/api/people/clusters/1/unknown").json()["id"] == unknown
    cards = client.get("/photos/api/people").json()["items"]
    assert {card["cluster_id"] for card in cards} == {None, 2}
    assert next(card for card in cards if card["person_id"] == split)["photo_count"] == 1
    assert client.get(f"/photos/api/photos?person_id={unknown}").json()["total"] == 0
    assert client.get("/photos/api/photos?cluster_id=1").json()["total"] == 0
    assert client.get("/photos/api/photos/2").json()["faces"] == []
    assert client.get("/photos/api/photos/1").json()["faces"][0]["person_id"] == split
    assert client.get("/photos/api/photos").json()["total"] == 3
    db = connect("migrate", library[0])
    db.execute("INSERT INTO faces VALUES (6,3,.1,.1,.3,.3,.99,1,'test')")
    db.close()
    assert all(face["id"] != 6 for face in client.get("/photos/api/photos/3").json()["faces"])
    assert all(card["person_id"] != unknown for card in client.get("/photos/api/people").json()["items"])
    assert client.post("/photos/api/people/clusters/3/unknown").status_code == 404
    assert client.post("/photos/api/people/clusters/999/unknown").status_code == 404


def test_unknown_person_excludes_merged_clusters_and_face_overrides(client, library):
    person = client.post("/photos/api/people/split", json={"face_ids": [1], "name": "Taylor"}).json()["id"]
    assert client.post(f"/photos/api/people/{person}/merge", json={"cluster_ids": [2]}).status_code == 200
    assert client.patch(f"/photos/api/people/{person}", json={"name": "Taylor", "hidden": True}).status_code == 200
    assert all(card["person_id"] != person for card in client.get("/photos/api/people").json()["items"])
    assert client.get(f"/photos/api/photos?person_id={person}").json()["total"] == 0
    assert client.get("/photos/api/photos?cluster_id=2").json()["total"] == 0
    for photo in (1, 3):
        assert client.get(f"/photos/api/photos/{photo}").json()["faces"] == []
    assert client.get("/photos/api/photos/2").json()["faces"][0]["unnamed_cluster_id"] == 1
    db = connect("migrate", library[0])
    other_person = db.execute("INSERT INTO people(owner_id,name,created_at) VALUES (2,'Private',?)", (utcnow(),)).lastrowid
    db.close()
    assert client.patch(f"/photos/api/people/{other_person}", json={"hidden": True}).status_code == 404
    assert client.patch(f"/photos/api/people/{person}", json={"name": "Taylor", "hidden": False}).status_code == 200
    assert client.get(f"/photos/api/photos?person_id={person}").json()["total"] == 2
    assert client.get("/photos/api/photos/1").json()["faces"][0]["person_id"] == person


def test_person_partial_updates_preserve_omitted_fields(client, library):
    person = client.post("/photos/api/people/split", json={"face_ids": [1], "name": "Taylor"}).json()["id"]
    db = connect("migrate", library[0])

    assert client.patch(f"/photos/api/people/{person}", json={"hidden": True}).status_code == 200
    assert tuple(db.execute("SELECT name,hidden FROM people WHERE id=?", (person,)).fetchone()) == ("Taylor", 1)
    assert client.patch(f"/photos/api/people/{person}", json={"name": "Alex"}).status_code == 200
    assert tuple(db.execute("SELECT name,hidden FROM people WHERE id=?", (person,)).fetchone()) == ("Alex", 1)
    assert client.patch(f"/photos/api/people/{person}", json={"hidden": False}).status_code == 200
    card = next(card for card in client.get("/photos/api/people").json()["items"] if card["person_id"] == person)
    assert card["name"] == "Alex"
    assert client.patch(f"/photos/api/people/{person}", json={"name": None}).status_code == 200
    assert tuple(db.execute("SELECT name,hidden FROM people WHERE id=?", (person,)).fetchone()) == (None, 0)
    assert client.patch(f"/photos/api/people/{person}", json={}).status_code == 422
    db.close()


def test_face_previews_identify_each_face_and_respect_ownership(client, library):
    db = connect("migrate", library[0])
    db.execute("UPDATE faces SET x=.1,y=.2,w=.2,h=.4 WHERE id=1")
    db.execute("INSERT INTO faces VALUES (6,1,.65,.2,.2,.4,.99,2,'test')")
    db.close()
    path = thumbnail_path(f"{1:064x}", 1600, library[1])
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (200, 100), "red")
    ImageDraw.Draw(image).rectangle((100, 0, 199, 99), fill="blue")
    image.save(path, "WEBP", lossless=True)

    first = client.get("/photos/media/face/1")
    second = client.get("/photos/media/face/6")
    assert first.status_code == second.status_code == 200
    assert first.headers["content-type"] == "image/webp"
    red = Image.open(io.BytesIO(first.content)).getpixel((20, 20))
    blue = Image.open(io.BytesIO(second.content)).getpixel((20, 20))
    assert red[0] > 200 and red[2] < 30
    assert blue[2] > 200 and blue[0] < 30
    assert client.get("/photos/media/face/4").status_code == 404
    pending = client.get("/photos/media/face/2")
    assert pending.headers["content-type"].startswith("image/svg+xml")
    assert pending.headers["cache-control"] == "no-store"
    card = next(card for card in client.get("/photos/api/people").json()["items"] if card["cluster_id"] == 2)
    assert (card["cover_face_id"], card["cover_photo_id"]) == (3, 3)


def test_media_missing_preview_purged_restore_and_no_unavailable_cache(client, library):
    canonical = client.get(f"/photos/media/thumb/{1:064x}/256")
    assert canonical.status_code == 200 and "immutable" in canonical.headers["cache-control"]
    missing = client.get(f"/photos/media/thumb/{1:064x}/1600")
    assert missing.headers["cache-control"] == "no-store"
    original = client.get(f"/photos/media/original/{1:064x}")
    assert original.headers["cache-control"] == "private, no-cache"
    revalidated = client.get(f"/photos/media/original/{1:064x}", headers={"If-None-Match": original.headers["etag"]})
    assert revalidated.status_code == 304 and not revalidated.content
    assert client.get("/photos/media/1/original", headers={"If-None-Match": '"original-other"'}).status_code == 200
    assert client.get(f"/photos/media/thumb/{5:064x}/256").status_code == 404
    assert client.get(f"/photos/media/original/{5:064x}").status_code == 404
    assert client.get("/photos/media/1/256").headers["content-type"] == "image/webp"
    assert client.get("/photos/media/1/original").headers["content-type"] == "image/jpeg"
    assert "immutable" not in client.get("/photos/media/1/original").headers["cache-control"]
    pending = client.get("/photos/media/1/1600")
    assert pending.headers["content-type"].startswith("image/svg+xml") and pending.headers["cache-control"] == "no-store"
    assert client.get("/photos/media/5/256").status_code == 404
    assert client.get("/photos/media/1/512").status_code == 422
    db = connect("migrate", library[0])
    db.execute("UPDATE photos SET original_state='purged' WHERE id=4")
    response = client.get("/photos/media/4/original")
    assert response.status_code == 410 and response.headers["cache-control"] == "no-store"
    # A copy cached before the purge must not be revalidated as still available.
    assert client.get(f"/photos/media/original/{4:064x}", headers={"If-None-Match": f'"original-{4:064x}"'}).status_code == 410
    assert client.post("/photos/api/photos/4/restore").json() == {"status": "restore_pending"}
    photo = client.get("/photos/api/photos/4").json()
    assert photo["decision"] == "keep" and photo["original_state"] == "purged"
    assert client.get("/photos/api/status").json()["counts"]["restore_pending"] == 1
    db.execute("UPDATE photos SET original_state='unrecoverable' WHERE id=4")
    assert client.post("/photos/api/photos/4/restore").status_code == 409
    # Corrupted stored hashes cannot become filesystem traversal paths.
    db.execute("UPDATE photos SET sha256='../../outside' WHERE id=1")
    assert client.get("/photos/media/1/original").status_code == 404
    db.close()


def test_sync_proxy_source_state_settings_and_status(client):
    assert client.post("/photos/api/auth/device-code").json()["user_code"] == "TEST-CODE"
    assert client.post("/photos/api/sync").status_code == 202
    assert client.get("/photos/api/folders?parent=parent1").json()["parent"] == "parent1"
    assert client.get("/photos/api/folders?shared=true&parent=x").json()["params"] == {"shared": "true"}
    assert client.get("/photos/api/folders?parent=p&drive_id=d&parent_path=/Shared with me/F").json()["params"] == {
        "parent": "p", "drive_id": "d", "parent_path": "/Shared with me/F"}
    shared = client.get("/photos/api/shared-folder", params={"url": "https://1drv.ms/f/x"}).json()
    assert shared["path"] == "/internal/shared-folder" and shared["params"] == {"url": "https://1drv.ms/f/x"}
    source = {"drive_id": "drive1", "folder_item_id": "folder1", "path": "/Pictures"}
    result = client.post("/photos/api/sources", json=source)
    assert result.status_code == 201
    source_id = result.json()["id"]
    assert client.post("/photos/api/sources", json=source).status_code == 409
    assert client.get("/photos/api/sources").json()["items"][0]["phase"] is None
    assert client.patch(f"/photos/api/sources/{source_id}", json={"enabled": False}).status_code == 200
    assert client.patch("/photos/api/sources/10", json={"enabled": False}).status_code == 404
    assert client.put("/photos/api/settings", json={"values": {"junk.triage_threshold": 0.99}}).status_code == 422
    assert client.put("/photos/api/settings", json={"values": {"unknown": True}}).status_code == 422
    assert client.put("/photos/api/settings", json={"values": {"limits.download_concurrency": 1.5}}).status_code == 422
    assert client.put("/photos/api/settings", json={"values": {"limits.full_speed_hours": "night"}}).status_code == 422
    updated = client.put("/photos/api/settings", json={"values": {"junk.auto_threshold": 0.98, "limits.full_speed_hours": [22, 6]}})
    assert updated.status_code == 200
    assert client.get("/photos/api/settings").json()["values"]["junk.auto_threshold"] == 0.98
    status = client.get("/photos/api/status").json()
    assert status["counts"]["total"] == 4 and len(status["queue"]) == 8
    assert status["auth"]["state"] == "signed_out"
    assert all(s["owner_id"] == 1 for s in status["sources"])


def test_semantic_search_injected_and_missing_model_is_explicit(client, library):
    result = client.get("/photos/api/search?q=a%20sunny%20day").json()
    assert {p["id"] for p in result["items"]} == {1, 2, 3}
    assert client.get("/photos/api/search?q=%20").status_code == 422

    def missing(text):
        raise ModelUnavailable("Install local SigLIP weights")

    app = create_app(db_path=library[0], store_root=library[1], text_encoder=missing)
    with TestClient(app) as unavailable:
        result = unavailable.get("/photos/api/search?q=flowers")
        assert result.status_code == 503
        assert "SigLIP" in result.json()["detail"]
        assert result.headers["cache-control"] == "no-store"


def test_startup_prewarms_text_encoder_without_blocking_readiness(library, monkeypatch):
    import threading

    release = threading.Event()
    warmed = threading.Event()

    class SlowEncoder:
        def warm(self):
            release.wait(5)
            warmed.set()

        def __call__(self, text):
            return [1.0] + [0.0] * 767

    def app_with(encoder):
        app = create_app(db_path=library[0], store_root=library[1], text_encoder=encoder)
        app.state.text_prewarm_delay = 0
        return app

    with TestClient(app_with(SlowEncoder())) as client:
        assert client.get("/photos/api/ready").json() == {"status": "ok"}
        assert not warmed.is_set()
        release.set()
        assert warmed.wait(5)

    class MissingModel(SlowEncoder):
        def warm(self):
            warmed.set()
            raise ModelUnavailable("Install local SigLIP weights")

    warmed.clear()
    with TestClient(app_with(MissingModel())) as client:
        assert warmed.wait(5)
        assert client.get("/photos/api/ready").json() == {"status": "ok"}

    warmed.clear()
    monkeypatch.setenv("PHOTOHOST_TEXT_PREWARM", "0")
    with TestClient(app_with(MissingModel())) as client:
        assert client.get("/photos/api/ready").json() == {"status": "ok"}
    assert not warmed.is_set()


def test_text_encoder_warm_checks_files_first_and_skips_a_loaded_model(tmp_path, monkeypatch):
    from api.search import TextEncoder

    monkeypatch.setenv("PHOTOHOST_ROOT", str(tmp_path))
    encoder = TextEncoder()
    with pytest.raises(ModelUnavailable, match="not installed"):
        encoder.warm()
    (tmp_path / "models" / "siglip" / "tokenizer").mkdir(parents=True)
    checkpoint = tmp_path / "weights.safetensors"
    checkpoint.write_bytes(b"")
    monkeypatch.setenv("PHOTOHOST_SIGLIP_CHECKPOINT", str(checkpoint))

    class Loaded:
        def encode_text(self, *args, **kwargs):
            raise AssertionError("a search already loaded the model; warming must not encode again")

    encoder._model = Loaded()
    encoder.warm()


def test_search_person_mentions_intersect_before_limit_and_skip_model(client, library):
    alex = client.post("/photos/api/people/clusters/1", json={"name": "Alex Smith"}).json()["id"]
    taylor = client.post("/photos/api/people/clusters/2", json={"name": 'Taylor "TJ" Jones'}).json()["id"]
    db = connect("migrate", library[0])
    db.execute("INSERT INTO faces VALUES (5,2,0.1,0.1,0.3,0.3,0.99,2,'test')")
    db.execute("INSERT INTO people(id,owner_id,name,created_at) VALUES (99,2,'Private',?)", (utcnow(),))
    db.close()
    encoded = []
    client.app.state.text_encoder = lambda text: encoded.append(text) or [1.0] + [0.0] * 767
    mentions = '@Alex Smith @"Taylor \\"TJ\\" Jones"'
    response = client.get("/photos/api/search", params={"q": mentions, "limit": 1})
    assert response.status_code == 200
    assert [photo["id"] for photo in response.json()["items"]] == [2]
    assert encoded == []
    response = client.get("/photos/api/search", params={"q": f"beach {mentions} sunset", "limit": 1})
    assert [photo["id"] for photo in response.json()["items"]] == [2]
    assert encoded == ["beach sunset"]
    for query in ('@Nobody', '@Private', '@', '@"Alex Smith', '@"Alex Smith"beach'):
        assert client.get("/photos/api/search", params={"q": query}).status_code == 422
    client.patch(f"/photos/api/people/{taylor}", json={"hidden": True})
    assert client.get("/photos/api/search", params={"q": mentions}).status_code == 422
    db = connect("migrate", library[0])
    db.execute("INSERT INTO people(owner_id,name,created_at) VALUES (1,'Alex Smith',?)", (utcnow(),))
    db.close()
    assert client.get("/photos/api/search", params={"q": '@"Alex Smith"'}).status_code == 422
    assert client.get(f"/photos/api/photos?person_id={alex}").json()["total"] == 2
    # A shared name cannot be mentioned, so People searches that person by id: the same
    # search response, title and sort choices as a mention search.
    by_id = client.get("/photos/api/search", params={"person_id": alex}).json()
    assert by_id["total"] == 2 and (by_id["text"], by_id["people"]) == ("", [{"id": alex, "name": "Alex Smith"}])
    assert (by_id["sort"], by_id["sorts"]) == ("date", PHOTO_SORTS)
    recent = client.get("/photos/api/search", params={"person_id": alex, "sort": "recently_labeled"}).json()
    assert recent["sort"] == "recently_labeled" and recent["total"] == 2
    assert client.get("/photos/api/search", params={"person_id": 99}).status_code == 404
    assert client.get("/photos/api/search", params={"q": " ", "month": "2024-07"}).status_code == 422
    assert encoded == ["beach sunset"]


def test_person_only_search_includes_photos_without_embeddings(client, library):
    client.post("/photos/api/people/clusters/1", json={"name": "Alex"})
    taylor = client.post("/photos/api/people/clusters/2", json={"name": "Alex Smith"}).json()["id"]
    db = connect("migrate", library[0])
    db.execute("DELETE FROM vec_photos WHERE photo_id=3")
    db.close()

    def missing(text):
        raise ModelUnavailable("No text model")

    client.app.state.text_encoder = missing
    assert [p["id"] for p in client.get("/photos/api/search", params={"q": "@Alex Smith"}).json()["items"]] == [3]
    result = client.get("/photos/api/search", params={"q": '@"Alex" @Alex', "limit": 1, "offset": 1}).json()
    assert result["total"] == 2
    assert [p["id"] for p in result["items"]] == [2]
    assert client.post("/photos/api/photos/1/people", json={"person_id": taylor}).status_code == 201
    result = client.get("/photos/api/search", params={"q": '@Alex @"Alex Smith"'}).json()
    assert [p["id"] for p in result["items"]] == [1]
    assert client.get("/photos/api/search", params={"q": "@Alex beach"}).status_code == 503


def test_search_composes_filters_before_count_and_pagination(client, library):
    alex = client.post("/photos/api/people/clusters/1", json={"name": "Alex"}).json()["id"]
    taylor = client.post("/photos/api/people/clusters/2", json={"name": "Taylor"}).json()["id"]
    assert client.post("/photos/api/photos/1/people", json={"person_id": taylor}).status_code == 201
    assert client.post("/photos/api/photos/2/people", json={"person_id": taylor}).status_code == 201
    album = client.post("/photos/api/albums", json={"name": "Selected"}).json()["id"]
    assert client.post(f"/photos/api/albums/{album}/photos", json={"photo_ids": [1, 2, 3]}).status_code == 200
    with connect("migrate", library[0]) as db:
        label = db.execute("SELECT id FROM labels ORDER BY id LIMIT 1").fetchone()[0]
        db.execute("INSERT INTO photo_labels VALUES (?,?,0.9)", (2, label))

    filters = [
        ("person_ids", taylor), ("album_id", album), ("label_id", label),
        ("country", "France"), ("region", "Île-de-France"), ("city", "Paris"),
        ("exact_place", "true"), ("start_date", "2024-07-01"), ("end_date", "2024-08-31"),
        ("original_state", "present"),
    ]
    for query in ("@Alex", "beach @Alex"):
        result = client.get("/photos/api/search", params=[("q", query), ("limit", 1), *filters])
        assert result.status_code == 200
        assert result.json()["total"] == 2
        first = result.json()["items"][0]["id"]
        second = client.get("/photos/api/search", params=[("q", query), ("limit", 1), ("offset", 1), *filters]).json()
        assert second["total"] == 2 and {first, second["items"][0]["id"]} == {1, 2}
        assert client.get("/photos/api/search", params=[("q", query), ("month", "2024-07"), *filters]).json()["total"] == 1
        assert client.get("/photos/api/search", params=[("q", query), ("visibility", "junk"), *filters]).json()["total"] == 0
        assert client.get("/photos/api/search", params=[("q", query), ("start_date", "2024-02-30")]).status_code == 422
        assert client.get("/photos/api/search", params=[("q", query), ("album_id", 99)]).status_code == 404

    with connect("migrate", library[0]) as db:
        db.execute("DELETE FROM vec_photos WHERE photo_id=2")
    assert client.get("/photos/api/search", params=[("q", "@Alex"), *filters]).json()["total"] == 2
    assert client.get("/photos/api/search", params=[("q", "beach @Alex"), *filters]).json()["total"] == 1
    assert client.get("/photos/api/search", params={"q": "beach", "limit": 1, "offset": 1}).json()["items"][0]["id"] == 3


def test_text_search_knn_pages_match_a_full_ordered_scan(client, library, monkeypatch):
    import api.app as app_module
    with connect("migrate", library[0]) as db:
        db.execute("WITH RECURSIVE n(i) AS (SELECT 100 UNION ALL SELECT i+1 FROM n WHERE i<159) "
                   "INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at,thumbs_ready_at,country) "
                   "SELECT i,1+(i%5=0),printf('%064x',i),'jpg',100,'2024-01-01T00:00:00Z',?,CASE WHEN i%2 THEN 'Peru' END FROM n",
                   (utcnow(),))
        db.execute("DELETE FROM vec_photos")
        for pid in [1, 2, 3, 4, 5, *range(100, 160)]:
            # Groups of three equal vectors put distance ties on page boundaries.
            angle = (pid // 3) / 40
            db.execute("INSERT INTO vec_photos VALUES (?,?)", (pid, struct.pack("<768f", 1.0, angle, *([0.0] * 766))))
        expected = {}
        for country in (None, "Peru"):
            where = "p.owner_id=1 AND p.visibility='active'" + (" AND p.country=?" if country else "")
            expected[country] = [r[0] for r in db.execute(
                "SELECT p.id FROM vec_photos v JOIN photos p ON p.id=v.photo_id WHERE " + where +
                " ORDER BY vec_distance_cosine(v.embedding,?),p.id", [*([country] if country else []),
                                                                       struct.pack("<768f", 1.0, *([0.0] * 767))])]
    assert len(expected[None]) == 51 and 5 not in expected[None]

    def pages(params, limit):
        seen = []
        for offset in range(0, 60, limit):
            result = client.get("/photos/api/search", params=[("q", "beach"), ("limit", limit), ("offset", offset), *params]).json()
            seen += [p["id"] for p in result["items"]]
        return result["total"], seen

    scans = []
    real_rows = app_module.rows
    monkeypatch.setattr(app_module, "rows", lambda db, sql, args=(): (scans.append(sql) if "vec_distance" in sql else None) or real_rows(db, sql, args))
    for cap in (4096, 7):
        monkeypatch.setattr(app_module, "VEC_KNN_MAX", cap)
        for limit in (1, 2, 4, 5, 7):
            assert pages([], limit) == (51, expected[None])
            assert pages([("country", "Peru")], limit) == (len(expected["Peru"]), expected["Peru"])
        # Full vector scans are only the fallback past the KNN cap.
        assert bool(scans) == (cap == 7)


def test_disconnect_info_uses_route_template_not_private_path(client, caplog):
    from fastapi import Request

    @client.app.get("/photos/api/test-disconnect/{private_id}")
    def interrupted(request: Request, private_id: str):
        request.state.client_gone = True
        raise sqlite3.OperationalError("interrupted")

    client.app.router.routes.insert(0, client.app.router.routes.pop())
    with caplog.at_level(logging.INFO, logger="api.app"):
        assert client.get("/photos/api/test-disconnect/private-identifier").status_code == 499
    messages = "\n".join(record.getMessage() for record in caplog.records if record.name == "api.app")
    assert "GET /photos/api/test-disconnect/{private_id}" in messages
    assert "private-identifier" not in messages


@pytest.mark.parametrize("message", ["chunks iter error", "could not open vectors blob for chunk 1"])
@pytest.mark.parametrize("reason", ["disconnect", "deadline", "none"])
def test_vec_interrupt_wrappers_require_a_recorded_cancellation(client, message, reason, caplog):
    from fastapi import Request
    from api.app import ReadBudget

    @client.app.get("/photos/api/test-vec-cancellation")
    def failed(request: Request):
        if reason == "disconnect":
            request.state.client_gone = True
        elif reason == "deadline":
            request.state.read_budget = ReadBudget(-1)
            assert request.state.read_budget()
        exc = sqlite3.OperationalError(message)
        exc.sqlite_errorcode = sqlite3.SQLITE_ERROR
        raise exc

    client.app.router.routes.insert(0, client.app.router.routes.pop())
    with caplog.at_level(logging.INFO, logger="api.app"):
        if reason == "none":
            with pytest.raises(sqlite3.OperationalError, match=message):
                client.get("/photos/api/test-vec-cancellation")
        else:
            response = client.get("/photos/api/test-vec-cancellation")
            assert response.status_code == (499 if reason == "disconnect" else 503)
            assert response.headers["cache-control"] == "no-store"
            assert f"SQLite vector read stopped after cancellation: {message}" in caplog.text
            if reason == "deadline":
                assert response.json()["detail"] == "Stopped after 30 s. Narrow the filters and retry."


def test_cancelled_request_does_not_hide_other_sqlite_errors(client):
    from fastapi import Request

    @client.app.get("/photos/api/test-unrelated-error")
    def failed(request: Request):
        request.state.client_gone = True
        exc = sqlite3.OperationalError("database is locked")
        exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise exc

    client.app.router.routes.insert(0, client.app.router.routes.pop())
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        client.get("/photos/api/test-unrelated-error")


def test_reads_past_the_query_budget_are_stopped(client, library):
    with connect("migrate", library[0]) as db:
        db.execute("WITH RECURSIVE n(i) AS (SELECT 100 UNION ALL SELECT i+1 FROM n WHERE i<5099) "
                   "INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at,thumbs_ready_at) "
                   "SELECT i,1,printf('%064x',i),'jpg',100,'2024-01-01T00:00:00Z',? FROM n", (utcnow(),))
    client.app.state.query_budget = 0
    stopped = client.get("/photos/api/photos")
    assert stopped.status_code == 503
    assert stopped.json()["detail"] == "Stopped after 0 s. Narrow the filters and retry."
    assert stopped.headers["cache-control"] == "no-store"
    assert client.get("/photos/api/health").status_code == 200
    client.app.state.query_budget = 30
    assert client.get("/photos/api/photos").json()["total"] > 5000

def test_proxy_errors_are_visible(library):
    transport = httpx.MockTransport(lambda request: httpx.Response(401, json={"detail": "Sign in first"}))
    app = create_app(db_path=library[0], store_root=library[1], sync_transport=transport)
    with TestClient(app) as client:
        result = client.get("/photos/api/folders")
        assert result.status_code == 401 and result.json()["detail"] == "Sign in first"


def test_label_mutations_validate_prompts_and_support_classify_invalidation(client, library):
    assert client.post("/photos/api/labels", json={"name": "Snow", "prompts": []}).status_code == 422
    assert client.post("/photos/api/labels", json={"name": "Snow", "prompts": ["   "]}).status_code == 422
    created = client.post("/photos/api/labels", json={
        "name": "Snow", "prompts": ["a photo of snow", "a snowy landscape"], "enabled": True,
    })
    assert created.status_code == 201
    label_id = created.json()["id"]
    assert client.post("/photos/api/labels", json={"name": "Snow", "prompts": ["a photo"]}).status_code == 409
    assert client.patch(f"/photos/api/labels/{label_id}", json={"enabled": None}).status_code == 422
    assert client.patch(f"/photos/api/labels/{label_id}", json={"enabled": False, "junk_reason": "test-reason"}).status_code == 200
    assert client.put(f"/photos/api/labels/{label_id}", json={"name": "Snowy days", "prompts": ["a winter holiday"]}).status_code == 200
    label = next(l for l in client.get("/photos/api/labels").json()["items"] if l["id"] == label_id)
    assert label == {"id": label_id, "name": "Snowy days", "prompts": ["a winter holiday"], "enabled": False, "junk_reason": "test-reason"}
    assert client.patch(f"/photos/api/labels/{label_id}", json={"junk_reason": None}).status_code == 200
    assert client.patch("/photos/api/labels/999999", json={"enabled": False}).status_code == 404
    assert all(c["id"] != label_id for c in client.get("/photos/api/categories").json()["items"])


def test_heartbeat_failure_is_logged_and_exposed(library, monkeypatch, caplog):
    import api.app as app_module
    original = app_module.connect
    first = True

    def failing_heartbeat(*args, **kwargs):
        nonlocal first
        if first:
            first = False
            raise RuntimeError("test heartbeat failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(app_module, "connect", failing_heartbeat)
    with TestClient(create_app(db_path=library[0], store_root=library[1])) as client:
        status = client.get("/photos/api/status").json()
        assert status["heartbeat_error"]["error"] == "test heartbeat failure"
    assert "API heartbeat failed" in caplog.text


def test_status_counts_obsolete_face_failures_as_pending(client, library):
    from contracts.stages import current_faces_stage_version

    current_version = current_faces_stage_version()
    db = connect("migrate", library[0])
    db.executemany(
        "INSERT INTO stage_runs(photo_id,stage,version,status,error,updated_at) VALUES (?,?,?,?,?,?)",
        [(1, "faces", FACE_VERSION, "failed", "Old model missing", utcnow()),
         (2, "faces", current_version, "failed", "Current face error", utcnow()),
         (3, "faces", current_version, "done", None, utcnow()),
         (4, "metadata", "metadata:1", "failed", "Metadata error", utcnow()),
         (5, "faces", current_version, "failed", "Private error", utcnow())],
    )
    db.close()
    status = client.get("/photos/api/status").json()
    faces = next(stage for stage in status["queue"] if stage["stage"] == "faces")
    assert (faces["done"], faces["failed"], faces["pending"]) == (1, 1, 2)
    assert {error["error"] for error in status["errors"]} == {"Current face error", "Metadata error"}


@pytest.mark.parametrize("changed", ["METADATA_VERSION", "THUMB_VERSION", "FACE_VERSION"])
def test_status_tracks_worker_face_version_after_dependency_change(client, library, monkeypatch, changed):
    import contracts.stages as stages
    from worker.pipeline import Worker

    db = connect("worker", library[0])
    try:
        worker = Worker(db=db, root=library[1], models=object())
        worker.refresh()
        old_version = worker.versions["faces"]
        monkeypatch.setattr(stages, changed, getattr(stages, changed) + ":changed")
        worker.refresh()
        new_version = worker.versions["faces"]
        assert new_version != old_version
        db.executemany(
            "INSERT INTO stage_runs(photo_id,stage,version,status,error,updated_at) VALUES (?,?,?,?,?,?)",
            [(1, "faces", old_version, "failed", "Obsolete", utcnow()),
             (2, "faces", new_version, "failed", "Current", utcnow()),
             (3, "faces", new_version, "done", None, utcnow()),
             (4, "faces", old_version, "done", None, utcnow())],
        )
        response = client.get("/photos/api/status")
        assert response.status_code == 200
        status = response.json()
        faces = next(stage for stage in status["queue"] if stage["stage"] == "faces")
        assert (faces["done"], faces["failed"], faces["pending"]) == (1, 1, 2)
        assert [error["error"] for error in status["errors"]] == ["Current"]
    finally:
        db.close()


def test_nightly_snapshot_is_consistent_idempotent_and_retained(library):
    database, root = library
    directory = root / "backups"
    directory.mkdir()
    for day in range(1, 10):
        (directory / f"photos-2020-01-{day:02d}.sqlite").write_bytes(b"old")
    state = nightly_backup(database, root)
    assert state["state"] == "ok" and state["retained"] == 7
    snapshot = directory / state["file"]
    timestamp = snapshot.stat().st_mtime_ns
    assert len(list(directory.glob("photos-*.sqlite"))) == 7
    assert nightly_backup(database, root)["file"] == state["file"]
    assert snapshot.stat().st_mtime_ns == timestamp
    db = sqlite3.connect(snapshot)
    assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert db.execute("SELECT count(*) FROM photos").fetchone()[0] == 5
    db.close()


def test_backup_retention_preserves_nonfiles_and_symlinks(library, caplog):
    database, root = library
    directory = root / "backups"
    directory.mkdir()
    malformed = directory / "photos-1999-01-01.sqlite"
    malformed.mkdir()
    outside = root / "untouched.sqlite"
    outside.write_bytes(b"untouched")
    link = directory / "photos-2999-01-01.sqlite"
    link.symlink_to(outside)
    broken = directory / "photos-2999-01-02.sqlite"
    broken.symlink_to(root / "absent.sqlite")
    for day in range(1, 10):
        (directory / f"photos-2020-01-{day:02d}.sqlite").write_bytes(b"old")
    state = nightly_backup(database, root)
    assert state["state"] == "ok" and state["retained"] == 7
    regular = [p for p in directory.iterdir() if p.is_file() and not p.is_symlink()]
    assert len(regular) == 7 and directory / state["file"] in regular
    assert malformed.is_dir() and link.is_symlink() and broken.is_symlink()
    assert outside.read_bytes() == b"untouched"
    assert "Ignoring 3 non-regular backup entries during retention" in caplog.text
    assert nightly_backup(database, root)["retained"] == 7
    (directory / state["file"]).unlink()
    (directory / state["file"]).symlink_to(outside)
    with pytest.raises(ValueError, match="Backup destination must not be a symbolic link"):
        nightly_backup(database, root)
    assert outside.read_bytes() == b"untouched"


def test_openapi_snapshot_and_subpath_spa(client, tmp_path):
    expected = json.loads((Path(__file__).parents[1] / "openapi.json").read_text())
    assert client.app.openapi() == expected
    for path in ("/photos/api/openapi.json", "/photos/api/docs", "/photos/api/redoc"):
        assert client.get(path).status_code == 404
    content = expected["paths"]["/photos/media/face/{face_id}"]["get"]["responses"]["200"]["content"]
    assert set(content) == {"image/webp", "image/svg+xml"}
    dist = tmp_path / "frontend"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>Real app shell</html>")
    (dist / "assets" / "app.js").write_text("console.log('app')")
    app = create_app(frontend=dist)
    # This static-only client deliberately does not run a DB-dependent lifespan.
    client = TestClient(app)
    assert client.get("/photos/").text == "<html>Real app shell</html>"
    assert client.get("/photos/albums/1").text == "<html>Real app shell</html>"
    assert client.get("/photos/assets/app.js").headers["Cache-Control"] == "public, max-age=31536000, immutable"
    assert "immutable" not in client.get("/photos/assets/missing.js").headers.get("Cache-Control", "")
    assert client.get("/photos/").headers["Cache-Control"] == "no-store"
    assert client.get("/photos/api/not-real").status_code == 404
    # API responses identify the served frontend build so open tabs can detect a deploy.
    first = client.get("/photos/api/not-real").headers["X-PhotoHost-Build"]
    assert "X-PhotoHost-Build" not in client.get("/photos/").headers
    (dist / "index.html").write_text("<html>Next app shell</html>")
    os.utime(dist / "index.html", ns=(1, 1))
    assert client.get("/photos/api/not-real").headers["X-PhotoHost-Build"] != first


def test_host_allowlist_blocks_dns_rebinding(library):
    app = create_app(db_path=library[0], store_root=library[1], allowed_hosts={"localhost", "::1", "192.0.2.22"})
    with TestClient(app, base_url="http://localhost") as client:
        assert client.get("/photos/api/health").status_code == 200
        for host in ("localhost:80", "[::1]:8080", "192.0.2.22"):
            assert client.get("/photos/api/health", headers={"host": host}).status_code == 200
        for host in ("evil.example", "evil.example:80", "localhost.evil.example", "[::2]", ""):
            response = client.get("/photos/api/photos", headers={"host": host})
            assert response.status_code == 421 and "items" not in response.text


def test_cross_origin_writes_are_refused(library):
    app = create_app(db_path=library[0], store_root=library[1], allowed_hosts={"localhost", "192.0.2.22"})
    body = {"values": {"sync.poll_minutes": 30}}
    with TestClient(app, base_url="http://localhost") as client:
        for headers in ({}, {"origin": "http://localhost:8080", "sec-fetch-site": "same-origin"},
                        {"host": "192.0.2.22", "origin": "http://192.0.2.22:8080"}, {"sec-fetch-site": "none"}):
            assert client.put("/photos/api/settings", json=body, headers=headers).status_code == 200
        for headers in ({"origin": "http://evil.example"}, {"origin": "null"},
                        {"origin": "http://localhost", "sec-fetch-site": "cross-site"},
                        {"sec-fetch-site": "same-site"}, {"host": "192.0.2.22", "origin": "http://localhost"}):
            assert client.put("/photos/api/settings", json=body, headers=headers).status_code == 403
            assert client.post("/photos/api/auth/device-code", headers=headers).status_code == 403
        assert client.get("/photos/api/health", headers={"origin": "http://evil.example"}).status_code == 200


def test_client_id_is_locked_while_signed_in(client):
    first, second = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
    assert client.put("/photos/api/settings", json={"values": {"onedrive.client_id": first}}).status_code == 200
    assert client.get("/photos/api/settings").json()["client_id_locked"] is False
    db = connect("sync", client.app.state.db_path)
    with transaction(db):
        db.execute("INSERT INTO auth_state(owner_id,state) VALUES(1,'signed_in')")
    db.close()
    assert client.get("/photos/api/settings").json()["client_id_locked"] is True
    assert client.put("/photos/api/settings", json={"values": {"onedrive.client_id": second}}).status_code == 409
    unchanged = {"onedrive.client_id": first, "sync.poll_minutes": 30}
    assert client.put("/photos/api/settings", json={"values": unchanged}).status_code == 200