from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from search_manager import SearchManager, SearchNode, SearchSession


class TestGoalProgress(unittest.TestCase):
    def test_orders_verified_steps_without_a_critic_request(self):
        manager = SearchManager.__new__(SearchManager)
        previous = "case left\n⊢ P\n\ncase right\n⊢ Q"
        node = SearchNode("n", None, 2, "step", "", "pending", 1,
                          lean_code="theorem t : P ∧ Q := by\n  constructor", goal_state=previous)
        node.proposals = ["skip", "change R", "exact hp"]
        lean = Mock()
        lean.verify.side_effect = [(True, "", state) for state in
                                   (previous, "case left\n⊢ R\n\ncase right\n⊢ Q", "case right\n⊢ Q")]
        session = SearchSession("s", "", "running", root_id="n", nodes={"n": node}, lean=lean)
        with patch("llm_prompts._client", side_effect=AssertionError("unexpected provider request")):
            manager._expand_node(session, node)
        unchanged, changed, reduced = (session.nodes[key].value for key in node.children)
        self.assertLess(unchanged, changed)
        self.assertLess(changed, reduced)
        self.assertEqual(manager._select_node(session).lean_code.splitlines()[-1].strip(), "exact hp")
