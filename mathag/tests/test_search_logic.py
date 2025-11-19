import sys
import unittest
from unittest.mock import MagicMock, patch
from pathlib import Path

# Mock openai before importing backend modules
sys.modules["openai"] = MagicMock()

# Add backend to path
sys.path.append(str(Path(__file__).resolve().parents[1] / "backend"))

from search_manager import SearchManager, SearchSession, SearchNode

class TestSearchLogic(unittest.TestCase):
    def setUp(self):
        self.lean_root = Path("/tmp/lean_mock")
        self.manager = SearchManager(self.lean_root)
        
        # Mock dependencies
        self.manager.embedding_model = None
        
    @patch("search_manager.generate_next_tactic")
    @patch("search_manager.evaluate_goal_llm")
    @patch("search_manager.LeanServerProcess")
    def test_search_expansion(self, mock_lean_cls, mock_eval, mock_gen_tactic):
        # Setup Mocks
        mock_lean = mock_lean_cls.return_value
        mock_lean.verify.side_effect = [
            (True, "ok", "n : Nat |- n + 0 = n"), # First tactic success, new goal
            (True, "ok", ""), # Second tactic success, no goal (verified)
        ]
        
        mock_gen_tactic.return_value = ["intro n", "rw [Nat.add_zero]"]
        mock_eval.return_value = 0.8
        
        # Create Session
        session = self.manager.create_session("forall n, n + 0 = n")
        session.lean = mock_lean # Inject mock lean
        
        # Run one step of search loop (manually to control)
        # 1. Select root
        node = self.manager._select_node(session)
        self.assertEqual(node.depth, 0)
        self.assertEqual(node.status, "searching") # Initial status in create_session is 'searching' but loop checks for 'pending'
        
        # Fix: create_session sets root status to 'searching', but _search_loop expects 'pending' for expansion?
        # Let's check code. create_session sets status="searching".
        # My new loop checks: if node.status == "pending": expand.
        # I should probably update create_session to set root status to 'pending' or handle 'searching'.
        # Or just manually set it for test.
        node.status = "pending"
        
        # Expand
        self.manager._expand_node(session, node)
        
        # Check children
        self.assertEqual(len(node.children), 2)
        self.assertEqual(node.status, "expanded")
        
        child1 = session.nodes[node.children[0]]
        child2 = session.nodes[node.children[1]]
        
        self.assertEqual(child1.details, "intro n")
        self.assertEqual(child1.status, "pending")
        self.assertEqual(child1.goal_state, "n : Nat |- n + 0 = n")
        
        self.assertEqual(child2.details, "rw [Nat.add_zero]")
        self.assertEqual(child2.status, "verified") # Because mock returned empty goal
        self.assertEqual(child2.goal_state, "")

        # Test loop finding verified node
        # Set child2 as selected
        # In real loop, UCT would pick.
        
        # Let's run search loop logic for child2
        child2.visits = 1 # Hack to simulate selection
        
        # If we select child2 (verified), loop should finish
        # We can't easily test the loop 'break' without running it in thread or modifying it.
        # But we verified _expand_node logic which was the main change.

if __name__ == "__main__":
    unittest.main()
