import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from openrouter_client import OpenRouterClient
from research import ModelCallLimitExceeded, SearchBudget
from search_manager import SearchManager


class TestSessionControls(unittest.TestCase):
    def test_change_live_call_limit_preserves_spent_calls_and_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp, patch("search_manager.DB_PATH", Path(tmp) / "test.db"):
            manager = SearchManager(Path(tmp))
            with patch.object(manager, "_start_worker"):
                task = manager.create_session("theorem sample : True := by", budget=SearchBudget(max_calls=1))
            task.status = "running"
            task.budget.before_model()
            manager._save_session_to_db(task)

            with patch.object(manager, "_write_session", side_effect=AssertionError("Concurrent tree write")):
                self.assertEqual(manager.update_call_limit(task, 3), "running")
            self.assertEqual(task.budget.calls_left(), 2)
            self.assertEqual(task.report["usage"]["callsLimit"], 3)

            restored = SearchManager(Path(tmp)).get_session(task.id)
            self.assertEqual(restored.report["usage"]["callsLimit"], 3)
            self.assertEqual(restored.report["usage"]["calls"], 1)
            self.assertEqual(restored.root_id, task.root_id)

            task.budget.before_model()
            manager.update_call_limit(task, 1)
            with self.assertRaises(ModelCallLimitExceeded):
                task.budget.before_model()
            self.assertEqual(task.budget.snapshot()["calls"], 2)

    def test_freeze_and_resume_after_restart_with_different_model(self):
        entered = threading.Event()
        release = threading.Event()

        def verify_header(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return True, "Open goals", "⊢ True"

        with tempfile.TemporaryDirectory() as tmp, \
                patch("search_manager.DB_PATH", Path(tmp) / "test.db"), \
                patch("search_manager.LeanServerProcess") as lean, \
                patch.dict(os.environ, {"LLM_WIRE_API": "responses"}), \
                patch("search_manager.explain_proof_to_human",
                      side_effect=lambda *args: OpenRouterClient(api_key="test").model):
            manager = SearchManager(Path(tmp))
            lean.return_value.verify.side_effect = verify_header
            task = manager.create_session("theorem sample : True := by", beam_width=2,
                                          budget=SearchBudget(max_calls=3, model="first"))
            self.assertTrue(entered.wait(5))
            self.assertEqual(manager.update_search(task, "pause"), "pausing")
            release.set()
            task.thread.join(5)
            self.assertFalse(task.thread.is_alive())
            self.assertEqual(task.status, "paused")
            self.assertEqual(len(task.nodes), 2)
            lean.return_value.shutdown.assert_called_once()

            manager = SearchManager(Path(tmp))
            task = manager.get_session(task.id)
            manager.update_search(task, "model", "second", reasoning_effort="medium", service_tier="priority")
            manager = SearchManager(Path(tmp))
            task = manager.get_session(task.id)
            lean.return_value.verify.side_effect = None
            lean.return_value.verify.return_value = (True, "Complete", "")
            lean.return_value.audit.return_value = (True, "no axioms")
            manager.update_search(task, "resume")
            task.thread.join(5)
            self.assertEqual(task.status, "completed")
            self.assertEqual(task.final_answer, "second")
            self.assertEqual(task.beam_width, 2)
            self.assertEqual(task.budget.max_calls, 3)
            self.assertEqual(task.budget.reasoning_effort, "medium")
            self.assertEqual(task.budget.service_tier, "priority")
            self.assertEqual(len(task.nodes), 3)
            with self.assertRaises(ValueError):
                manager.update_search(task, "resume")
