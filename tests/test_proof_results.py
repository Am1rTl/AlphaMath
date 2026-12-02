"""Proof publication must survive explanation failures and concurrent controls."""
from contextlib import ExitStack, closing
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from research import SearchBudget
from search_manager import SearchManager, SearchNode


class TestProofResults(unittest.TestCase):
    statement = "theorem specimen : True := by"
    axiom_report = "'specimen' does not depend on any axioms"

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        temporary = stack.enter_context(tempfile.TemporaryDirectory())
        self.db = Path(temporary) / "proofs.db"
        stack.enter_context(patch("search_manager.DB_PATH", self.db))
        self.lean = stack.enter_context(patch("search_manager.LeanServerProcess")).return_value
        self.lean.verify.side_effect = lambda source, timeout: (
            (True, "Open goals", "⊢ True") if source.endswith("  skip")
            else (True, "Proof complete", "")
        )
        self.lean.audit.return_value = (True, self.axiom_report)
        self.explain = stack.enter_context(patch(
            "search_manager.explain_proof_to_human", return_value="A model-written explanation."
        ))
        self.manager = SearchManager(ROOT / "Lean")
        self.tasks = []
        self.releases = []
        self.addCleanup(self._finish_workers)

    def _finish_workers(self):
        for release in self.releases:
            release.set()
        for task in self.tasks:
            task.stop_event.set()
            if task.thread:
                task.thread.join(5)

    def _start(self):
        task = self.manager.create_session(
            self.statement, budget=SearchBudget(max_calls=3, model="test-model")
        )
        self.tasks.append(task)
        return task

    def _join(self, task):
        task.thread.join(5)
        self.assertFalse(task.thread.is_alive(), "Search worker did not finish")

    def _block(self, mock, result):
        entered, release = threading.Event(), threading.Event()
        self.releases.append(release)

        def blocked(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("Test did not release the blocked call")
            return result

        mock.side_effect = blocked
        return entered, release

    def _assert_proof(self, task):
        proof = task.report["proof"]
        self.assertEqual(proof["version"], 1)
        self.assertEqual(proof["nodeId"], task.report["proofNode"])
        self.assertEqual(proof["leanCode"], task.nodes[proof["nodeId"]].lean_code)
        self.assertTrue(proof["statement"].endswith(self.statement))
        self.assertTrue(proof["leanCode"].startswith(proof["statement"] + "\n"))
        self.assertEqual(proof["axioms"], self.axiom_report)
        self.assertEqual(proof["sha256"], hashlib.sha256(proof["leanCode"].encode()).hexdigest())
        self.assertEqual(proof["environment"]["leanToolchain"],
                         (ROOT / "Lean/lean-toolchain").read_text().strip())
        manifest = json.loads((ROOT / "Lean/lake-manifest.json").read_text())
        revision = next(item["rev"] for item in manifest["packages"] if item["name"] == "mathlib")
        self.assertEqual(proof["environment"]["mathlibRevision"], revision)
        return proof

    def test_proof_is_durable_while_explanation_is_still_running(self):
        entered, release = self._block(self.explain, "An explanation, not the proof source.")
        task = self._start()
        self.assertTrue(entered.wait(5), "Explanation was not reached")

        self.assertEqual(task.status, "completed")
        self.assertEqual(task.report["explanationStatus"], "pending")
        proof = self._assert_proof(task)
        saved = self.manager.saved_graph_page(task.id)
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(saved["proof"], proof)
        self.assertEqual(saved["report"]["explanationStatus"], "pending")
        self.assertEqual(self.manager.graph_page(task)["proof"], proof)
        self.assertEqual(self.manager.serialize_session(task)["proof"], proof)

        # Once published, an in-flight stop cannot erase an already audited proof.
        self.assertTrue(self.manager.stop_session(task.id))
        self.assertEqual(task.status, "completed")
        with self.assertRaises(ValueError):
            self.manager.update_search(task, "pause")

        release.set()
        self._join(task)
        self.assertEqual(task.report["explanationStatus"], "ready")
        self.assertEqual(task.final_answer, "An explanation, not the proof source.")
        self.assertEqual(self.manager.saved_graph_page(task.id)["proof"], proof)

    def test_explanation_failure_preserves_exact_proof_after_reload(self):
        self.explain.side_effect = RuntimeError("Explanation provider unavailable")
        task = self._start()
        self._join(task)

        self.assertEqual(task.status, "completed")
        self.assertEqual(task.report["explanationStatus"], "failed")
        proof = self._assert_proof(task)
        self.assertEqual(task.final_answer, proof["leanCode"])

        self.manager.sessions.clear()
        saved = self.manager.saved_graph_page(task.id)
        restored = self.manager.get_session(task.id)
        self.assertEqual(saved["proof"], proof)
        self.assertEqual(self.manager.graph_page(restored)["proof"], proof)
        self.assertEqual(self.manager.serialize_session(restored)["proof"], proof)
        self.assertEqual(restored.status, "completed")
        self.assertEqual(restored.final_answer, proof["leanCode"])

    def test_verified_source_is_exported_and_restored_from_the_database(self):
        results = self.db.parent / "results"
        results.mkdir()
        with patch.dict(os.environ, {"ALPHAMATH_RESULTS_DIR": str(results)}):
            task = self._start()
            self._join(task)
            proof = self._assert_proof(task)
            artifact = results / f"{task.id}.lean"
            self.assertEqual(artifact.read_bytes(), proof["leanCode"].encode("utf-8"))
            artifact.unlink()
            self.manager.recover()
            self.assertEqual(artifact.read_bytes(), proof["leanCode"].encode("utf-8"))

    def test_successful_inflight_audit_completes_a_pausing_search(self):
        entered, release = self._block(self.lean.audit, (True, self.axiom_report))
        task = self._start()
        self.assertTrue(entered.wait(5), "Audit was not reached")
        self.assertEqual(self.manager.update_search(task, "pause"), "pausing")
        release.set()
        self._join(task)

        self.assertEqual(task.status, "completed")
        self.assertFalse(task.pause_requested.is_set())
        self.assertEqual(self.manager.saved_graph_page(task.id)["proof"], self._assert_proof(task))

    def test_stopping_during_audit_prevents_late_publication(self):
        entered, release = self._block(self.lean.audit, (True, self.axiom_report))
        task = self._start()
        self.assertTrue(entered.wait(5), "Audit was not reached")
        self.assertTrue(self.manager.stop_session(task.id))
        release.set()
        self._join(task)

        self.assertEqual(task.status, "stopped")
        self.assertIsNone(task.report.get("proof"))
        self.assertNotIn("proofNode", task.report)
        self.assertIsNone(self.manager.saved_graph_page(task.id)["proof"])
        self.explain.assert_not_called()

    def test_deleting_during_audit_cannot_recreate_the_session(self):
        entered, release = self._block(self.lean.audit, (True, self.axiom_report))
        task = self._start()
        self.assertTrue(entered.wait(5), "Audit was not reached")
        self.assertTrue(self.manager.delete_session(task.id))
        release.set()
        self._join(task)

        self.assertIsNone(task.report.get("proof"))
        self.assertIsNone(self.manager.get_session(task.id))
        self.assertIsNone(self.manager.saved_graph_page(task.id))
        self.explain.assert_not_called()

    def test_legacy_completed_result_is_not_upgraded_to_audited_proof(self):
        task = self._start()
        self._join(task)
        old_report = {key: value for key, value in task.report.items()
                      if key not in {"proof", "explanationStatus"}}
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE sessions SET metadata=? WHERE id=?",
                               (json.dumps(old_report), task.id))
        self.manager.sessions.clear()

        self.assertIsNone(self.manager.saved_graph_page(task.id)["proof"])
        restored = self.manager.get_session(task.id)
        self.assertEqual(restored.status, "completed")
        self.assertIsNone(self.manager.graph_page(restored)["proof"])
        self.assertIsNone(self.manager.serialize_session(restored)["proof"])
        self.assertEqual(restored.final_answer, "A model-written explanation.")

    def test_restart_marks_unfinished_explanation_unavailable_but_retains_proof(self):
        task = self._start()
        self._join(task)
        proof = self._assert_proof(task)
        interrupted_report = dict(task.report, explanationStatus="pending")
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE sessions SET metadata=?, final_answer='' WHERE id=?",
                               (json.dumps(interrupted_report), task.id))
        self.manager.sessions.clear()
        self.explain.reset_mock()

        saved = self.manager.saved_graph_page(task.id)
        self.assertEqual(saved["report"]["explanationStatus"], "unavailable")
        self.assertEqual(saved["proof"], proof)
        restored = self.manager.get_session(task.id)
        self.assertEqual(restored.report["explanationStatus"], "unavailable")
        self.assertEqual(restored.status, "completed")
        self.assertEqual(self.manager.proof_artifact(task.id), (True, proof))
        self.explain.assert_not_called()

    def test_failed_axiom_or_statement_audit_never_publishes_proof(self):
        for reason in ("Unexpected axiom fabricated", "Proof does not extend the selected statement"):
            with self.subTest(reason=reason):
                self.lean.audit.return_value = (False, reason)
                task = self._start()
                self._join(task)
                self.assertNotEqual(task.status, "completed")
                self.assertIsNone(task.report.get("proof"))
                self.assertNotIn("proofNode", task.report)
                self.assertEqual(self.manager.proof_artifact(task.id), (True, None))
        self.explain.assert_not_called()

    def test_altered_source_or_statement_is_not_available_as_audited_artifact(self):
        for alteration in ("leanCode", "statement"):
            with self.subTest(alteration=alteration):
                task = self._start()
                self._join(task)
                task.report["proof"][alteration] += "\n-- modified after verification"
                self.manager._save_session_to_db(task)
                self.assertIsNone(self.manager.graph_page(task)["proof"])
                self.assertEqual(self.manager.proof_artifact(task.id), (True, None))
                self.manager.sessions.clear()
                self.assertEqual(self.manager.proof_artifact(task.id), (True, None))
                self.assertIsNone(self.manager.saved_graph_page(task.id)["proof"])

    def test_prompt_excerpt_does_not_truncate_saved_or_downloadable_source(self):
        from llm_prompts import explain_proof_to_human

        body = ["skip -- " + "padding " * 10 for _ in range(400)]
        body[200] = "skip -- UNIQUE_MIDDLE_PROOF_MARKER"
        body.append("trivial")
        tactic = "\n".join(body)
        header = "import Mathlib\n\n" + self.statement
        expected = header + "\n" + "\n".join("  " + line for line in body)
        self.assertGreater(len(expected), 16000)

        # Restore a realistic long candidate at the proof frontier without a model call.
        with patch.object(self.manager, "_start_worker"):
            task = self._start()
        root = task.nodes[task.root_id]
        root.status = "expanded"
        header_node = SearchNode("selected", root.id, 1, "Statement", "⊢ True", "pending", 1,
                                 lean_code=header, goal_state="⊢ True", proposals=[{"tactic": tactic}])
        task.nodes[header_node.id] = header_node
        root.children.append(header_node.id)
        self.explain.side_effect = explain_proof_to_human
        with patch("llm_prompts._client") as client:
            client.return_value.chat.return_value = "A short explanation."
            self.manager._run_queued(task)
        prompt = client.return_value.chat.call_args.args[0][-1]["content"]
        self.assertIn("middle of proof omitted from model input", prompt)
        self.assertNotIn("UNIQUE_MIDDLE_PROOF_MARKER", prompt)
        self.assertEqual(self.lean.audit.call_args.args[0], expected)
        self.assertEqual(task.report["proof"]["leanCode"], expected)
        self.assertEqual(task.final_answer, "A short explanation.")

        self.manager.sessions.clear()
        exists, artifact = self.manager.proof_artifact(task.id)
        self.assertTrue(exists)
        self.assertEqual(artifact["leanCode"], expected)
        self.assertEqual(artifact["sha256"], hashlib.sha256(expected.encode()).hexdigest())
        self.assertEqual(self.manager.saved_graph_page(task.id)["proof"], artifact)


if __name__ == "__main__":
    unittest.main()
