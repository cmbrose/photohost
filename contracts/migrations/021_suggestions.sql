CREATE TABLE suggestions (
    id INTEGER PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES users(id),
    submission_key TEXT NOT NULL,
    title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 160),
    context_page TEXT,
    created_at TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1 CHECK(generation > 0),
    disposition TEXT NOT NULL DEFAULT 'open' CHECK(disposition IN ('open','closed','withdrawn')),
    owner_revision INTEGER NOT NULL DEFAULT 0,
    read_through INTEGER NOT NULL DEFAULT 0 CHECK(read_through >= 0),
    UNIQUE(owner_id,submission_key)
) STRICT;
CREATE INDEX ix_suggestions_owner ON suggestions(owner_id,id DESC);

CREATE TABLE suggestion_events (
    id INTEGER PRIMARY KEY,
    suggestion_id INTEGER NOT NULL REFERENCES suggestions(id),
    generation INTEGER NOT NULL CHECK(generation > 0),
    actor TEXT NOT NULL CHECK(actor IN ('owner','agent','system')),
    kind TEXT NOT NULL CHECK(kind IN ('submitted','message','answer','close','withdraw','reopen','retry','reply','status')),
    body TEXT NOT NULL CHECK(length(body) BETWEEN 1 AND 16000),
    request_key TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    metadata TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(metadata)),
    question_id INTEGER REFERENCES suggestion_events(id),
    created_at TEXT NOT NULL,
    UNIQUE(suggestion_id,actor,request_key)
) STRICT;
CREATE INDEX ix_suggestion_events_thread ON suggestion_events(suggestion_id,id DESC);

CREATE TABLE suggestion_work (
    suggestion_id INTEGER NOT NULL REFERENCES suggestions(id),
    generation INTEGER NOT NULL CHECK(generation > 0),
    assignment_key TEXT NOT NULL,
    input_revision INTEGER NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    stage TEXT NOT NULL CHECK(stage IN ('routing','waiting_owner','working','needs_you','blocked',
        'ready_for_main','awaiting_verification','completed','not_planned','duplicate')),
    owner_name TEXT,
    request_kind TEXT NOT NULL CHECK(request_kind IN ('implementation','review','diagnosis','coordination')),
    next_action TEXT NOT NULL,
    next_check_at TEXT,
    question_id INTEGER REFERENCES suggestion_events(id),
    result_kind TEXT,
    duplicate_of INTEGER REFERENCES suggestions(id),
    handoff_commit TEXT,
    gate_tree TEXT,
    deployed_commit TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(suggestion_id,generation)
) STRICT;
CREATE INDEX ix_suggestion_work_due ON suggestion_work(next_check_at,suggestion_id,generation);

CREATE TABLE suggestion_dispatches (
    id INTEGER PRIMARY KEY,
    operation_key TEXT NOT NULL UNIQUE,
    suggestion_id INTEGER REFERENCES suggestions(id),
    generation INTEGER,
    assignment_key TEXT,
    input_revision INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL CHECK(kind IN ('run','wake','assignment','create_thread','update','cancel','escalate','status_query')),
    state TEXT NOT NULL CHECK(state IN ('prepared','sending','accepted','uncertain','confirmed','failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    error_code TEXT,
    lease_token TEXT,
    lease_until TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK((kind IN ('run','wake') AND suggestion_id IS NULL) OR
          (kind NOT IN ('run','wake') AND suggestion_id IS NOT NULL AND generation IS NOT NULL))
) STRICT;
CREATE INDEX ix_suggestion_dispatch_due ON suggestion_dispatches(state,next_attempt_at);
CREATE UNIQUE INDEX ix_suggestion_dispatch_effect ON suggestion_dispatches
 (suggestion_id,generation,assignment_key,input_revision,kind)
 WHERE suggestion_id IS NOT NULL;

CREATE TRIGGER suggestion_identity_immutable BEFORE UPDATE ON suggestions
WHEN NEW.id IS NOT OLD.id OR NEW.owner_id IS NOT OLD.owner_id OR
     NEW.submission_key IS NOT OLD.submission_key OR NEW.title IS NOT OLD.title OR
     NEW.context_page IS NOT OLD.context_page OR NEW.created_at IS NOT OLD.created_at OR
     NEW.generation < OLD.generation OR NEW.owner_revision < OLD.owner_revision OR NEW.read_through < OLD.read_through
BEGIN SELECT RAISE(ABORT,'suggestion identity and cursors are immutable or monotonic'); END;
CREATE TRIGGER suggestion_no_delete BEFORE DELETE ON suggestions
BEGIN SELECT RAISE(ABORT,'suggestions retain history'); END;
CREATE TRIGGER suggestion_event_actor BEFORE INSERT ON suggestion_events
WHEN (photohost_role()='api' AND (NEW.actor<>'owner' OR NEW.kind IN ('reply','status'))) OR
     (photohost_role()='suggestion_agent' AND (NEW.actor='owner' OR NEW.kind NOT IN ('reply','status')))
BEGIN SELECT RAISE(ABORT,'foreign suggestion actor'); END;
CREATE TRIGGER suggestion_event_reference BEFORE INSERT ON suggestion_events
WHEN NEW.generation<>(SELECT generation FROM suggestions WHERE id=NEW.suggestion_id) OR
     (NEW.question_id IS NOT NULL AND NOT EXISTS
      (SELECT 1 FROM suggestion_events q WHERE q.id=NEW.question_id
       AND q.suggestion_id=NEW.suggestion_id AND q.generation=NEW.generation AND q.actor='agent'))
BEGIN SELECT RAISE(ABORT,'stale or foreign suggestion reference'); END;
CREATE TRIGGER suggestion_event_no_update BEFORE UPDATE ON suggestion_events
BEGIN SELECT RAISE(ABORT,'suggestion events are append-only'); END;
CREATE TRIGGER suggestion_event_no_delete BEFORE DELETE ON suggestion_events
BEGIN SELECT RAISE(ABORT,'suggestion events are append-only'); END;
CREATE TRIGGER suggestion_work_question BEFORE INSERT ON suggestion_work
WHEN NEW.question_id IS NOT NULL AND NOT EXISTS
 (SELECT 1 FROM suggestion_events q WHERE q.id=NEW.question_id AND q.suggestion_id=NEW.suggestion_id
  AND q.generation=NEW.generation AND q.actor='agent')
BEGIN SELECT RAISE(ABORT,'foreign suggestion question'); END;
CREATE TRIGGER suggestion_work_question_update BEFORE UPDATE ON suggestion_work
WHEN NEW.question_id IS NOT NULL AND NOT EXISTS
 (SELECT 1 FROM suggestion_events q WHERE q.id=NEW.question_id AND q.suggestion_id=NEW.suggestion_id
  AND q.generation=NEW.generation AND q.actor='agent')
BEGIN SELECT RAISE(ABORT,'foreign suggestion question'); END;

CREATE VIEW v_suggestions AS
SELECT s.*,
 COALESCE((SELECT max(e.id) FROM suggestion_events e WHERE e.suggestion_id=s.id),0) AS revision,
 COALESCE((SELECT max(e.id) FROM suggestion_events e WHERE e.suggestion_id=s.id AND e.actor<>'owner'),0)>s.read_through AS unread,
 CASE
  WHEN s.disposition<>'open' THEN s.disposition
  WHEN w.suggestion_id IS NULL THEN 'received'
  WHEN w.stage='blocked' AND s.owner_revision>w.input_revision THEN 'reply_received'
  WHEN w.stage='needs_you' AND EXISTS(
    SELECT 1 FROM suggestion_events e WHERE e.suggestion_id=s.id AND e.generation=s.generation
    AND e.kind='answer' AND e.question_id=w.question_id) THEN 'reply_received'
  ELSE w.stage END AS status,
 w.owner_name,w.request_kind,w.assignment_key,w.version AS work_version,
 w.next_action,w.next_check_at,w.question_id,w.result_kind,w.duplicate_of,w.handoff_commit,w.gate_tree,w.deployed_commit,
 COALESCE((SELECT e.created_at FROM suggestion_events e WHERE e.suggestion_id=s.id ORDER BY e.id DESC LIMIT 1),s.created_at) AS updated_at
FROM suggestions s LEFT JOIN suggestion_work w ON w.suggestion_id=s.id AND w.generation=s.generation;
