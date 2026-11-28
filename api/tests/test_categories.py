import json
import sqlite3

import pytest

from contracts import connect, utcnow
from api.tests.test_http import client, library  # noqa: F401


def test_category_reviews_override_predictions_and_keep_history(client, library):
    db = connect("migrate", library[0])
    label = db.execute("SELECT l.* FROM labels l JOIN photo_labels pl ON pl.label_id=l.id "
                       "WHERE pl.photo_id=1").fetchone()
    prediction = db.execute(
        "INSERT INTO photo_label_predictions"
        "(photo_id,label_id,score,model_version,label_name,prompts,predicted_at) VALUES (1,?,.9,'model:v1',?,?,?)",
        (label["id"], label["name"], label["prompts"], utcnow())).lastrowid
    url = "/photos/api/photos/1/categories"
    assert client.post(url, json={"name": label["name"], "decision": "removed"}).status_code == 200
    assert client.get(f"/photos/api/photos?label_id={label['id']}").json()["total"] == 0
    # A worker rerun can change its score, but never undo the human negative.
    db.execute("UPDATE photo_labels SET score=.99 WHERE photo_id=1")
    category = client.get("/photos/api/photos/1").json()["labels"][0]
    assert category["included"] == 0 and category["decision"] == "removed"
    record = dict(db.execute("SELECT * FROM v_category_training WHERE photo_id=1").fetchone())
    assert record["target"] == 0 and record["observed_score"] == .9
    assert record["prediction_id"] == prediction and record["model_version"] == "model:v1"
    assert record["prediction_prompts"] == label["prompts"]
    assert client.post(url, json={"name": label["name"], "decision": "added"}).status_code == 200
    assert client.get(f"/photos/api/photos?label_id={label['id']}").json()["total"] == 1
    assert db.execute("SELECT count(*) FROM photo_label_reviews").fetchone()[0] == 2
    assert db.execute("SELECT target FROM v_category_training").fetchone()[0] == 1
    for sql in ("UPDATE photo_label_reviews SET decision='removed'",
                "DELETE FROM photo_label_reviews", "DELETE FROM photo_label_predictions"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute(sql)
    db.close()


def test_create_category_on_photo_and_legacy_prediction_provenance(client, library):
    url = "/photos/api/photos/1/categories"
    response = client.post(url, json={"name": "  Snowy mountains  ", "decision": "added"})
    assert response.status_code == 200
    label_id = response.json()["id"]
    assert client.post(url, json={"name": "snowy MOUNTAINS", "decision": "added"}).json()["id"] == label_id
    db = connect("migrate", library[0])
    label = db.execute("SELECT * FROM labels WHERE id=?", (label_id,)).fetchone()
    assert json.loads(label["prompts"]) == ["a photo of Snowy mountains"]
    assert label["enabled"] == 1
    assert client.get(f"/photos/api/photos?label_id={label_id}").json()["total"] == 1
    card = next(row for row in client.get("/photos/api/categories").json()["items"] if row["id"] == label_id)
    assert card["photo_count"] == 1
    record = db.execute("SELECT * FROM v_category_training WHERE label_id=?", (label_id,)).fetchone()
    assert record["target"] == 1 and record["model_version"] is None and record["observed_score"] is None
    legacy = db.execute("SELECT l.name FROM labels l JOIN photo_labels pl ON pl.label_id=l.id "
                        "WHERE pl.photo_id=1").fetchone()[0]
    client.post(url, json={"name": legacy, "decision": "added"})
    record = db.execute("SELECT * FROM v_category_training WHERE label_name=?", (legacy,)).fetchone()
    assert record["model_version"] is None and record["observed_score"] == .9
    db.close()


def test_category_review_validation_and_ownership(client, library):
    payload = {"name": "Private category", "decision": "added"}
    assert client.post("/photos/api/photos/5/categories", json=payload).status_code == 404
    assert client.post("/photos/api/photos/999/categories", json=payload).status_code == 404
    assert client.post("/photos/api/photos/1/categories", json={**payload, "name": " "}).status_code == 422
    assert client.post("/photos/api/photos/1/categories", json={**payload, "decision": "removed"}).status_code == 404
    db = connect("migrate", library[0])
    assert db.execute("SELECT count(*) FROM labels WHERE name='Private category'").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM photo_label_reviews").fetchone()[0] == 0
    db.close()
