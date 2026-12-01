import os
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from generation_limits import GenerationSlots, NoSpareSlot, spare_proposal
from research import BudgetExceeded, SearchBudget, active_budget
from search_manager import SearchManager, SearchNode, SearchSession


class TestParallelTactics(unittest.TestCase):
    def test_same_node_overlapping_calls_and_interleaved_results(self):
        manager = SearchManager.__new__(SearchManager)
        manager._retrieve_hints = Mock(return_value=[])
        manager.queue = Mock()
        manager.queue.has_ready_waiter.return_value = False
        node = SearchNode("n", None, 1, "n", "", "pending", 1, lean_code="theorem t : True := by",
                          sketch="Try a direct proof", goal_state="⊢ True")
        budget = SearchBudget(max_calls=2, max_output_tokens=1500, model="test")
        session = SearchSession("s", "Prove True", "running", beam_width=3, budget=budget)
        slots = GenerationSlots(6)
        overlap = threading.Barrier(2)
        def post(url, *, json, **kwargs):
            self.assertEqual(json["max_output_tokens"], 1500)
            self.assertEqual(json["model"], "test")
            overlap.wait(timeout=3)
            tactics = '["extra","shared"]' if spare_proposal.get() else '["main","shared"]'
            return httpx.Response(200, json={
                "status": "completed", "usage": {"total_tokens": 10, "cost": 0.1},
                "output": [{"type": "message", "content": [{"type": "output_text",
                            "text": '{"tactics":' + tactics + '}'}]}],
            })
        with patch("search_manager.provider_slots", slots), patch("openrouter_client.provider_slots", slots), \
             patch("openrouter_client.httpx.post", side_effect=post), \
             patch.dict(os.environ, {"OPENROUTER_API_KEY": "test", "LLM_WIRE_API": "responses"}):
            token = active_budget.set(budget)
            try:
                result = manager._generate_tactics(session, node)
            finally:
                active_budget.reset(token)
        self.assertEqual(result, ["main", "extra", "shared"])
        self.assertEqual((budget.calls, budget.tokens, budget.cost_reports), (2, 20, 2))
        self.assertAlmostEqual(budget.cost_usd, 0.2)
        self.assertEqual(slots.active, 0)

    def test_spare_call_yields_to_an_ordinary_waiter(self):
        slots = GenerationSlots(1)
        with ThreadPoolExecutor(max_workers=1) as pool, slots.slot():
            def use_slot():
                with slots.slot():
                    return True
            future = pool.submit(use_slot)
            with slots.condition:
                self.assertTrue(slots.condition.wait_for(lambda: bool(slots.waiting), timeout=2))
                # Create free capacity but keep the queued thread pending under this lock.
                slots.resize(2)
                self.assertEqual(slots.extra_capacity(), 0)
                token = spare_proposal.set(True)
                try:
                    with self.assertRaises(NoSpareSlot), slots.slot():
                        self.fail("An extra request jumped the admission queue")
                finally:
                    spare_proposal.reset(token)
            self.assertTrue(future.result(timeout=2))

    def test_lowering_live_limit_keeps_running_calls_and_holds_next_request(self):
        slots = GenerationSlots(2)
        entered = threading.Event()

        def request():
            with slots.slot():
                entered.set()
                return slots.snapshot()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with slots.slot():
                with slots.slot():
                    slots.resize(1)
                    self.assertEqual(slots.snapshot(), {"active": 2, "limit": 1})
                    future = pool.submit(request)
                self.assertEqual(slots.snapshot(), {"active": 1, "limit": 1})
                self.assertFalse(entered.wait(.05))
            self.assertEqual(future.result(timeout=2), {"active": 1, "limit": 1})

    def test_accounting_under_concurrent_attempts(self):
        budget = SearchBudget(max_calls=5)
        def account(_):
            try:
                budget.before_model()
            except BudgetExceeded:
                return False
            budget.record_usage(11, 0.25)
            return True
        with ThreadPoolExecutor(max_workers=12) as pool:
            self.assertEqual(sum(pool.map(account, range(256))), 5)
        self.assertEqual((budget.calls, budget.tokens, budget.cost_usd), (5, 55, 1.25))
