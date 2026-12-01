from contextlib import closing
import sqlite3
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from research import BudgetExceeded, SearchBudget
from search_manager import SearchManager, SearchNode, SearchSession


class TestSearchLogic(unittest.TestCase):
    def setUp(self):
        self.manager = SearchManager.__new__(SearchManager)
        self.manager.logger = None
        self.manager._save_session_to_db = Mock()
        self.header = "theorem sample (n : Nat) : n + 0 = n := by"
        self.root = SearchNode("root", None, 0, "root", self.header, "pending", 1)
        self.session = SearchSession("test", self.header, "running", root_id="root",
                                     nodes={"root": self.root}, lean=Mock(), beam_width=2)

    @patch("search_manager.explain_proof_to_human", return_value="Explanation")
    @patch("search_manager.formalize_problem_statement")
    def test_exact_header_and_local_proof(self, formalize, explain):
        self.session.lean.verify.side_effect = [(True, "", "⊢ n + 0 = n"), (True, "", "")]
        self.session.lean.audit.return_value = (True, "no axioms")
        self.manager._search_loop(self.session)
        formalize.assert_not_called()
        self.assertEqual(self.session.status, "completed")
        code = explain.call_args.args[1]
        self.assertTrue(code.startswith("import Mathlib\n\n" + self.header + "\n  solve"))
        self.assertEqual(code, self.session.lean.verify.call_args.args[0])

    @patch("search_manager.formalize_problem_statement", return_value=[" A ", "A", "B", "C"])
    def test_duplicate_and_width_limit(self, _):
        self.root.details = "A natural language problem"
        self.session.lean.verify.return_value = (False, "error", "")
        self.manager._expand_node(self.session, self.root)
        checks = [call.args[0] for call in self.session.lean.verify.call_args_list]
        self.assertEqual(checks, ["import Mathlib\n\nA\n  skip", "import Mathlib\n\nB\n  skip"])
        self.assertIsNone(self.manager._select_node(self.session))

    def test_model_and_time_limits(self):
        budget = SearchBudget(max_calls=1)
        self.assertGreater(budget.before_model(), 0)
        with self.assertRaisesRegex(BudgetExceeded, "call limit"):
            budget.before_model()
        budget.started -= budget.max_seconds
        with self.assertRaisesRegex(BudgetExceeded, "time limit"):
            budget.remaining()
        self.assertEqual(budget.calls, 1)

    def test_graph_pages_only_include_one_detailed_node(self):
        for i in range(5000):
            child = SearchNode(str(i), "root", 1, str(i), "private detail", "pending", 1)
            self.root.children.append(child.id)
            self.session.nodes[child.id] = child
        first = self.manager.graph_page(self.session)
        self.assertEqual(len(first["children"]), 8)
        self.assertNotIn("details", first["children"][0])
        last = self.manager.graph_page(self.session, offset=4992)
        self.assertEqual(last["children"][-1]["id"], "4999")
        leaf = self.manager.graph_page(self.session, "4999")
        self.assertEqual(leaf["parent"], "root")
        self.assertEqual(leaf["node"]["details"], "private detail")

    def test_indexed_and_legacy_history_pages_match(self):
        for i in reversed(range(23)):
            child = SearchNode(str(i), "root", 1, f"node {i}", "details", "failed", 1)
            self.session.nodes[child.id] = child
        self.root.children = [str(i) for i in range(23)]
        self.session.status = "failed"
        self.session.logs = [{"message": str(i)} for i in range(55)]
        with tempfile.TemporaryDirectory() as tmp, patch("search_manager.DB_PATH", Path(tmp) / "views.db"):
            manager = SearchManager(Path(tmp))
            manager._save_session_to_db(self.session)
            for legacy in (False, True):
                if legacy:
                    with closing(sqlite3.connect(Path(tmp) / "views.db")) as db, db:
                        db.execute("DELETE FROM graph_nodes")
                        db.execute("UPDATE sessions SET graph_logs=NULL")
                for key, offset in [(None, 0), ("root", 8), ("root", 999), ("17", 0)]:
                    self.assertEqual(manager.saved_graph_page("test", key, offset),
                                     manager.graph_page(self.session, key, offset))
                    compact = manager.saved_graph_page("test", key, offset, compact=True)
                    self.assertEqual(compact, manager.graph_page(self.session, key, offset, compact=True))
                    self.assertNotIn("details", compact["node"])
                    self.assertNotIn("finalAnswer", compact)
                self.assertEqual(manager.sessions, {})
                self.assertIsNone(manager.saved_graph_page("missing"))
                with self.assertRaises(KeyError):
                    manager.saved_graph_page("test", "missing")

    def test_node_budget_preserves_open_goals(self):
        self.session.budget.max_nodes = 1
        self.manager._search_loop(self.session)
        self.assertEqual(self.session.status, "stopped")
        self.assertEqual(self.session.report["reason"], "Node limit reached")
        self.session.lean.verify.assert_not_called()

    def test_exhausted_subtree(self):
        self.root.status = "expanded"
        for name, parent, status in [("a", "root", "expanded"), ("b", "a", "failed"),
                                     ("c", "root", "pending")]:
            self.session.nodes[name] = SearchNode(name, parent, 1, name, "", status, 1)
            self.session.nodes[parent].children.append(name)
        self.assertEqual(self.manager._select_node(self.session).id, "c")
        self.session.nodes["c"].status = "failed"
        self.assertIsNone(self.manager._select_node(self.session))


class TestSatLemma(unittest.TestCase):
    @unittest.skipUnless(shutil.which("lake"), "Lean toolchain required")
    def test_persisted_proof(self):
        statement = """import Std

theorem cnf_append {Lit : Type} (eval : Lit → Bool) (f g : List (List Lit)) :
    (f ++ g).all (fun c => c.any eval) =
      (f.all (fun c => c.any eval) && g.all (fun c => c.any eval)) := by"""
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            shutil.copy(Path(__file__).resolve().parents[1] / "Lean/lean-toolchain", project)
            (project / "lakefile.toml").write_text('name = "test"\n')
            with patch("search_manager.DB_PATH", project / "test.db"), \
                 patch.object(SearchManager, "_load_search_index"), \
                 patch.dict("os.environ", {"OPENROUTER_API_KEY": ""}):
                manager = SearchManager(project)
                session = manager.create_session(statement)
                session.thread.join(timeout=60)
                self.assertFalse(session.thread.is_alive())
                saved = manager._load_session_from_db(session.id)
                self.assertEqual(saved.status, "completed", saved.logs)
                self.assertTrue(saved.final_answer.startswith(statement + "\n  solve"))


class TestAdaptiveBranches(unittest.TestCase):
    def test_all_distinct_proposals_are_checked_with_their_ideas(self):
        manager = SearchManager.__new__(SearchManager)
        header = "theorem t : True := by"
        node = SearchNode("n", "r", 2, "step", "", "pending", 1, lean_code=header)
        budget = SearchBudget(max_calls=1)
        session = SearchSession("s", header, "running", root_id="r", budget=budget, nodes={"n": node}, lean=Mock())
        manager._generate_tactics = Mock(return_value=[
            {"idea": f"Approach {i}", "tactic": f"step{i}"} for i in range(10)
        ] + ["step1"])
        session.lean.verify.side_effect = [(True, "", "⊢ True")] * 9 + [(False, "unknown tactic", "")]
        manager._expand_node(session, node)
        self.assertEqual(len(node.children), 10)
        self.assertEqual(session.nodes[node.children[8]].name, "Approach 8")
        rejected = session.nodes[node.children[9]]
        self.assertEqual((rejected.status, rejected.details), ("rejected", "unknown tactic"))
        self.assertEqual(session.lean.verify.call_count, 10)
