import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from generation_limits import GenerationSlots
from lean_limits import LeanSlots
from openrouter_client import PermanentProviderError
from research import SearchBudget
from search_manager import SearchManager


class SearchQueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for ctx in (patch("search_manager.DB_PATH", self.root / "test.db"),
                    patch("search_manager.LeanServerProcess"),
                    patch.dict(os.environ, {"OPENROUTER_API_KEY": ""})):
            obj = ctx.start()
            self.addCleanup(ctx.stop)
            if hasattr(obj, "return_value"):
                self.lean = obj.return_value
        self.manager = SearchManager(self.root)

    def test_fifo_resize_and_delete_active(self):
        release = threading.Event()
        started = threading.Event()
        order = []

        def verify(text, timeout):
            order.append(text.split("theorem ")[1].split()[0])
            started.set()
            release.wait(5)
            return False, "invalid header", ""

        self.lean.verify.side_effect = verify
        first, second, third = [self.manager.create_session(f"theorem {name} : True := by")
                                 for name in ("first", "second", "third")]
        self.assertTrue(started.wait(5))
        self.assertEqual(self.manager.queue.counts(), {"running": 1, "queued": 2})
        self.assertEqual(self.manager.update_search(third, "pause"), "paused")
        self.manager.update_settings({"maxConcurrent": 2})
        self.assertIsNotNone(second.thread)
        self.manager.delete_session(first.id)
        release.set()
        first.thread.join(5)
        second.thread.join(5)
        self.assertEqual(order, ["first", "second"])
        self.assertIsNone(self.manager.get_session(first.id))
        self.assertEqual(third.status, "paused")
        self.assertEqual(SearchManager(self.root).settings.maxConcurrent, 2)

    def test_retry_uses_previous_tactics_and_completes(self):
        seen = []

        def verify(text, timeout):
            if text.endswith("  skip"):
                return True, "", "⊢ True"
            if text.endswith("  trivial"):
                return True, "", ""
            return False, "did not close goal", ""

        def tactics(session, node):
            seen.append(list(node.tried))
            return [["bad_tactic"]] if len(seen) == 1 else [["trivial"]]

        self.lean.verify.side_effect = verify
        self.lean.audit.return_value = (True, "no axioms")
        with patch.object(self.manager, "_generate_tactics", side_effect=tactics):
            task = self.manager.create_session("theorem solved : True := by", max_attempts=2)
            deadline = time.monotonic() + 6
            while task.status != "completed" and time.monotonic() < deadline:
                time.sleep(.02)
        self.assertEqual(task.status, "completed", task.logs)
        self.assertEqual(task.report["attempt"], 2)
        self.assertEqual(seen, [[], ["bad_tactic"]])
        task.thread.join(3)

    def test_permanent_error_pauses_instead_of_spending(self):
        self.lean.verify.side_effect = [(True, "", "⊢ True"), (False, "x", "")]
        with patch.object(self.manager, "_generate_tactics", side_effect=PermanentProviderError("invalid model")):
            task = self.manager.create_session("theorem test : True := by", max_attempts=0)
            task.thread.join(5)
        self.assertEqual(task.status, "paused")
        self.assertEqual(task.report["reason"], "invalid model")
        self.assertEqual(self.manager.update_search(task, "model", "replacement"), "paused")

    def test_output_ceiling_is_saved_and_recovered(self):
        self.manager.update_settings({"maxOutputTokens": 32768})
        with patch.object(self.manager.queue, "submit"):
            task = self.manager.create_session("theorem test : True := by",
                budget=SearchBudget(max_output_tokens=self.manager.settings.maxOutputTokens))
        manager = SearchManager(self.root)
        self.assertEqual(manager.settings.maxOutputTokens, 32768)
        self.lean.verify.return_value = (False, "Invalid header", "")
        manager.recover()
        restored = manager.get_session(task.id)
        restored.thread.join(5)
        self.assertEqual(restored.budget.max_output_tokens, 32768)

    def test_lean_concurrency_is_independent_and_persistent(self):
        with patch("search_manager.lean_slots", LeanSlots(3)) as slots:
            manager = SearchManager(self.root)
            self.assertEqual(manager.settings.maxConcurrentLean, 0)
            self.assertEqual(slots.limit, 3)
            manager.update_settings({"maxConcurrentLean": 2})
            self.assertEqual(manager.settings.maxConcurrent, 1)
            self.assertEqual(slots.limit, 2)
            for value in (-1, 4, True, 1.5):
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, "maxConcurrentLean"):
                    manager.update_settings({"maxConcurrentLean": value})
            restored = SearchManager(self.root)
            self.assertEqual(restored.update_settings({"maxConcurrent": 4})["maxConcurrentLean"], 2)
            self.assertEqual(slots.limit, 2)

        with patch("search_manager.lean_slots", LeanSlots(1)) as slots:
            restored = SearchManager(self.root)
            self.assertEqual(restored.settings.maxConcurrentLean, 1)
            self.assertEqual(slots.limit, 1)

    def test_explicit_node_budget_is_single_attempt(self):
        task = self.manager.create_session("theorem test : True := by", budget=SearchBudget(max_nodes=1))
        task.thread.join(5)
        self.assertEqual(task.status, "stopped")
        self.assertEqual(task.report["attempt"], 1)

    def test_lean_timeout_settings_apply_to_existing_searches_and_persist(self):
        manager = SearchManager(self.root)
        task = manager.create_session("theorem test : True := by", budget=SearchBudget(max_nodes=1))
        task.thread.join(5)
        self.assertEqual(task.lean_check_seconds, 60)
        self.assertEqual(manager.update_settings({"leanCheckSeconds": 120})["leanCheckSeconds"], 120)
        self.assertEqual(task.lean_check_seconds, 120)
        self.assertEqual(SearchManager(self.root).settings.leanCheckSeconds, 120)
        for value in (0, 601, True, 120.5):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "leanCheckSeconds"):
                manager.update_settings({"leanCheckSeconds": value})

    def test_model_calls_share_gate(self):
        slots = GenerationSlots(1)
        entered = threading.Event()
        with slots.slot():
            def use_slot():
                with slots.slot():
                    entered.set()
            other = threading.Thread(target=use_slot)
            other.start()
            self.assertFalse(entered.wait(.05))
            slots.resize(2)
            self.assertTrue(entered.wait(2))
        other.join(2)
