import json
import os
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from worker.audit_feedback import initialize, inventory, match_run, readonly, run, snapshot, summarize_logs


class FeedbackAuditTests(unittest.TestCase):
    def approved_fixture_runs(self, root):
        root.mkdir()
        def reserve():
            run_id = "20261128T000000-" + uuid4().hex[:8]
            folder = root / run_id
            folder.mkdir(mode=0o700)
            return run_id, folder
        mocked = patch("worker.audit_feedback.approved_run", side_effect=reserve)
        mocked.start()
        self.addCleanup(mocked.stop)

    @unittest.skipUnless(os.name == "posix", "Linux mount identities and symlinks")
    def test_native_approval_is_bound_to_one_fresh_windows_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_id, nonce = "20261128T000000-01234567", "a" * 32
            folder = root / run_id
            folder.mkdir()
            marker = folder / ".audit-bind"
            marker.write_text(nonce)
            info = folder.stat()
            receipt = f"{run_id} {info.st_dev}:{info.st_ino} {nonce}\n"
            mount = f"1 0 0:101 /PhotoHost/work/recognition-improvement/{run_id} {folder} rw - 9p D:\\134 rw"
            self.assertEqual(match_run(folder, receipt, [mount.split()]), (run_id, folder))
            for wrong in [mount.replace("D:\\134", "C:\\134"), mount.replace("9p", "ext4"), mount.replace(run_id, "old", 1)]:
                with self.assertRaisesRegex(RuntimeError, "D: bind mount"):
                    match_run(folder, receipt, [wrong.split()])
            with self.assertRaisesRegex(RuntimeError, "directory changed"):
                match_run(folder, receipt.replace(f":{info.st_ino} ", ":0 "), [mount.split()])
            with self.assertRaisesRegex(RuntimeError, "does not match"):
                match_run(folder, receipt.replace(nonce, "b" * 32), [mount.split()])
            (folder / "intent.json").touch()
            with self.assertRaisesRegex(RuntimeError, "not fresh"):
                match_run(folder, receipt, [mount.split()])
            (folder / "intent.json").unlink()
            marker.rename(root / "outside")
            marker.symlink_to(root / "outside")
            with self.assertRaisesRegex(RuntimeError, "does not match"):
                match_run(folder, receipt, [mount.split()])

    def test_log_summary_never_retains_private_request_content_or_calls_it_truth(self):
        private = "private-person-secret"
        report = summarize_logs([
            f'2026-11-19T10:00:00Z INFO "PATCH /faces/{private} HTTP/1.1" 200 OK\n',
            f"2026-11-19T10:01:00Z ERROR {private}\n",
        ], limit=2)
        self.assertNotIn(private, json.dumps(report))
        self.assertEqual(report["human_truth_events"], 0)
        self.assertEqual(report["http_status_counts"], {"200": 1})
        self.assertEqual(report["severity_line_counts"], {"ERROR": 1})
        self.assertTrue(report["possibly_tail_truncated"])
        with self.assertRaisesRegex(ValueError, "line bound"):
            summarize_logs(["one", "two"], limit=1)

    def test_overlap_deduplicates_and_discovers_backdated_inserts_and_mutations(self):
        source, state = sqlite3.connect(":memory:"), sqlite3.connect(":memory:")
        initialize(state)
        source.executescript("""
            CREATE TABLE junk_decision_log(id INTEGER PRIMARY KEY,decision TEXT,decided_at TEXT);
            CREATE TABLE face_labels(face_id INTEGER PRIMARY KEY,verified INTEGER,labeled_at TEXT);
            INSERT INTO junk_decision_log VALUES (1,'keep','2026-11-19T10:00:00Z');
            INSERT INTO face_labels VALUES (1,0,'2026-11-19T10:00:00Z');
        """)
        first, missing = inventory(source, state, "2026-11-19T10:01:00+00:00")
        self.assertIn("duplicate_feedback", missing)
        self.assertEqual(first["face_labels"]["new_observed_states"], 1)
        second, _ = inventory(source, state, "2026-11-19T10:02:00+00:00")
        self.assertEqual(second["junk_decision_log"]["new_observed_states"], 0)
        source.execute("INSERT INTO junk_decision_log VALUES (2,'junk','2020-01-01T00:00:00Z')")
        source.execute("UPDATE face_labels SET verified=1")
        third, _ = inventory(source, state, "2026-11-19T12:00:00+00:00")
        self.assertEqual(third["junk_decision_log"]["new_observed_states"], 1)
        self.assertEqual(third["face_labels"]["new_observed_states"], 1)
        self.assertFalse(third["face_labels"]["history_complete"])
        self.assertEqual(third["junk_decision_log"]["high_id"], 2)
        state.close()
        source.close()

    def test_face_check_scorecard_separates_steps_and_counts_one_answer_per_face(self):
        from worker.audit_feedback import scorecard

        db = sqlite3.connect(":memory:")
        db.executescript("""
            CREATE TABLE face_check_events(id INTEGER PRIMARY KEY,owner_id INTEGER,event TEXT,
              surface TEXT,face_id INTEGER,response TEXT);
            INSERT INTO face_check_events VALUES
              (1,1,'assigned','page',9,NULL),(2,1,'exposed','page',9,NULL),
              (3,1,'response','page',9,'unsure'),(4,1,'response','page',9,'no_other'),
              (5,1,'skipped','page',10,NULL),(6,1,'dismissed','banner',NULL,NULL);
        """)
        counts = scorecard(db)["counts"]
        self.assertEqual(counts["face_check_latest_responses"], [["no_other", 1]])
        self.assertIn(["banner", "dismissed", 1, 0], counts["face_check_events_by_step"])
        self.assertIn(["page", "skipped", 1, 1], counts["face_check_events_by_step"])

    def test_pair_context_migration_does_not_count_an_old_decision_again(self):
        source, state = sqlite3.connect(":memory:"), sqlite3.connect(":memory:")
        initialize(state)
        source.executescript("""
            CREATE TABLE junk_decision_log(id INTEGER PRIMARY KEY,photo_id INTEGER,decision TEXT,decided_at TEXT);
            INSERT INTO junk_decision_log VALUES(1,11,'keep','2026-11-25T10:00:00Z');
        """)
        inventory(source, state, "2026-11-25T10:01:00+00:00")
        migration = Path(__file__).resolve().parents[2] / "contracts/migrations/024_junk_decision_pair.sql"
        source.executescript(migration.read_text(encoding="utf-8"))
        source.execute("INSERT INTO junk_decision_log VALUES(2,12,'junk','2026-11-25T10:02:00Z',11,?,'active')", ("a" * 64,))
        after, _ = inventory(source, state, "2026-11-25T10:03:00+00:00")
        self.assertEqual(after["junk_decision_log"]["new_observed_states"], 1)
        self.assertEqual(after["junk_decision_log"]["rows"], 2)
        source.close()
        state.close()

    def test_rival_audit_uses_only_the_bound_assignment_and_preserves_legacy_inventory(self):
        from worker.audit_feedback import scorecard
        db, state = sqlite3.connect(":memory:"), sqlite3.connect(":memory:")
        initialize(state)
        db.execute("""CREATE TABLE face_check_events(id INTEGER PRIMARY KEY,owner_id,event,surface,face_id,
                   response,prior_person_id,new_person_id,created_at,arm,margin)""")
        db.execute("INSERT INTO face_check_events VALUES (1,1,'assigned','page',1,NULL,10,NULL,'2026-11-25T01:00:00Z','uniform',-.2)")
        inventory(db, state, "2026-11-25T01:01:00+00:00")
        db.executescript((Path(__file__).resolve().parents[2] / "contracts/migrations/027_face_check_rival.sql").read_text())
        after, _ = inventory(db, state, "2026-11-25T01:02:00+00:00")
        self.assertEqual(after["face_check_events"]["new_observed_states"], 0)
        for face, response, truth, rival, margin, shown in [
                (2, 'no_other', 11, 11, -.2, 10), (3, 'yes', None, 11, -.3, 10),
                (4, 'no_unknown', None, 11, -.1, 10), (5, 'no_other', 12, 11, -.1, 10),
                (6, 'unsure', None, 11, -.2, 10), (7, 'yes', None, None, -.2, 10),
                (8, 'yes', None, 11, .2, 10), (9, 'no_other', 11, 11, -.2, 13)]:
            db.execute("INSERT INTO face_check_events VALUES (NULL,1,'assigned','page',?,NULL,10,NULL,'t','uniform',?,?,.8)",
                       (face, margin, rival))
            db.execute("INSERT INTO face_check_events VALUES (NULL,1,'response','page',?,?,?,?,'t',NULL,NULL,NULL,NULL)",
                       (face, response, shown, truth))
        self.assertEqual(scorecard(db)["counts"]["face_check_winning_rival_outcomes"], [["uniform", 4, 1, 1, 2]])
        db.close()
        state.close()

    def test_snapshot_is_consistent_readonly_and_does_not_change_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.sqlite"
            with sqlite3.connect(source) as db:
                db.execute("CREATE TABLE photos(id INTEGER)")
                db.execute("INSERT INTO photos VALUES (1)")
            before = source.read_bytes()
            fingerprint = snapshot(source, root / "snapshot.sqlite")
            self.assertEqual(len(fingerprint), 64)
            self.assertEqual(source.read_bytes(), before)
            with readonly(root / "snapshot.sqlite") as db:
                self.assertEqual(db.execute("SELECT count(*) FROM photos").fetchone()[0], 1)
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute("DELETE FROM photos")

    def test_snapshot_keeps_its_start_state_without_restarting_while_the_source_commits(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.sqlite"
            with closing(sqlite3.connect(source)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("CREATE TABLE photos(id INTEGER PRIMARY KEY, body BLOB)")
                db.executemany("INSERT INTO photos(body) VALUES (randomblob(3000))", [()] * 1000)
                db.commit()
            copied, opened = [], readonly
            with closing(sqlite3.connect(source)) as writer:
                class CommitBetweenSteps:
                    def __init__(self, connection):
                        self.connection = connection

                    def __getattr__(self, name):
                        return getattr(self.connection, name)

                    def backup(self, target, *, progress, **options):
                        def step(status, remaining, total):
                            copied.append(total - remaining)
                            if len(copied) == 1:
                                writer.execute("INSERT INTO photos(body) VALUES (x'00')")
                                writer.commit()
                            progress(status, remaining, total)
                        return self.connection.backup(target, progress=step, **options)

                with patch("worker.audit_feedback.readonly", lambda path: CommitBetweenSteps(opened(path))):
                    snapshot(source, root / "snapshot.sqlite")
            self.assertGreater(len(copied), 2)
            self.assertEqual(copied, sorted(set(copied)))
            with closing(readonly(root / "snapshot.sqlite")) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM photos").fetchone()[0], 1000)

    def test_daily_review_progress_uses_human_evidence_not_predictions_or_repeat_clicks(self):
        from contracts import connect, utcnow
        from contracts.migrate import migrate
        from worker.audit_feedback import scorecard

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "db.sqlite"
            migrate(path)
            with connect("migrate", path) as db:
                db.execute("""INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at)
                    VALUES (1,1,?,'jpg',1,?)""", ("1" * 64, utcnow()))
                db.execute("INSERT INTO faces VALUES (1,1,.1,.1,.2,.2,.99,NULL,'test')")
                db.execute("INSERT INTO face_labels VALUES (1,NULL,?,1)", (utcnow(),))
                for event, response in [("assigned", None), ("exposed", None), ("response", "unsure"),
                                        ("response", "no_unknown"), ("response", "no_unknown")]:
                    db.execute("""INSERT INTO face_check_events
                        (study,owner_id,event,surface,face_id,sample_rank,response,created_at)
                        VALUES ('face_check_v1',1,?,'page',1,'r',?,?)""", (event, response, utcnow()))
                for decision in ("keep", "junk"):
                    db.execute("INSERT INTO junk_decision_log(photo_id,decision,decided_at) VALUES (1,?,?)",
                               (decision, utcnow()))
                progress = scorecard(db)["explicit_review_progress"]
                for window in ("last_1_days", "last_7_days"):
                    self.assertEqual(progress[window]["faces_verified"], 1)
                    self.assertEqual(progress[window]["face_checks"], 1)
                    self.assertEqual(progress[window]["triaged_photos"], 1)
                    self.assertEqual(progress[window]["face_corrections"], 0)
                db.execute("UPDATE face_labels SET labeled_at='2000-01-01T00:00:00Z'")
                self.assertEqual(scorecard(db)["explicit_review_progress"]["last_1_days"]["faces_verified"], 0)

    @unittest.skipUnless(os.name == "posix", "Audit execution requires dedicated Linux distro")
    def test_busy_lock_blocks_run_without_creating_snapshot(self):
        import fcntl

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with (root / "run.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(RuntimeError, "lock is busy"):
                    run(root / "nonexistent.sqlite", root, "code", "deployed")
            self.assertEqual([p.name for p in root.iterdir()], ["run.lock"])

    @unittest.skipUnless(os.path.isfile("/proc/self/mountinfo"), "Linux host receipt check")
    def test_missing_host_approval_never_opens_the_source_or_creates_a_second_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp)
            with patch("worker.audit_feedback.snapshot") as copy:
                with self.assertRaisesRegex(RuntimeError, "host approval is missing"):
                    run(private / "source.sqlite", private, "code", "deployed")
                copy.assert_not_called()
            self.assertEqual([p.name for p in private.iterdir()], ["run.lock"])

    @unittest.skipUnless(os.name == "posix", "Audit execution requires dedicated Linux distro")
    def test_daily_progress_detects_stalls_requires_action_and_checks_follow_through(self):
        from contracts import connect, utcnow
        from contracts.migrate import migrate
        from worker.audit_feedback import record_outcome

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "db.sqlite"
            migrate(source)
            with connect("migrate", source) as db:
                db.execute("""INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at)
                    VALUES (1,1,?,'jpg',1,?)""", ("1" * 64, utcnow()))
                db.execute("INSERT INTO faces VALUES (1,1,.1,.1,.2,.2,.99,NULL,'test')")
            private = root / "private"
            self.approved_fixture_runs(root / "work")
            context = {"adapter_independent_since": "2026-01-01T00:00:00+00:00"}
            first = run(source, private, "v1", "v1", context)["daily_progress"]
            self.assertEqual(first["verdict"], "baseline")
            self.assertEqual(first["required_action"]["kind"], "continue_collection")
            # Repeat clicks and exposures are not progress; one decisive answer is.
            with connect("migrate", source) as db:
                for event, response in [("assigned", None), ("exposed", None),
                                        ("response", "no_other"), ("response", "no_other")]:
                    db.execute("""INSERT INTO face_check_events
                        (study,owner_id,event,surface,face_id,sample_rank,response,created_at)
                        VALUES ('face_check_v1',1,?,'page',1,'r',?,?)""", (event, response, utcnow()))
            second = run(source, private, "v1", "v1", context)["daily_progress"]
            self.assertEqual(second["verdict"], "progressing")
            self.assertEqual(second["since_previous"]["face_checks_decisive"], 1)
            self.assertEqual(second["new_evidence"], 1)
            gate = second["readiness"]["face_adapter_retrain"]
            self.assertEqual(gate["wrong_identity_faces_since_cutoff"], 1)
            self.assertIsNone(gate["independent_wrong_identity_faces"])
            self.assertFalse(gate["independence_verified"])
            self.assertFalse(second["readiness"]["face_adapter_retrain"]["met"])
            self.assertEqual(second["funnel_since_previous"]["page_exposed"], 1)
            self.assertTrue(second["previous_action_unrecorded"])
            # Follow-through: the next audit shows whether the required action got an outcome.
            with sqlite3.connect(private / "ledger.sqlite") as state:
                latest = state.execute("SELECT id FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()[0]
            record_outcome(private, latest, "handed_off", "kept collecting", "check tomorrow")
            with self.assertRaises(ValueError):
                record_outcome(private, latest, "done", "x", "y")
            third = run(source, private, "v1", "v1", context)["daily_progress"]
            self.assertEqual(third["verdict"], "too_soon")
            self.assertFalse(third["previous_action_unrecorded"])
            self.assertEqual(third["previous_outcome"]["status"], "handed_off")
            # Undeployed handoffs are diagnosed before blaming the app.
            pending = run(source, private, "v2", "v1", context)["daily_progress"]
            self.assertEqual(pending["bottleneck"], "pending_deployment")
            self.assertTrue(pending["previous_action_unrecorded"])

    def test_daily_progress_stall_requires_an_improvement_for_the_diagnosed_bottleneck(self):
        from contracts import connect, utcnow
        from contracts.migrate import migrate
        from worker.audit_feedback import daily_progress

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "db.sqlite"
            migrate(path)
            with connect("migrate", path) as db:
                db.execute("""INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at,junk_tier)
                    VALUES (1,1,?,'jpg',1,?,'triage')""", ("1" * 64, utcnow()))
                db.execute("INSERT INTO faces VALUES (1,1,.1,.1,.2,.2,.99,NULL,'test')")
                now = datetime.now(timezone.utc)
                yesterday = (now - timedelta(hours=25)).isoformat()
                base = daily_progress(db, None, yesterday, "v", "v")
                previous = {"created_at": yesterday, "daily_progress": base}
                stalled = daily_progress(db, previous, now.isoformat(), "v", "v")
                self.assertEqual(stalled["verdict"], "stalled")
                self.assertEqual(stalled["bottleneck"], "no_exposure_or_discovery")
                self.assertEqual(stalled["required_action"]["kind"], "improve_collection")
                again = daily_progress(db, {"created_at": yesterday, "daily_progress": stalled},
                                       now.isoformat(), "v", "v")
                self.assertEqual(again["consecutive_stalls"], 2)
                # People opened a batch but answered nothing: abandonment, still no progress.
                db.execute("""INSERT INTO face_check_events(study,owner_id,event,surface,face_id,sample_rank,created_at)
                    VALUES ('face_check_v1',1,'exposed','page',1,'r',?)""", (utcnow(),))
                abandoned = daily_progress(db, previous, now.isoformat(), "v", "v")
                self.assertEqual((abandoned["verdict"], abandoned["bottleneck"]), ("stalled", "abandonment"))
                # Under 20 hours is not yet a stall.
                soon = daily_progress(db, {"created_at": (now - timedelta(hours=2)).isoformat(),
                                           "daily_progress": base}, now.isoformat(), "v", "v")
                self.assertEqual(soon["verdict"], "too_soon")

    def test_repeated_identical_answers_force_a_queue_fix_even_while_progressing(self):
        from contracts import connect, utcnow
        from contracts.migrate import migrate
        from worker.audit_feedback import REPEAT_LOOP_MIN, daily_progress

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "db.sqlite"
            migrate(path)
            with connect("migrate", path) as db:
                for photo in (1, 2):
                    db.execute("""INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at)
                        VALUES (?,1,?,'jpg',1,?)""", (photo, str(photo) * 64, utcnow()))
                eid = db.execute("""INSERT INTO duplicate_evaluations(photo_id,keeper_id,version,inputs,
                    outcome,evidence,evaluated_at) VALUES (2,1,'v','i','propose','{}',?)""", (utcnow(),)).lastrowid

                def answer(label):
                    db.execute("""INSERT INTO duplicate_feedback(evaluation_id,owner_id,decision,label,reviewed_at)
                        VALUES (?,1,'false_positive',?,?)""", (eid, label, utcnow()))

                now = datetime.now(timezone.utc)
                yesterday = (now - timedelta(hours=25)).isoformat()
                base = daily_progress(db, None, yesterday, "v", "v")
                self.assertEqual(base["repeat_answers_since_previous"], {"answers": 0, "items": 0})
                answer("keep_both")
                # A changed answer is a correction, not a loop.
                answer("exact_duplicate")
                answer("keep_both")
                for _ in range(REPEAT_LOOP_MIN):
                    answer("keep_both")
                looped = daily_progress(db, {"created_at": yesterday, "daily_progress": base},
                                        now.isoformat(), "v", "v")
                self.assertEqual(looped["repeat_answers_since_previous"],
                                 {"answers": REPEAT_LOOP_MIN, "items": 1})
                self.assertEqual(looped["totals"]["duplicate_pairs"], 1)
                self.assertEqual(looped["verdict"], "progressing")
                self.assertEqual(looped["bottleneck"], "repeat_answers")
                self.assertEqual(looped["required_action"]["kind"], "improve_collection")

    def test_daily_progress_triggers_evaluation_only_on_independent_evidence(self):
        from contracts import connect, utcnow
        from contracts.migrate import migrate
        from worker.audit_feedback import GATES, daily_progress

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "db.sqlite"
            migrate(path)
            needed = GATES["face_adapter_retrain"]["wrong_identity_faces"]
            with connect("migrate", path) as db:
                db.execute("""INSERT INTO photos(id,owner_id,sha256,ext,bytes,ingested_at)
                    VALUES (1,1,?,'jpg',1,?)""", ("1" * 64, utcnow()))
                db.execute("INSERT INTO people(id,owner_id,name,created_at) VALUES (1,1,'A',?)", (utcnow(),))
                for face in range(1, needed + 1):
                    db.execute("INSERT INTO faces VALUES (?,1,.1,.1,.2,.2,.99,NULL,'test')", (face,))
                    db.execute("INSERT INTO face_label_rejections VALUES (?,1,?)", (face, utcnow()))
                now = utcnow()
                ready = daily_progress(db, None, now, "v", "v", "2026-01-01T00:00:00+00:00")
                self.assertTrue(ready["readiness"]["face_adapter_retrain"]["met"])
                self.assertEqual(ready["required_action"]["kind"], "advance_evaluation")
                self.assertEqual(ready["required_action"]["gates"], ["face_adapter_retrain"])
                # Evidence inside the exposed holdout window, or with unknown independence, never qualifies.
                self.assertFalse(daily_progress(db, None, now, "v", "v", "2999-01-01T00:00:00+00:00")
                                 ["readiness"]["face_adapter_retrain"]["met"])
                self.assertFalse(daily_progress(db, None, now, "v", "v", None)
                                 ["readiness"]["face_adapter_retrain"]["met"])

    @unittest.skipUnless(os.name == "posix", "Audit execution requires dedicated Linux distro")
    def test_ledger_and_scorecard_persist_missing_evidence_without_promotion(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.sqlite"
            with sqlite3.connect(source) as db:
                db.execute("CREATE TABLE photos(id INTEGER,decision TEXT)")
                db.execute("CREATE TABLE junk_decision_log(id INTEGER PRIMARY KEY,decision TEXT,decided_at TEXT)")
                db.execute("INSERT INTO junk_decision_log VALUES (1,'keep','2026-01-01T00:00:00Z')")
            private = root / "private"
            self.approved_fixture_runs(root / "work")
            report = run(source, private, "code", "deployed", {"pending_branch": "example"})
            self.assertFalse(report["scorecard"]["promotion_allowed"])
            self.assertIsNone(report["scorecard"]["population_accuracy"])
            self.assertIn("face_correction_events", report["missing_tables"])
            self.assertIn("face_named_predictions", report["missing_tables"])
            self.assertIn("face_check_events", report["missing_tables"])
            self.assertIn("face_check_latest_responses", report["scorecard"]["unavailable_metrics"])
            saved = json.loads((private / "scorecard.json").read_text())
            self.assertEqual(saved, report)
            repeated = run(source, private, "code", "deployed")
            self.assertNotEqual(report["run_id"], repeated["run_id"])
            self.assertEqual(repeated["sources"]["junk_decision_log"]["new_observed_states"], 0)
            self.assertEqual({p.name for p in private.iterdir()}, {"ledger.sqlite", "run.lock", "scorecard.json"})
            folder = root / "work" / report["run_id"]
            self.assertEqual(json.loads((folder / "report.json").read_text()), report)
            self.assertTrue((folder / "intent.json").is_file() and (folder / "snapshot.sqlite").is_file())
            with sqlite3.connect(private / "ledger.sqlite") as db:
                self.assertEqual(db.execute("SELECT count(*) FROM runs").fetchone()[0], 2)
                self.assertEqual(json.loads(db.execute("SELECT report FROM runs WHERE id=?",
                                                     (report["run_id"],)).fetchone()[0]), report)


if __name__ == "__main__":
    unittest.main()
