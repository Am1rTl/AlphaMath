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
from lean_limits import LeanSlots
from lean_server import LEAN_TIMEOUT
from openrouter_client import ProviderReadTimeout, TransientProviderError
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
            self.assertEqual(kwargs["headers"]["X-Session-ID"],
                             f"alphamath-s-1-n-{int(spare_proposal.get())}")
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
                result = [item for batch in manager._generate_tactics(session, node) for item in batch]
            finally:
                active_budget.reset(token)
        self.assertCountEqual(result, ["main", "extra", "shared", "shared"])
        self.assertEqual((budget.calls, budget.tokens, budget.cost_reports), (2, 20, 2))
        self.assertAlmostEqual(budget.cost_usd, 0.2)
        self.assertEqual(slots.active, 0)

    def test_lean_consumes_ready_response_while_slow_proposal_runs(self):
        manager = SearchManager.__new__(SearchManager)
        manager._retrieve_hints = Mock(return_value=[])
        manager.queue = Mock()
        manager.queue.has_ready_waiter.return_value = False
        node = SearchNode("n", None, 2, "n", "", "pending", 1, lean_code="theorem t : True := by",
                          sketch="Try a direct proof", goal_state="⊢ True")
        budget = SearchBudget(max_calls=2, model="test")
        lean = Mock()
        session = SearchSession("s", "Prove True", "running", root_id="n", budget=budget,
                                nodes={node.id: node}, lean=lean)
        slow_started = threading.Event()
        lean_started = threading.Event()
        def propose(*args, **kwargs):
            if spare_proposal.get():
                slow_started.set()
                if not lean_started.wait(3):
                    raise AssertionError("Lean waited for a slow response.")
                return ["late", "early"]
            if not slow_started.wait(3):
                raise AssertionError("Model requests did not overlap.")
            return ["early"]

        def verify(text, timeout):
            if text.endswith("early"):
                lean_started.set()
            return True, "", "⊢ True"

        lean.verify.side_effect = verify
        with patch("search_manager.provider_slots", GenerationSlots(2)), \
                patch("search_manager.generate_next_tactic", side_effect=propose):
            manager._expand_node(session, node)
        self.assertEqual([session.nodes[key].name for key in node.children], ["early", "late"])
        self.assertEqual(lean.verify.call_count, 2)

    def test_independent_goals_refill_while_lean_runs_and_checkpoint_remaining_candidates(self):
        manager = SearchManager.__new__(SearchManager)
        manager._retrieve_hints = Mock(return_value=[])
        manager._save_session_to_db = Mock()
        manager.queue = Mock()
        manager.queue.has_ready_waiter.return_value = False
        root = SearchNode("root", None, 0, "root", "", "expanded", 1)
        nodes = {root.id: root}
        for name in ("slow", "fast", "next"):
            nodes[name] = SearchNode(name, root.id, 2, name, "", "pending", 1,
                                     lean_code="theorem t : True := by", goal_state=name)
            root.children.append(name)
        session = SearchSession("s", "Prove True", "running", root_id=root.id, nodes=nodes,
                                budget=SearchBudget(max_calls=3, max_nodes=5), beam_width=1, lean=Mock())
        slots = GenerationSlots(2)
        slow_started = threading.Event()
        lean_started = threading.Event()
        next_started = threading.Event()

        def propose(goal, *args, **kwargs):
            with slots.slot(timeout=2):
                active_budget.get().before_model()
                if goal == "slow":
                    slow_started.set()
                    self.assertTrue(lean_started.wait(3))
                elif goal == "fast":
                    self.assertTrue(slow_started.wait(3))
                else:
                    next_started.set()
                return [goal, "above fixed width"]

        def verify(text, timeout):
            self.assertTrue(text.endswith("fast"))
            self.assertTrue(next_started.wait(3))
            lean_started.set()
            return True, "", "⊢ True"

        session.lean.verify.side_effect = verify
        with patch("search_manager.provider_slots", slots), \
                patch("search_manager.generate_next_tactic", side_effect=propose) as request:
            manager._search_loop(session)
        self.assertEqual(session.status, "stopped")
        self.assertEqual(session.report["reason"], "Node limit reached")
        self.assertEqual(session.budget.calls, 3)
        self.assertCountEqual([call.args[0] for call in request.call_args_list], ["slow", "fast", "next"])
        session.lean.verify.assert_called_once()
        for goal in ("slow", "next"):
            self.assertEqual(nodes[goal].status, "pending")
            self.assertEqual(nodes[goal].proposals, [{"tactic": goal}])

    def test_saved_lean_check_runs_while_other_goal_requests_tactics(self):
        manager = SearchManager.__new__(SearchManager)
        manager._save_session_to_db = Mock()
        manager._retrieve_hints = Mock(return_value=[])
        manager.queue = Mock()
        manager.queue.has_ready_waiter.return_value = False
        root = SearchNode("root", None, 0, "root", "", "expanded", 1, children=["saved", "open"])
        saved = SearchNode("saved", "root", 2, "saved", "", "pending", 1,
                           lean_code="theorem t : True := by", proposals=["saved_step"])
        opened = SearchNode("open", "root", 2, "open", "", "pending", 1,
                            lean_code="theorem t : True := by", goal_state="⊢ True")
        session = SearchSession("s", "", "running", root_id="root",
                                nodes={node.id: node for node in (root, saved, opened)},
                                budget=SearchBudget(max_calls=1, max_nodes=4), lean=Mock())
        overlap = threading.Barrier(2)
        slots = GenerationSlots(1)

        def propose(*args, **kwargs):
            with slots.slot():
                active_budget.get().before_model()
                overlap.wait(timeout=3)
                return ["open_step"]

        def verify(text, timeout):
            self.assertTrue(text.endswith("saved_step"))
            overlap.wait(timeout=3)
            return True, "", "⊢ True"

        session.lean.verify.side_effect = verify
        with patch("search_manager.provider_slots", slots), \
                patch("search_manager.generate_next_tactic", side_effect=propose):
            manager._search_loop(session)
        session.lean.verify.assert_called_once()
        self.assertEqual(opened.proposals, [{"tactic": "open_step"}])

    def test_lean_checks_candidates_from_distinct_goals_at_once(self):
        manager = SearchManager.__new__(SearchManager)
        manager.logger = None
        manager._save_session_to_db = Mock()
        manager._retrieve_hints = Mock(return_value=[])
        manager.queue = Mock()
        manager.queue.has_ready_waiter.return_value = False
        root = SearchNode("root", None, 0, "root", "", "expanded", 1, children=["a", "b"])
        nodes = [SearchNode(name, "root", 2, name, "", "pending", 1,
                            lean_code="theorem t : True := by", goal_state=name) for name in root.children]
        budget = SearchBudget(max_calls=2, max_nodes=5)
        session = SearchSession("s", "", "running", root_id="root",
                                nodes={node.id: node for node in [root, *nodes]}, budget=budget, lean=Mock())
        slots = GenerationSlots(2)
        provider_overlap = threading.Barrier(2)
        check_overlap = threading.Barrier(2)

        def propose(goal, *args, **kwargs):
            with slots.slot():
                active_budget.get().before_model()
                provider_overlap.wait(timeout=3)
                return ["step_" + goal]

        def verify(text, timeout):
            check_overlap.wait(timeout=3)
            return True, "", "⊢ True"

        session.lean.verify.side_effect = verify
        with patch("search_manager.provider_slots", slots), \
                patch("search_manager.lean_slots", LeanSlots(2)), \
                patch("search_manager.generate_next_tactic", side_effect=propose):
            manager._search_loop(session)
        self.assertEqual(len(session.nodes), 5)
        self.assertEqual(session.report.get("reason"), "Node limit reached")
        self.assertEqual([session.nodes[node.children[0]].name for node in nodes], ["step_a", "step_b"])

    def test_deferred_lean_retry_keeps_other_checks_running(self):
        manager = SearchManager.__new__(SearchManager)
        manager._save_session_to_db = Mock()
        manager.queue = Mock()
        manager.queue.has_ready_waiter.return_value = False
        root = SearchNode("root", None, 0, "root", "", "expanded", 1, children=["slow", "ready", "generating"])
        slow, ready, generating = [
            SearchNode(name, "root", 2, name, "", "pending", 1,
                       lean_code="theorem t : True := by", goal_state=name)
            for name in root.children
        ]
        slow.proposals = [{"tactic": "slow"}]
        ready.proposals = [{"tactic": "ready"}]
        budget = SearchBudget()
        session = SearchSession("s", "", "running", root_id="root", budget=budget, lean=Mock(),
                                nodes={node.id: node for node in (root, slow, ready, generating)},
                                report={"maxAttempts": 0})
        model_started = threading.Event()
        ready_checked = threading.Event()

        def propose(*args):
            model_started.set()
            self.assertTrue(ready_checked.wait(3), "A deferred retry blocked an independent Lean check")
            return []

        def verify(text, timeout):
            if text.endswith("slow"):
                return False, LEAN_TIMEOUT, ""
            self.assertTrue(text.endswith("ready"))
            self.assertTrue(model_started.wait(3))
            ready_checked.set()
            return True, "Open goals", "⊢ True"

        session.lean.verify.side_effect = verify
        with patch.object(budget, "remaining", return_value=30), \
                patch.object(manager, "_request_tactics", side_effect=propose), \
                patch("search_manager.provider_slots", GenerationSlots(1)), \
                patch("search_manager.lean_slots", LeanSlots(1)), \
                self.assertRaisesRegex(BudgetExceeded, "Deferring Lean retry"):
            manager._expand_frontier(session, slow, set(), None)
        self.assertEqual(slow.proposals, [{"tactic": "slow"}])
        self.assertEqual(session.nodes[ready.children[0]].name, "ready")
        self.assertEqual(session.lean.verify.call_count, 2)

    def test_increasing_call_limit_reopens_budget_blocked_frontier(self):
        manager = SearchManager.__new__(SearchManager)
        manager._save_session_to_db = Mock()
        manager.queue = Mock()
        manager.queue.has_ready_waiter.return_value = False
        root = SearchNode("root", None, 0, "root", "", "expanded", 1, children=["saved", "open"])
        header = "theorem t : True := by"
        saved = SearchNode("saved", "root", 2, "saved", "", "pending", 1,
                           lean_code=header, proposals=["saved_step"])
        opened = SearchNode("open", "root", 2, "open", "", "pending", 1,
                            lean_code=header, goal_state="⊢ True")
        budget = SearchBudget(max_calls=1, calls=1)
        session = SearchSession("s", "", "running", root_id="root", budget=budget, lean=Mock(),
                                nodes={node.id: node for node in (root, saved, opened)})
        generated = threading.Event()

        def propose(_session, node, *_args):
            self.assertIs(node, opened)
            budget.before_model()
            generated.set()
            return ["open_step"]

        def verify(text, timeout):
            if text.endswith("saved_step"):
                self.assertTrue(generated.wait(5))
            return False, "Invalid tactic", ""

        def raise_limit_after_the_block(_session, models, checks, *_args):
            if checks and not models:
                budget.set_max_calls(2)

        session.lean.verify.side_effect = verify
        with patch.object(manager, "_request_tactics", side_effect=propose) as request, \
                patch.object(manager, "_record_search_activity", side_effect=raise_limit_after_the_block), \
                patch("search_manager.provider_slots", GenerationSlots(1)), \
                patch("search_manager.lean_slots", LeanSlots(1)):
            self.assertEqual(manager._expand_frontier(session, saved, set(), None), (True, None))
        self.assertEqual(request.call_count, 2)
        self.assertEqual(budget.calls, 2)
        self.assertEqual(session.lean.verify.call_count, 2)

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

    def test_explicit_cooldown_wins_over_sibling_read_timeout(self):
        manager = SearchManager.__new__(SearchManager)
        manager._retrieve_hints = Mock(return_value=[])
        manager.queue = Mock()
        manager.queue.has_ready_waiter.return_value = False
        node = SearchNode("n", None, 2, "n", "", "pending", 1, lean_code="theorem t : True := by")
        session = SearchSession("s", "Prove True", "running", budget=SearchBudget(max_calls=2))

        def propose(*args, **kwargs):
            if spare_proposal.get():
                raise TransientProviderError("Provider returned HTTP 429", retry_after=60)
            raise ProviderReadTimeout("Provider read timed out")

        with patch("search_manager.provider_slots", GenerationSlots(2)), \
                patch("search_manager.generate_next_tactic", side_effect=propose):
            with self.assertRaises(TransientProviderError) as error:
                list(manager._generate_tactics(session, node))
        self.assertEqual(error.exception.retry_after, 60)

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
