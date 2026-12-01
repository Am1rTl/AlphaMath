import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from openrouter_client import OpenRouterClient
from research import SearchBudget
from search_manager import SearchManager


class TestSessionControls(unittest.TestCase):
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
