import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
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
