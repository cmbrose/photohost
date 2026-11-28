import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from worker.evaluate_blind_faces import difference, digest, freeze, inspect_study, metrics


class BlindEvaluationTest(unittest.TestCase):
    def test_stratified_seal_blinds_membership_and_final_look_is_single_use(self):
        examples = [(1, None)]*6 + [(None, 2)]*4 + [(1, 2)]*2 + [(1, 1)]*10 + [(None, None)]*3
        rows = [{"face_id": i, "family": f"g{i//2}", "baseline": a, "candidates": {"primary": b},
                 "provenance": "prospective", "state_sha256": "0"*64} for i,(a,b) in enumerate(examples, 1)]
        frame = {"owner_id": 1, "study": "test", "baseline_model": "base", "models": {"primary": "candidate"},
                 "roster_sha256": "a"*64, "roster_ids": [1,2], "rows": rows}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"freeze"
            summary = freeze(frame, path, seed="fixed", disagreements=7, controls=3)
            self.assertEqual(summary["population"], 25)
            self.assertEqual(summary["sample"], 10)
            sealed = json.loads((path/"sealed.json").read_text())
            manifest = json.loads((path/"face-blind-review.json").read_text())
            self.assertEqual({r["item_key"] for r in sealed["sample"]}, {r["item_key"] for r in manifest["entries"]})
            self.assertTrue(all(set(r) == {"item_key","face_id","state_sha256"} for r in manifest["entries"]))
            self.assertEqual(set(sealed["strata"]), {"old_only","new_only","different_names","same_name","both_blank"})
            self.assertAlmostEqual(sum(1/r["inclusion_probability"] for r in sealed["sample"]), 25)
            snapshot = Path(tmp)/"reviews.sqlite"
            db = sqlite3.connect(snapshot)
            db.execute("CREATE TABLE face_blind_events(id INTEGER PRIMARY KEY,item_key,face_id,binding,event,chosen_person_id,study,owner_id,created_at)")
            def close(r):
                binding = digest(["test", 1, sealed["roster_sha256"], r["face_id"], r["item_key"], r["state_sha256"]])
                db.execute("INSERT INTO face_blind_events VALUES(NULL,?,?,?,?,?,?,?,?)",
                           (r["item_key"],r["face_id"],binding,"named",2,"test",1,sealed["generated_at"]))
            close(sealed["sample"][0]); db.commit()
            self.assertEqual(inspect_study(path,snapshot)["remaining"], 9)
            with self.assertRaisesRegex(ValueError,"still open"):
                inspect_study(path,snapshot,True)
            self.assertFalse((path/"final.json").exists())
            for r in sealed["sample"][1:]:
                close(r)
            db.commit(); db.close()
            result = inspect_study(path,snapshot,True)["comparisons"]["primary"]
            self.assertAlmostEqual(result["weighted_net_correct_pp"], 100*(4+2)/25)
            self.assertEqual(result["arms"]["old"]["correct_names"], 0)
            with self.assertRaises(FileExistsError):
                inspect_study(path,snapshot,True)

    def test_completed_correction_supersedes_truth_without_overwriting_the_one_look(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "study"
            rows = [{"face_id": i, "family": str(i), "baseline": None, "candidates": {"primary": 2},
                     "provenance": "prospective", "state_sha256": "0"*64} for i in range(1, 4)]
            freeze({"owner_id": 1, "study": "redo", "baseline_model": "base", "models": {"primary": "new"},
                    "roster_sha256": "a"*64, "roster_ids": [2], "rows": rows}, path, seed="fixed")
            seal = json.loads((path / "sealed.json").read_text())
            snapshot = Path(tmp) / "snapshot.sqlite"
            with sqlite3.connect(snapshot) as db:
                db.execute("CREATE TABLE face_blind_events(id INTEGER PRIMARY KEY,item_key,face_id,binding,event,chosen_person_id,study,owner_id,created_at)")
                for r in seal["sample"]:
                    key, face = r["item_key"], r["face_id"]
                    binding = digest(["redo", 1, seal["roster_sha256"], face, key, r["state_sha256"]])
                    db.execute("INSERT INTO face_blind_events VALUES(?,?,?,?, 'none',NULL,'redo',1,?)",
                               (face, key, face, binding, seal["generated_at"]))
                db.commit()
                before = inspect_study(path, snapshot, True)
                self.assertEqual(before["comparisons"]["primary"]["arms"]["new"]["wrong_names"], 3)
                original = (path / "final.json").read_bytes()
                db.execute("CREATE TABLE face_blind_redo_events(id INTEGER PRIMARY KEY,answer_id,event,chosen_person_id)")
                db.executemany("INSERT INTO face_blind_redo_events VALUES(NULL,?,'reopened',NULL)", [(1,), (2,), (3,)])
                db.execute("INSERT INTO face_blind_redo_events VALUES(NULL,1,'named',2)")
                db.commit()
                self.assertEqual(inspect_study(path, snapshot)["remaining"], 2)
                with self.assertRaisesRegex(ValueError, "No completed correction"):
                    inspect_study(path, snapshot, corrected=True)
                db.execute("INSERT INTO face_blind_redo_events VALUES(NULL,2,'skipped',NULL),(NULL,3,'invalidated',NULL)")
                db.commit()
                result = inspect_study(path, snapshot, corrected=True)
                self.assertEqual((result["terminal"], result["decisive"]), (3, 2))
                arm = result["comparisons"]["primary"]["arms"]["new"]
                self.assertEqual((arm["correct_names"], arm["wrong_names"]), (1, 1))
                self.assertEqual(next(path.glob("corrected-*.json")).name, f"corrected-{result['correction']['history_sha256']}.json")
                self.assertEqual((path / "final.json").read_bytes(), original)
                with self.assertRaises(FileExistsError):
                    inspect_study(path, snapshot, corrected=True)
                db.execute("UPDATE face_blind_redo_events SET chosen_person_id=99 WHERE event='named'")
                db.commit()
                with self.assertRaisesRegex(ValueError, "Invalid corrected name"):
                    inspect_study(path, snapshot, corrected=True)

    def test_abstentions_and_unanswered_disputes_are_not_scored_as_truth(self):
        pairs = [(None, 7), (7, None), (7, 9), (None, None)]
        sample = [{"item_key": str(i),"family": str(i),"stratum": difference(a,b),"provenance":"uncertain",
                   "baseline":a,"candidates":{"primary":b},"inclusion_probability":.5} for i,(a,b) in enumerate(pairs)]
        result = metrics({"sample":sample,"population":8},{"0":("none",None),"1":("not_face",None),
                          "2":("unsure",None),"3":("skipped",None)}, "primary")
        self.assertEqual(result["arms"]["new"]["name_on_nobody_listed"],1)
        self.assertEqual(result["arms"]["old"]["name_on_nonface"],1)
        self.assertEqual(result["paired"]["decisive"],2)
        self.assertIsNone(result["weighted_net_correct_pp"])
        self.assertEqual(result["nonresponse_sensitivity_pp"],[-25,25])
