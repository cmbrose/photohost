import itertools
from datetime import date

import httpx
import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from api.memories import allocate, anniversary, anniversary_years, choose, spread
from contracts import connect, utcnow
from contracts.migrate import migrate

API = "/photos/api/memories"
TODAY = "2026-06-04"


class Handle:
    def __init__(self, execute, helpers):
        self.execute, self.helpers = execute, helpers


@pytest.fixture
def library(tmp_path):
    database = tmp_path / "photos.sqlite"
    migrate(database)
    db = connect("migrate", database)
    db.execute("INSERT INTO users VALUES (2,'Other owner',?)", (utcnow(),))
    ids = itertools.count(1)

    def photo(taken, owner=1, ready=True, junk=False, city=None):
        pid = next(ids)
        db.execute("INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at,width,height,taken_at_local,thumbs_ready_at,decision,city,country) "
                   "VALUES (?,?,?,'jpg',100,'2026-05-01T00:00:00Z',640,480,?,?,?,?,?)",
                   (pid, owner, f"{pid:064x}", taken, utcnow() if ready else None, "junk" if junk else None, city, "France" if city else None))
        return pid

    def person(name, owner=1, hidden=0):
        return db.execute("INSERT INTO people(owner_id,name,hidden,created_at) VALUES (?,?,?,?)", (owner, name, hidden, utcnow())).lastrowid

    def tag(pid, *people):
        for who in people:
            db.execute("INSERT INTO photo_people VALUES (?,?,?)", (pid, who, utcnow()))

    yield database, tmp_path, Handle(db.execute, dict(photo=photo, person=person, tag=tag))
    db.close()


@pytest.fixture
def client(library):
    database, root, _ = library
    app = create_app(db_path=database, store_root=root, sync_transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
                     text_encoder=lambda q: [1.0] + [0.0] * 767)
    with TestClient(app) as client:
        yield client


def get(client, **params):
    return client.get(API, params={"date": TODAY, **params})


def ids(body):
    return [item["id"] for group in body["groups"] for item in group["items"]]


def test_spread_and_allocate_are_even_and_bounded():
    assert spread([1, 2, 3], 5) == [1, 2, 3]
    assert spread(list(range(10)), 2) == [2, 7]
    assert spread(list(range(100)), 1) == [50]
    assert allocate({"a": 1, "b": 50, "c": 50}, 10) == {"a": 1, "b": 4, "c": 5}
    assert allocate({"a": 3, "b": 3}, 10) == {"a": 3, "b": 3}
    assert allocate({"a": 0, "b": 5}, 3) == {"b": 3}
    quotas = allocate({str(i): 5 for i in range(30)}, 10)
    assert len(quotas) == 10 and set(quotas.values()) == {1}
    for sizes, limit in [({"a": 7, "b": 2, "c": 90}, 20), ({"a": 1, "b": 1}, 1)]:
        assert sum(allocate(sizes, limit).values()) <= limit


def test_choose_prefers_heavier_photos_then_spreads_by_date():
    rows = [(1, "2020-01-01", 1), (2, "2020-02-01", 2), (3, "2020-03-01", 1), (4, "2020-04-01", 2), (5, "2020-05-01", 1)]
    assert [row[0] for row in choose(rows, 2)] == [2, 4]
    assert [row[0] for row in choose(rows, 3)] == [2, 3, 4]
    assert choose(rows, 9) == rows


def test_anniversaries_handle_leap_day_and_new_year():
    assert anniversary(date(2024, 2, 29), 2023) == date(2023, 2, 28)
    assert anniversary(date(2024, 2, 29), 2020) == date(2020, 2, 29)
    assert anniversary_years([2019, 2022], date(2026, 6, 4), 3) == [2019, 2022]
    assert anniversary_years([2019], date(2026, 1, 2), 3) == [2018, 2019, 2020]
    assert anniversary_years([2025, 2026, 1850], date(2026, 12, 30), 3) == [2024, 2025]


def test_options_list_only_dated_ready_years_for_this_owner(client, library):
    _, _, db = library
    make = db.helpers["photo"]
    for taken in ["2024-03-01T10:00:00", "2024-04-01T10:00:00", "2022-01-01T10:00:00", "2026-02-01T10:00:00"]:
        make(taken)
    make(None)
    make("2019-01-01T00:00:00", ready=False)
    make("2018-01-01T00:00:00", junk=True)
    make("2017-01-01T00:00:00", owner=2)
    make("0001-01-01T00:00:00")
    make("2031-05-05T00:00:00")
    body = client.get(API + "/options", params={"date": TODAY}).json()
    assert body["years"] == [{"year": 2026, "count": 1}, {"year": 2024, "count": 2}, {"year": 2022, "count": 1}]
    assert body["default_year"] == 2024
    assert body["max_people"] == 8 and body["default_limit"] == 60
    assert client.get(API + "/options", params={"date": "2026-02-30"}).status_code == 422
    assert client.get(API + "/options", params={"date": "June 4"}).status_code == 422


def test_person_years_groups_by_year_and_ignores_other_photos(client, library):
    _, _, db = library
    make, person, tag = (db.helpers[name] for name in ("photo", "person", "tag"))
    alex, other = person("Alex"), person("Sam")
    wanted = [make("2019-05-01T10:00:00"), make("2019-06-01T10:00:00"), make("2021-01-01T10:00:00")]
    for pid in wanted:
        tag(pid, alex)
    tag(make("2020-01-01T10:00:00"), other)
    tag(make("2020-02-01T10:00:00", ready=False), alex)
    tag(make(None), alex)
    tag(make("2022-02-01T10:00:00", junk=True), alex)
    body = get(client, mode="person_years", person_id=alex).json()
    assert body["title"] == "Alex through the years" and body["group_by"] == "year"
    assert [(g["key"], g["label"], g["total"], g["shown"]) for g in body["groups"]] == [("2019", "2019", 2, 2), ("2021", "2021", 1, 1)]
    assert ids(body) == wanted and body["total_matches"] == 3 and body["shown"] == 3 and body["truncated"] is False
    assert body["groups"][0]["items"][0]["thumbnail_url"].endswith("/256")
    assert "evenly" in body["note"] and body["note"].endswith("Up to 60 photos, oldest first.")


def test_person_years_limit_shares_slots_between_years(client, library):
    _, _, db = library
    make, person, tag = (db.helpers[name] for name in ("photo", "person", "tag"))
    sam = person("Sam")
    for year, count in [(2018, 1), (2019, 30), (2020, 30)]:
        for n in range(count):
            tag(make(f"{year}-{1 + n % 12:02d}-{1 + n // 12:02d}T09:00:00"), sam)
    body = get(client, mode="person_years", person_id=sam, limit=10).json()
    assert [(g["key"], g["shown"]) for g in body["groups"]] == [("2018", 1), ("2019", 4), ("2020", 5)]
    assert body["shown"] == 10 and body["total_matches"] == 61 and body["truncated"] is True
    stamps = [item["sort_at"] for g in body["groups"] for item in g["items"]]
    assert stamps == sorted(stamps)
    assert get(client, mode="person_years", person_id=sam, limit=10).json() == body


@pytest.mark.parametrize("params,status", [
    ({"mode": "person_years"}, 422),
    ({"mode": "family"}, 422),
    ({"mode": "nonsense"}, 422),
    ({"mode": "person_years", "person_id": 9999}, 404),
    ({"mode": "on_this_day", "window_days": 8}, 422),
    ({"mode": "on_this_day", "limit": 0}, 422),
    ({"mode": "on_this_day", "limit": 201}, 422),
    ({"mode": "year_recap", "year": 1500}, 422),
    ({"mode": "on_this_day", "date": "2026-13-01"}, 422),
    ({"mode": "family", "person_ids": list(range(1, 10))}, 422),
])
def test_invalid_requests_are_refused(client, params, status):
    assert get(client, **params).status_code == status


def test_people_must_be_owned_and_visible(client, library):
    _, _, db = library
    person = db.helpers["person"]
    foreign, hidden, unnamed = person("Private", owner=2), person("Hidden", hidden=1), person(None)
    assert get(client, mode="person_years", person_id=foreign).status_code == 404
    assert get(client, mode="person_years", person_id=hidden).status_code == 422
    assert get(client, mode="family", person_ids=[unnamed, foreign]).status_code == 404
    body = get(client, mode="person_years", person_id=unnamed).json()
    assert body["title"] == "Unnamed person through the years" and body["groups"] == []


def test_on_this_day_uses_earlier_years_and_a_window(client, library):
    _, _, db = library
    make = db.helpers["photo"]
    exact, near, far = make("2019-06-04T08:00:00"), make("2019-06-06T08:00:00"), make("2019-06-11T08:00:00")
    older, this_year = make("2015-06-02T08:00:00", city="Paris"), make("2026-06-04T08:00:00")
    make("2018-06-04T08:00:00", owner=2)
    make(None)
    body = get(client, mode="on_this_day", window_days=3).json()
    assert body["title"] == "On this day: June 4" and body["date"] == TODAY and body["window_days"] == 3
    assert [(g["key"], g["label"], g["years_ago"]) for g in body["groups"]] == [
        ("2015", "2015 · 11 years ago", 11), ("2019", "2019 · 7 years ago", 7)]
    assert ids(body) == [older, exact, near] and this_year not in ids(body) and far not in ids(body)
    assert body["groups"][0]["items"][0]["city"] == "Paris"
    assert ids(get(client, mode="on_this_day", window_days=0).json()) == [exact]
    assert far in ids(get(client, mode="on_this_day", window_days=7).json())
    assert get(client, mode="on_this_day").json()["window_days"] == 3


def test_on_this_day_spans_new_year_and_leap_day(client, library):
    _, _, db = library
    make = db.helpers["photo"]
    before, after = make("2018-12-30T20:00:00"), make("2019-01-02T08:00:00")
    body = get(client, mode="on_this_day", date="2026-01-01", window_days=3).json()
    assert [(g["key"], g["years_ago"], [i["id"] for i in g["items"]]) for g in body["groups"]] == [("2019", 7, [before, after])]
    leap = make("2023-02-28T12:00:00")
    assert ids(get(client, mode="on_this_day", date="2024-02-29", window_days=0).json()) == [leap]


def test_year_recap_groups_by_month_and_defaults_to_last_complete_year(client, library):
    _, _, db = library
    make = db.helpers["photo"]
    jan, jul1, jul2 = make("2024-01-15T10:00:00"), make("2024-07-01T10:00:00"), make("2024-07-20T10:00:00")
    make("2023-12-31T23:00:00")
    make("2025-01-01T00:00:00")
    current = make("2026-03-03T10:00:00")
    body = get(client, mode="year_recap").json()
    assert body["year"] == 2025
    body = get(client, mode="year_recap", year=2024).json()
    assert body["title"] == "2024 in review" and body["group_by"] == "month" and body["year"] == 2024
    assert [(g["key"], g["label"]) for g in body["groups"]] == [("2024-01", "January"), ("2024-07", "July")]
    assert ids(body) == [jan, jul1, jul2]
    assert ids(get(client, mode="year_recap", year=2026).json()) == [current]
    assert get(client, mode="year_recap", year=2030).json()["groups"] == []


def test_year_recap_without_photos_is_an_empty_result(client):
    body = get(client, mode="year_recap").json()
    assert body["groups"] == [] and body["year"] is None and body["title"] == "Year in review" and body["truncated"] is False


def test_selections_stop_at_the_viewer_year_boundaries(client, library):
    _, _, db = library
    make = db.helpers["photo"]
    last_year, this_year = make("2025-12-30T12:00:00"), make("2026-01-02T12:00:00")
    make("2031-07-14T12:00:00")
    viewer = "2026-12-30"
    # A window around 2025-12-30 crosses into the viewer's own year, which "This day" excludes.
    body = get(client, mode="on_this_day", date=viewer, window_days=7).json()
    assert [(g["key"], [i["id"] for i in g["items"]]) for g in body["groups"]] == [("2025", [last_year])]
    # A future year is a clock error, even when asked for directly.
    assert get(client, mode="year_recap", date=viewer, year=2031).json()["groups"] == []
    assert ids(get(client, mode="year_recap", date=viewer, year=2026).json()) == [this_year]


def test_family_any_puts_photos_with_more_people_first_and_all_requires_everyone(client, library):
    _, _, db = library
    make, person, tag = (db.helpers[name] for name in ("photo", "person", "tag"))
    mum, dad, kid = person("Mum"), person("Dad"), person("Kid")
    solo_mum, solo_dad = make("2020-01-01T10:00:00"), make("2020-02-01T10:00:00")
    both_a, both_b = make("2020-03-01T10:00:00"), make("2020-04-01T10:00:00")
    everyone = make("2020-05-01T10:00:00")
    tag(solo_mum, mum), tag(solo_dad, dad), tag(both_a, mum, dad), tag(both_b, mum, dad), tag(everyone, mum, dad, kid)
    tag(make("2020-06-01T10:00:00"), kid)
    body = get(client, mode="family", person_ids=[mum, dad], match="any").json()
    assert body["title"] == "Mum and Dad" and body["total_matches"] == 5 and body["groups"][0]["total"] == 5
    both = get(client, mode="family", person_ids=[mum, dad], match="all").json()
    assert both["title"] == "Mum and Dad together" and ids(both) == [both_a, both_b, everyone]
    tight = get(client, mode="family", person_ids=[mum, dad], match="any", limit=3).json()
    assert ids(tight) == [both_a, both_b, everyone] and tight["truncated"] is True
    triple = get(client, mode="family", person_ids=[mum, dad, kid], match="all").json()
    assert triple["title"] == "Mum, Dad and Kid together" and ids(triple) == [everyone]
    alone = get(client, mode="family", person_ids=[mum, mum], match="all").json()
    assert alone["title"] == "Mum" and alone["total_matches"] == 4


def test_family_ignores_hidden_people_and_other_owners(client, library):
    _, _, db = library
    make, person, tag = (db.helpers[name] for name in ("photo", "person", "tag"))
    mum, hidden = person("Mum"), person("Hidden")
    shared = make("2020-01-01T10:00:00")
    tag(shared, mum)
    db.execute("UPDATE people SET hidden=1 WHERE id=?", (hidden,))
    assert get(client, mode="family", person_ids=[mum, hidden]).status_code == 422
    assert ids(get(client, mode="family", person_ids=[mum]).json()) == [shared]


def test_variety_preserves_scope_counts_family_priority_and_pins(client, library):
    _, _, db = library
    photo, person, tag = (db.helpers[key] for key in ("photo", "person", "tag"))
    people = [person("Alex"), person("Sam")]
    # First two differ in ten bits (including sign), third is eleven from either.
    burst = [photo(f"2025-06-04T10:0{i}:00") for i in range(5)]
    another_day = photo("2025-06-05T10:00:00")
    for pid, phash in zip([*burst, another_day], [0, -(1 << 63) + 511, 2047 << 16, None, None, 0]):
        db.execute("UPDATE photos SET phash=? WHERE id=?", (phash, pid))
        tag(pid, people[0])
    tag(burst[1], people[1])
    db.execute("UPDATE photos SET decision='keep' WHERE id=?", (burst[0],))
    db.execute("INSERT INTO dup_group_members VALUES (?,?,1)", (burst[0], burst[0]))
    def snapshot():
        return [[tuple(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY 1")]
                for table in ("photos", "dup_group_members", "junk_decision_log")]
    before = snapshot()
    params = dict(mode="family", person_ids=people, date=TODAY)
    body = get(client, **params).json()
    assert ids(body) == [*burst[1:], another_day] and body["total_matches"] == 6
    assert ids(get(client, **params, varied=False).json()) == [*burst, another_day]
    cards = client.get(API + "/suggestions", params={"date": TODAY}).json()["sections"][-1]["cards"]
    assert [p["id"] for p in cards[0]["previews"]] == spread(ids(body), 4)
    edit = lambda keep, exclude: client.post(API + "/replace", params=params, json={"keep_ids": keep, "exclude_ids": exclude}).json()
    assert ids(edit(burst[:1], [])) == [burst[0], *burst[2:], another_day]
    assert ids(edit(burst[:2], [])) == [*burst, another_day]
    assert ids(edit([], [burst[1]])) == [burst[0], *burst[2:], another_day]
    assert snapshot() == before


def test_album_save_is_atomic_ordered_and_safe_to_repeat(client, library):
    _, _, db = library
    photo = db.helpers["photo"]
    first, second, third = [photo(TODAY) for _ in range(3)]
    path = "/photos/api/albums/save-selection"
    def save(ids, **destination):
        return client.post(path, json={"photo_ids": ids, **destination})
    for bad in [9999, photo(TODAY, owner=2), photo(TODAY, junk=True), photo(TODAY, ready=False)]:
        assert save([second, bad], name="New album", create_if_missing=True).status_code == 409
    assert db.execute("SELECT COUNT(*) FROM albums").fetchone()[0] == 0
    first_save = save([second, first, second], name="  Summer  ", create_if_missing=True).json()
    album_id = first_save["id"]
    assert first_save == dict(id=album_id, name="Summer", added=2, already_present=0)
    assert save([second, first], name="Summer").json() == {**first_save, "added": 0, "already_present": 2}
    db.execute("INSERT INTO albums(owner_id,name,created_at) VALUES (2,'Summer','later')")
    assert save([third, second], name="Summer").json() == {**first_save, "added": 1, "already_present": 1}
    db.execute("INSERT INTO albums(owner_id,name,created_at) VALUES (1,'Summer','later')")
    assert save([third], name="Summer", create_if_missing=True).status_code == 409
    assert save([third], name="Stale name").status_code == 409
    assert [r[0] for r in db.execute("SELECT photo_id FROM album_photos WHERE album_id=? ORDER BY position", (album_id,))] == [second, first, third]


def test_suggestions_offer_bounded_ready_memories_in_every_mode(client, library):
    _, _, db = library
    make, person, tag = (db.helpers[name] for name in ("photo", "person", "tag"))
    people = [person(name) for name in ["Alex", "Sam", "Jo"]]
    for year in [2023, 2024, 2025]:
        for n in range(40):
            day = 1 + n % 7
            pid = make(f"{year}-06-{day:02d}T12:00:00")
            tag(pid, people[n % 3])
            if n % 4 == 0:
                tag(pid, people[(n + 1) % 3])
            if n == 0:
                db.execute("INSERT INTO faces VALUES (?,?,.1,.1,.2,.3,.99,NULL,'test')", (pid, pid))
                db.execute("INSERT INTO face_overrides VALUES (?,?)", (pid, people[0]))
    for who in [person("Hidden", hidden=1), person(None)]:
        tag(make("2025-06-04T12:00:00"), who)
    tag(make("2025-06-04T12:00:00", owner=2), person("Foreign", owner=2))
    tag(make(None), person("Undated"))
    tag(make("2031-06-04T12:00:00"), person("Future"))
    sections = client.get(API + "/suggestions", params={"date": TODAY}).json()["sections"]
    assert [section["mode"] for section in sections] == ["person_years", "on_this_day", "year_recap", "family"]
    for section in sections:
        assert len(section["cards"]) == 3
        for card in section["cards"]:
            assert 1 <= len(card["previews"]) <= 4
            memory = get(client, **card["params"]).json()
            assert card["total_matches"] == memory["total_matches"]
            assert [photo["id"] for photo in card["previews"]] == spread(ids(memory), 4)
    assert [card["params"]["person_id"] for card in sections[0]["cards"]] == people
    assert [card["params"]["year"] for card in sections[2]["cards"]] == [2025, 2024, 2023]
    assert all(len(card["params"]["person_ids"]) == 2 for card in sections[3]["cards"])
    db.execute("UPDATE people SET hidden=1 WHERE id=?", (people[0],))
    refreshed = client.get(API + "/suggestions", params={"date": TODAY}).json()["sections"]
    assert [card["params"]["person_id"] for card in refreshed[0]["cards"]] == people[1:]
    assert [card["params"]["person_ids"] for card in refreshed[3]["cards"]] == [people[1:]]
    assert client.get(API + "/suggestions", params={"date": "2026-02-30"}).status_code == 422


def test_suggestions_do_not_invent_photos_or_family_in_a_sparse_library(client, library):
    _, _, db = library
    make, person, tag = (db.helpers[name] for name in ("photo", "person", "tag"))
    assert all(not section["cards"] for section in client.get(API + "/suggestions").json()["sections"])
    alex = person("Alex")
    tag(make("2025-12-30T12:00:00"), alex)
    tag(make("2026-01-02T12:00:00"), alex)
    sections = client.get(API + "/suggestions", params={"date": "2026-12-30"}).json()["sections"]
    assert len(sections[0]["cards"]) == len(sections[2]["cards"]) == 1
    assert sections[3]["cards"] == []
    assert all(photo["sort_at"][:4] == "2025" for card in sections[1]["cards"] for photo in card["previews"])


@pytest.mark.parametrize("mode", ["person_years", "family", "year_recap", "on_this_day"])
def test_replacements_keep_others_and_never_repeat_exclusions_or_write_library(client, library, mode):
    _, _, db = library
    make, person, tag = (db.helpers[name] for name in ("photo", "person", "tag"))
    alex = person("Alex")
    for day in range(1, 8):
        tag(make(f"2025-06-{day:02d}T12:00:00"), alex)
    params = dict(mode=mode, date=TODAY, person_id=alex, person_ids=[alex], year=2025, limit=3, window_days=7)
    original_rows = [tuple(row) for row in db.execute("SELECT * FROM photos ORDER BY id")]
    current = ids(get(client, **params).json())
    excluded = []
    for _ in range(7):
        if not current:
            break
        removed, kept = current[:2], current[2:]
        excluded += removed
        response = client.post(API + "/replace", params=params, json={"keep_ids": kept, "exclude_ids": excluded})
        assert response.status_code == 200, response.text
        current = ids(response.json())
        assert set(kept) <= set(current)
        assert not set(excluded) & set(current)
        assert len(current) == len(set(current)) <= 3
    assert current == [] and len(excluded) == 7
    assert [tuple(row) for row in db.execute("SELECT * FROM photos ORDER BY id")] == original_rows
    assert ids(get(client, **params).json())  # Exclusions were not persisted to the library.


def test_replacement_validates_preserved_photos_against_current_scope(client, library):
    _, _, db = library
    make = db.helpers["photo"]
    good = make("2025-06-04T12:00:00")
    bad = [make("2025-06-04T12:00:00", owner=2), make("2025-06-04T12:00:00", junk=True),
           make("2024-06-04T12:00:00"), make("2025-06-04T12:00:00", ready=False)]
    params = dict(mode="year_recap", date=TODAY, year=2025)
    for pid in bad:
        assert client.post(API + "/replace", params=params, json={"keep_ids": [pid]}).status_code == 422
    assert client.post(API + "/replace", params=params, json={"keep_ids": [good], "exclude_ids": [good]}).status_code == 422
    assert client.post(API + "/replace", params=params, json={"exclude_ids": [good] * 2001}).status_code == 422
    assert client.post(API + "/replace", params=params, json={"keep_ids": [-1]}).status_code == 422
    db.execute("UPDATE photos SET decision='junk' WHERE id=?", (good,))
    assert client.post(API + "/replace", params=params, json={"keep_ids": [good]}).status_code == 422


def test_replacements_respect_everyone_filter_and_viewer_year(client, library):
    _, _, db = library
    make, person, tag = (db.helpers[name] for name in ("photo", "person", "tag"))
    alex, sam = person("Alex"), person("Sam")
    both, solo, future = [make(f"{year}-06-04T12:00:00") for year in [2025, 2025, 2031]]
    tag(both, alex, sam)
    tag(solo, alex)
    tag(future, alex, sam)
    params = dict(mode="family", date=TODAY, person_ids=[alex, sam], match="all")
    assert client.post(API + "/replace", params=params, json={"keep_ids": [solo]}).status_code == 422
    assert ids(client.post(API + "/replace", params=params, json={"exclude_ids": [both]}).json()) == []
    assert client.post(API + "/replace", params=params, json={"keep_ids": [future]}).status_code == 422
