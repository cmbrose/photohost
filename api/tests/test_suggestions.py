import json
import sqlite3
import uuid

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from api.app import create_app, current_user
from api.suggestion_agent import Dispatch, Publish, Receipt, begin, execute, finish, prepare_dispatch, publish, record_receipt, wake, wake_receipt
from api.suggestions import find, now_plus
from contracts import connect, utcnow
from contracts.migrate import migrate

BASE = "/photos/api/suggestions"
TOKEN = "fixture-router-token"


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "photos.sqlite"
    migrate(path)
    with connect("migrate", path) as db:
        db.execute("INSERT INTO users VALUES (2,'Other owner',?)", (utcnow(),))
    app = create_app(db_path=path, store_root=tmp_path, text_encoder=lambda _: [1.0] * 768)
    with TestClient(app) as client, connect("suggestion_agent", path) as agent:
        yield client, agent, path, tmp_path


def create(client, text="Make the app easier to use.", **kwargs):
    response = client.post(BASE, json={"text": text, "request_key": uuid.uuid4().hex, **kwargs})
    assert response.status_code == 201, response.text
    return response.json()


def update(agent, identifier, **kwargs):
    row = find(agent, 1, identifier)
    value = dict(token=TOKEN, suggestion_id=identifier, generation=row["generation"],
                 input_revision=row["owner_revision"], expected_version=row["work_version"] or 0,
                 request_key=uuid.uuid4().hex, assignment_key=row["assignment_key"] or uuid.uuid4().hex,
                 stage="working", owner_name="PhotoHost app optimization", request_kind="implementation",
                 text="Investigating this request.", next_action="The assigned owner will report the result.")
    value.update(kwargs)
    return publish(agent, 1, Publish(**value))


def action(client, detail, name, **kwargs):
    item = detail["suggestion"]
    return client.post(f"{BASE}/{item['id']}/actions", json={
        "action": name, "expected_revision": item["revision"], "request_key": uuid.uuid4().hex, **kwargs})


def test_submit_is_durable_owner_scoped_idempotent_and_gets_do_not_write(store):
    client, agent, path, _ = store
    payload = {"text": "  Original wording <script>do not execute</script>  ", "request_key": "same",
               "context_page": "people"}
    first = client.post(BASE, json=payload)
    assert first.status_code == 201
    result = first.json()
    identifier = result["suggestion"]["id"]
    assert result["suggestion"]["status"] == "received"
    assert result["events"][0]["body"] == payload["text"]
    assert result["events"][0]["metadata"] == {"source": "trusted_network"}
    assert result["router"] == {"state": "not_connected", "last_run_at": None}
    assert "owner_id" not in result["suggestion"]
    assert client.post(BASE, json=payload).json()["suggestion"]["id"] == identifier
    assert client.post(BASE, json={**payload, "text": "different"}).status_code == 409
    with connect("migrate", path) as db:
        before = db.total_changes
        count = db.execute("SELECT count(*) FROM suggestion_events").fetchone()[0]
        for _ in range(2):
            assert client.get(BASE).status_code == 200
            assert client.get(f"{BASE}/{identifier}").headers["cache-control"] == "no-store"
            assert client.get(BASE + "/attention").json()["revision"] == result["suggestion"]["revision"]
        assert db.total_changes == before
        assert db.execute("SELECT count(*) FROM suggestion_events").fetchone()[0] == count
    client.app.dependency_overrides[current_user] = lambda: 2
    assert client.get(f"{BASE}/{identifier}").status_code == 404
    assert client.get(BASE).json()["items"] == []
    assert client.post(f"{BASE}/{identifier}/read", json={"through_event_id": result["events"][0]["id"]}).status_code == 404


def test_every_page_the_app_offers_is_accepted_as_suggestion_context(store):
    client = store[0]
    for page in ("people", "changelog"):
        assert client.post(BASE, json={"text": "x", "request_key": page, "context_page": page}).status_code == 201


@pytest.mark.parametrize("extra", [
    {"text": ""}, {"text": " \n "}, {"text": "x" * 16001}, {"owner_id": 2},
    {"actor": "agent"}, {"stage": "completed"}, {"context_page": "people?q=secret"},
    {"context_page": "https://elsewhere.invalid"}, {"request_key": "../bad"},
])
def test_public_input_cannot_supply_authority_or_unsafe_context(store, extra):
    client = store[0]
    assert client.post(BASE, json={"text": "Suggestion", "request_key": "x", **extra}).status_code == 422
    assert client.get(BASE).json()["items"] == []


def test_origin_and_host_checks_apply_to_suggestions(store):
    client = store[0]
    assert client.post(BASE, headers={"Origin": "https://attacker.invalid"}, json={"text": "x", "request_key": "x"}).status_code == 403
    assert client.get(BASE, headers={"Host": "attacker.invalid"}).status_code == 421


REQUIRED_EXITS = {
    "needs_you": {"text", "answer_use_judgment", "answer_unknown", "close"},
    "working": {"withdraw", "close"},
    "blocked": {"request_retry", "close"},
    "completed": {"reopen"},
}
QUEUE_EXITS = [(state, action) for state, actions in {
    "needs_you": ["text", "answer_use_judgment", "answer_unknown", "close", "withdraw"],
    "working": ["withdraw", "close"], "blocked": ["request_retry", "close"], "completed": ["reopen"],
}.items() for action in actions]


def test_every_required_outcome_has_a_queue_exit():
    for state, required in REQUIRED_EXITS.items():
        assert required <= {action for queue, action in QUEUE_EXITS if queue == state}


@pytest.mark.parametrize("state,answer", QUEUE_EXITS)
def test_every_offered_answer_retires_the_item_from_its_queue(store, state, answer):
    client, agent = store[:2]
    item = create(client)
    begin(agent, TOKEN)
    item = update(agent, item["suggestion"]["id"], stage=state, request_kind="diagnosis",
                  result_kind="answered" if state == "completed" else None)
    question = item["suggestion"]["question_id"]
    if answer == "text":
        response = client.post(f"{BASE}/{item['suggestion']['id']}/messages", json={
            "text": "My answer", "expected_revision": item["suggestion"]["revision"],
            "question_id": question, "request_key": "answer"})
    else:
        response = action(client, item, answer, question_id=question, text="Please reconsider this request.")
    assert response.status_code == 200, response.text
    current = response.json()
    assert current["suggestion"]["status"] != state
    if state == "needs_you":
        assert client.get(BASE + "?view=needs_you").json()["items"] == []
        assert client.get(f"{BASE}/{item['suggestion']['id']}").json()["suggestion"]["status"] != state


def test_stale_answer_and_repeated_question_are_refused_without_losing_history(store):
    client, agent = store[:2]
    identifier = create(client)["suggestion"]["id"]
    begin(agent, TOKEN)
    question = update(agent, identifier, stage="needs_you", text="Which screen?")
    first_id = question["suggestion"]["question_id"]
    newer = update(agent, identifier, stage="needs_you", text="Which route and device?")
    assert action(client, question, "answer_unknown", question_id=first_id).status_code == 409
    assert action(client, newer, "answer_unknown", question_id=newer["suggestion"]["question_id"]).status_code == 200
    with pytest.raises(HTTPException) as error:
        update(agent, identifier, stage="needs_you", text="Which route and device?")
    assert error.value.status_code == 409
    assert len(client.get(f"{BASE}/{identifier}").json()["events"]) == 4


def test_read_cursor_does_not_consume_later_replies_or_reopen_completed_work(store):
    client, agent = store[:2]
    identifier = create(client)["suggestion"]["id"]
    begin(agent, TOKEN)
    first = update(agent, identifier, request_kind="diagnosis", stage="completed", result_kind="answered")
    eid = first["events"][-1]["id"]
    assert client.get(BASE + "?view=closed&unread=true").json()["items"][0]["id"] == identifier
    second = update(agent, identifier, request_kind="diagnosis", stage="completed", result_kind="answered", text="One additional detail.")
    assert client.post(f"{BASE}/{identifier}/read", json={"through_event_id": eid}).status_code == 200
    assert client.get(f"{BASE}/{identifier}").json()["suggestion"]["unread"] == 1
    last = second["events"][-1]["id"]
    client.post(f"{BASE}/{identifier}/read", json={"through_event_id": last})
    client.post(f"{BASE}/{identifier}/read", json={"through_event_id": eid})
    assert client.get(BASE + "?view=closed&unread=true").json()["items"] == []
    assert client.get(BASE).json()["items"] == []
    assert client.get(f"{BASE}/{identifier}").json()["suggestion"]["read_through"] == last


def test_withdrawal_fences_prepared_dispatch_and_old_generation(store):
    client, agent = store[:2]
    identifier = create(client)["suggestion"]["id"]
    begin(agent, TOKEN)
    current = update(agent, identifier)
    row = find(agent, 1, identifier)
    prepared = Dispatch(token=TOKEN, suggestion_id=identifier, generation=row["generation"],
                        assignment_key=row["assignment_key"], input_revision=row["owner_revision"],
                        operation_key="create-once", kind="create_thread")
    prepare_dispatch(agent, 1, prepared)
    withdrawn = action(client, current, "withdraw").json()
    with pytest.raises(HTTPException):
        record_receipt(agent, 1, Receipt(token=TOKEN, operation_key="create-once", state="sending"))
    reopened = action(client, withdrawn, "reopen", text="A revised request.").json()
    assert reopened["suggestion"]["generation"] == 2
    assert reopened["suggestion"]["status"] == "received"
    with pytest.raises(HTTPException):
        update(agent, identifier, generation=1)


def test_dispatch_receipts_do_not_repeat_uncertain_effects(store):
    client, agent, path, _ = store
    identifier = create(client)["suggestion"]["id"]
    begin(agent, TOKEN)
    update(agent, identifier)
    row = find(agent, 1, identifier)
    request = Dispatch(token=TOKEN, suggestion_id=identifier, generation=1, assignment_key=row["assignment_key"],
                       input_revision=row["owner_revision"], operation_key="once", kind="assignment")
    assert prepare_dispatch(agent, 1, request)["state"] == "prepared"
    same = prepare_dispatch(agent, 1, request.model_copy(update={"operation_key": "different-random-key"}))
    assert same["operation_key"] == "once"
    assert record_receipt(agent, 1, Receipt(token=TOKEN, operation_key="once", state="sending"))["send_permitted"]
    assert not record_receipt(agent, 1, Receipt(token=TOKEN, operation_key="once", state="sending"))["send_permitted"]
    record_receipt(agent, 1, Receipt(token=TOKEN, operation_key="once", state="uncertain"))
    with pytest.raises(HTTPException):
        record_receipt(agent, 1, Receipt(token=TOKEN, operation_key="once", state="sending"))
    with pytest.raises(HTTPException):
        record_receipt(agent, 1, Receipt(token=TOKEN, operation_key="once", state="failed", error_code="definitely_unsent"))
    record_receipt(agent, 1, Receipt(token=TOKEN, operation_key="once", state="confirmed"))
    assert prepare_dispatch(agent, 1, request)["state"] == "confirmed"


def test_run_fencing_wake_coalescing_and_recovery(store):
    client, agent, path, _ = store
    create(client)
    claim = wake(agent, 1)
    assert claim["send_permitted"]
    wake_receipt(agent, claim["operation_key"], "uncertain")
    assert not wake(agent, 1)["send_permitted"]
    begin(agent, TOKEN)
    with pytest.raises(HTTPException):
        begin(agent, "other-router-token")
    finish(agent, TOKEN)
    begin(agent, "other-router-token")
    with pytest.raises(HTTPException):
        finish(agent, TOKEN)
    assert client.get(BASE).json()["router"]["state"] == "ready"


def attention(client):
    signal = client.get(BASE + "/attention").json()
    return signal["revision"], signal["due"]


def test_a_pending_question_does_not_wake_the_router_until_the_owner_answers(store):
    client, agent, path, root = store
    identifier = create(client)["suggestion"]["id"]
    begin(agent, TOKEN)
    question = update(agent, identifier, stage="needs_you", text="Which screen?")
    finish(agent, TOKEN)
    with connect("migrate", path) as db:
        db.execute("UPDATE suggestion_work SET next_check_at=? WHERE suggestion_id=?", (now_plus(-1), identifier))
    assert attention(client) == (0, False)
    assert execute(agent, 1, "inbox", {}, root)["items"] == []
    assert not execute(agent, 1, "wake", {"revision": 0}, root)["send_permitted"]
    answer = action(client, question, "answer_unknown", question_id=question["suggestion"]["question_id"]).json()
    assert attention(client)[0] == answer["suggestion"]["revision"]
    assert [item["id"] for item in execute(agent, 1, "inbox", {}, root)["items"]] == [identifier]
    assert execute(agent, 1, "wake", {"revision": answer["suggestion"]["revision"]}, root)["send_permitted"]


def test_due_work_wakes_the_router_once_rather_than_on_every_poll(store):
    client, agent, path, root = store
    identifier = create(client)["suggestion"]["id"]
    begin(agent, TOKEN)
    update(agent, identifier)
    finish(agent, TOKEN)

    def wake_and_run(work=lambda: None):
        # The bridge's revision is advisory; the server records its own watermark.
        claim = execute(agent, 1, "wake", {"revision": 10**9}, root)
        assert claim["send_permitted"]
        wake_receipt(agent, claim["operation_key"], "accepted")
        begin(agent, TOKEN)
        work()
        finish(agent, TOKEN)
        for _ in range(3):
            assert attention(client) == (0, False)
            assert not execute(agent, 1, "wake", {"revision": 0}, root)["send_permitted"]
        return claim["operation_key"]

    def later(claim, sql, *parameters):
        # Time passes: the claimed run started a minute ago and set a time that is now due.
        with connect("migrate", path) as db:
            db.execute("UPDATE suggestion_dispatches SET created_at=? WHERE operation_key=?", (now_plus(-60), claim))
            db.execute(sql, (now_plus(-1), *parameters))
        assert attention(client) == (0, True)

    def retry():
        update(agent, identifier)
        row = find(agent, 1, identifier)
        prepare_dispatch(agent, 1, Dispatch(token=TOKEN, suggestion_id=identifier, generation=1,
            assignment_key=row["assignment_key"], input_revision=row["owner_revision"], operation_key="retry", kind="assignment"))
        record_receipt(agent, 1, Receipt(token=TOKEN, operation_key="retry", state="sending"))
        record_receipt(agent, 1, Receipt(token=TOKEN, operation_key="retry", state="failed", error_code="definitely_unsent"))

    with connect("migrate", path) as db:
        db.execute("UPDATE suggestion_work SET next_check_at=? WHERE suggestion_id=?", (now_plus(-1), identifier))
    assert attention(client) == (0, True)
    later(wake_and_run(), "UPDATE suggestion_work SET next_check_at=? WHERE suggestion_id=?", identifier)
    wake_and_run()
    revision = client.get(f"{BASE}/{identifier}").json()["suggestion"]["revision"]
    message = client.post(f"{BASE}/{identifier}/messages", json={
        "text": "One more detail.", "request_key": "detail", "expected_revision": revision}).json()
    assert attention(client) == (message["suggestion"]["revision"], False)
    later(wake_and_run(retry), "UPDATE suggestion_dispatches SET next_attempt_at=? WHERE operation_key='retry'")
    assert execute(agent, 1, "wake", {"revision": 0}, root)["send_permitted"]


def test_implementation_cannot_complete_from_a_handoff_or_route_to_incidents(store):
    client, agent = store[:2]
    identifier = create(client)["suggestion"]["id"]
    begin(agent, TOKEN)
    with pytest.raises(HTTPException):
        update(agent, identifier, stage="completed", result_kind="implemented")
    with pytest.raises(HTTPException):
        update(agent, identifier, owner_name="Incident triage")
    assert client.get(f"{BASE}/{identifier}").json()["suggestion"]["status"] == "received"
    completed = update(agent, identifier, stage="completed", result_kind="implemented",
                       handoff_commit="a" * 40, gate_tree="b" * 40, deployed_commit="c" * 40,
                       main_confirmed=True, behavior_verified=True)
    assert completed["suggestion"]["status"] == "completed"


def test_roles_keep_library_and_owner_intent_separate(store):
    client, agent, path, _ = store
    identifier = create(client)["suggestion"]["id"]
    for sql in [
        "UPDATE suggestions SET disposition='withdrawn'",
        "UPDATE photos SET decision='junk'",
        "INSERT INTO service_status VALUES ('api','now','running',NULL)",
        "DELETE FROM suggestion_dispatches",
        "DROP TABLE suggestions",
    ]:
        with pytest.raises(sqlite3.DatabaseError):
            agent.execute(sql)
    with connect("api", path) as db:
        for sql in ["UPDATE suggestion_work SET stage='completed'", "DELETE FROM suggestions",
                    "UPDATE suggestion_events SET body='changed'"]:
            with pytest.raises(sqlite3.DatabaseError):
                db.execute(sql)
        with pytest.raises(sqlite3.DatabaseError):
            db.execute("INSERT INTO suggestion_events(suggestion_id,generation,actor,kind,body,request_key,request_digest,created_at) "
                       "VALUES (?,1,'agent','reply','fake','fake','fake','now')", (identifier,))
    for role in ("worker", "sync"):
        with connect(role, path) as db, pytest.raises(sqlite3.DatabaseError):
            db.execute("UPDATE suggestion_work SET stage='completed'")
    migrate(path)
    assert client.get(f"{BASE}/{identifier}").json()["events"][0]["body"] == "Make the app easier to use."


def test_private_registry_is_bound_and_never_in_http_results(store):
    client, agent, _, root = store
    identifier = create(client)["suggestion"]["id"]
    begin(agent, TOKEN)
    update(agent, identifier)
    row = find(agent, 1, identifier)
    payload = {"token": TOKEN, "assignment_key": row["assignment_key"], "owner_name": row["owner_name"],
               "session_id": "private-session", "project_id": "private-project"}
    assert execute(agent, 1, "bind", payload, root / "registry") == {"bound": True}
    with pytest.raises(HTTPException):
        execute(agent, 1, "bind", {**payload, "session_id": "different"}, root / "registry")
    assert "private-session" not in json.dumps(client.get(f"{BASE}/{identifier}").json())
    assert execute(agent, 1, "registry", {}, root / "registry")["assignments"][row["assignment_key"]]["session_id"] == "private-session"


def test_known_unsent_retries_are_bounded_and_due_for_recovery(store):
    client, agent, path, _ = store
    identifier = create(client)["suggestion"]["id"]
    begin(agent, TOKEN)
    update(agent, identifier)
    row = find(agent, 1, identifier)
    prepare_dispatch(agent, 1, Dispatch(token=TOKEN, suggestion_id=identifier, generation=1,
        assignment_key=row["assignment_key"], input_revision=row["owner_revision"], operation_key="retry", kind="assignment"))
    for attempt in range(3):
        record_receipt(agent, 1, Receipt(token=TOKEN, operation_key="retry", state="sending"))
        result = record_receipt(agent, 1, Receipt(token=TOKEN, operation_key="retry", state="failed", error_code="definitely_unsent"))
        assert result["dispatch"]["attempts"] == attempt + 1
        with pytest.raises(HTTPException):
            record_receipt(agent, 1, Receipt(token=TOKEN, operation_key="retry", state="sending"))
        if attempt < 2:
            with connect("migrate", path) as db:
                db.execute("UPDATE suggestion_dispatches SET next_attempt_at=? WHERE operation_key='retry'", (now_plus(-1),))
            assert client.get(BASE + "/attention").json()["due"]
    assert result["dispatch"]["next_attempt_at"] is None


def test_publish_is_idempotent_and_terminal_work_cannot_restart_itself(store):
    client, agent = store[:2]
    identifier = create(client)["suggestion"]["id"]
    begin(agent, TOKEN)
    first = update(agent, identifier, stage="completed", request_kind="diagnosis", result_kind="answered",
                   request_key="result-once", assignment_key="assignment", expected_version=0)
    replay = update(agent, identifier, stage="completed", request_kind="diagnosis", result_kind="answered",
                    request_key="result-once", assignment_key="assignment", expected_version=0)
    assert replay["events"] == first["events"]
    with pytest.raises(HTTPException):
        update(agent, identifier, stage="working")
    assert client.get(BASE).json()["items"] == []


def test_stale_assignment_callback_and_cross_owner_duplicate_are_refused(store):
    client, agent = store[:2]
    first = create(client)["suggestion"]["id"]
    client.app.dependency_overrides[current_user] = lambda: 2
    other = create(client)["suggestion"]["id"]
    client.app.dependency_overrides.clear()
    begin(agent, TOKEN)
    update(agent, first, assignment_key="initial")
    update(agent, first, assignment_key="reassigned", reassign=True, stage="routing")
    with pytest.raises(HTTPException):
        update(agent, first, assignment_key="initial")
    with pytest.raises(HTTPException):
        update(agent, first, stage="duplicate", result_kind="duplicate", duplicate_of=other)
    assert find(agent, 1, first)["assignment_key"] == "reassigned"


def test_paging_retains_original_text_and_does_not_mark_history_read(store):
    client, agent, _, root = store
    identifier = create(client, text="The original request")["suggestion"]["id"]
    begin(agent, TOKEN)
    for index in range(55):
        update(agent, identifier, text=f"Progress {index}")
    newest = client.get(f"{BASE}/{identifier}").json()
    assert len(newest["events"]) == 50 and newest["next_cursor"] is not None
    older = client.get(f"{BASE}/{identifier}?before={newest['next_cursor']}").json()
    assert len(older["events"]) == 6
    assert not {event["id"] for event in newest["events"]} & {event["id"] for event in older["events"]}
    shown = execute(agent, 1, "show", {"suggestion_id": identifier}, root)
    assert shown["original_text"] == "The original request"
    assert shown["suggestion"]["unread"] == 1
    seen = set()
    while True:
        assert len(shown["events"]) <= 10
        page_ids = {event["id"] for event in shown["events"]}
        assert not page_ids & seen
        seen |= page_ids
        if shown["next_cursor"] is None:
            break
        shown = execute(agent, 1, "show", {"suggestion_id": identifier, "before": shown["next_cursor"]}, root)
    assert len(seen) == 56


def test_suggestion_queue_queries_use_bounded_indexes(store):
    client, agent = store[:2]
    identifier = create(client)["suggestion"]["id"]
    plans = {
        "ix_suggestions_owner": ("SELECT id FROM v_suggestions WHERE owner_id=1 ORDER BY id DESC LIMIT 25", ()),
        "ix_suggestion_events_thread": ("SELECT id FROM suggestion_events WHERE suggestion_id=? AND id<? ORDER BY id DESC LIMIT 50",
                                       (identifier, 10000)),
        "ix_suggestion_work_due": ("SELECT suggestion_id FROM suggestion_work WHERE next_check_at<? LIMIT 25", (utcnow(),)),
        "ix_suggestion_dispatch_due": ("SELECT id FROM suggestion_dispatches WHERE state='failed' AND next_attempt_at<? LIMIT 25", (utcnow(),)),
    }
    for index, (query, parameters) in plans.items():
        details = [row[3] for row in agent.execute("EXPLAIN QUERY PLAN " + query, parameters)]
        assert any(index in step for step in details), details


def test_pending_question_cannot_accept_a_retry_without_a_queue_exit(store):
    client, agent = store[:2]
    identifier = create(client)["suggestion"]["id"]
    begin(agent, TOKEN)
    question = update(agent, identifier, stage="needs_you")
    response = action(client, question, "request_retry")
    assert response.status_code == 409
    assert "Answer the pending question" in response.json()["detail"]
    assert client.get(f"{BASE}/{identifier}").json()["events"] == question["events"]


def test_an_assignment_cannot_silently_change_owner_or_downgrade_its_outcome(store):
    client, agent = store[:2]
    identifier = create(client)["suggestion"]["id"]
    begin(agent, TOKEN)
    first = update(agent, identifier)
    for change in ({"owner_name": "Photo viewer app"}, {"request_kind": "diagnosis", "stage": "completed", "result_kind": "answered"}):
        with pytest.raises(HTTPException, match="requires a new routing assignment"):
            update(agent, identifier, **change)
    current = client.get(f"{BASE}/{identifier}").json()
    assert current["events"] == first["events"]
    rerouted = update(agent, identifier, owner_name="Photo viewer app", request_kind="coordination",
                      stage="routing", reassign=True, assignment_key="main-reroute")
    assert rerouted["suggestion"]["owner_name"] == "Photo viewer app"
