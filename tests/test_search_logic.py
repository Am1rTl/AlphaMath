from contextlib import closing
import sqlite3
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from research import BudgetExceeded, SearchBudget
from openrouter_client import TransientProviderError
from generation_limits import GenerationSlots
from lean_limits import LeanSlots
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

    @patch("search_manager.formalize_problem_statement")
    def test_duplicate_and_width_limit(self, formalize):
        first = "theorem a : True := by"
        second = "theorem b : True := by"
        formalize.return_value = [f" {first} ", first, second, "theorem c : True := by"]
        self.root.details = "A natural language problem"
        self.session.lean.verify.return_value = (False, "error", "")
        self.manager._expand_node(self.session, self.root)
        checks = [call.args[0] for call in self.session.lean.verify.call_args_list]
        self.assertCountEqual(checks, [f"import Mathlib\n\n{first}\n  skip", f"import Mathlib\n\n{second}\n  skip"])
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
        self.assertEqual(first["problem"], self.session.problem)
        self.assertEqual(len(first["children"]), 8)
        self.assertNotIn("details", first["children"][0])
        last = self.manager.graph_page(self.session, offset=4992)
        self.assertEqual(last["children"][-1]["id"], "4999")
        leaf = self.manager.graph_page(self.session, "4999")
        self.assertNotIn("problem", leaf)
        self.assertEqual(leaf["parent"], "root")
        self.assertEqual(leaf["node"]["details"], "private detail")

    def test_overview_pages_match_live_checkpoint_and_legacy_storage(self):
        for i in range(150):
            child = SearchNode(str(i), "root", 1, "long idea " * 100, "private detail", "pending", 1)
            self.root.children.append(child.id)
            self.session.nodes[child.id] = child
        self.session.status = "paused"
        with tempfile.TemporaryDirectory() as tmp, patch("search_manager.DB_PATH", Path(tmp) / "views.db"):
            manager = SearchManager(Path(tmp))
            manager.sessions["test"] = self.session
            first = manager.graph_overview("test", 0)
            tail = manager.graph_overview("test", first["nextOffset"])
            self.assertIsNone(tail["nextOffset"])
            self.assertEqual(len(first["nodes"]), 128)
            self.assertEqual([n["id"] for n in first["nodes"] + tail["nodes"]], list(self.session.nodes))
            self.assertEqual(set(first["nodes"][1]), {"id", "parent", "name", "status"})
            self.assertEqual(len(first["nodes"][1]["name"]), 180)
            manager._save_session_to_db(self.session)
            manager.sessions.clear()
            for legacy in (False, True):
                if legacy:
                    with closing(sqlite3.connect(Path(tmp) / "views.db")) as db, db:
                        db.execute("DELETE FROM graph_nodes")
                self.assertEqual(manager.graph_overview("test", 0), first)
                self.assertEqual(manager.graph_overview("test", first["nextOffset"]), tail)
                self.assertEqual(manager.sessions, {})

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
                    self.assertNotIn("problem", compact)
                    self.assertNotIn("details", compact["node"])
                    self.assertNotIn("finalAnswer", compact)
                self.assertEqual(manager.sessions, {})
                self.assertIsNone(manager.saved_graph_page("missing"))
                with self.assertRaises(KeyError):
                    manager.saved_graph_page("test", "missing")

    def test_inspector_recovers_old_tactic_and_retains_full_new_idea(self):
        tactic = "obtain ⟨p, hpB, hpGood, hpCoprime⟩ := h_admissible 2 (by decide) B"
        idea = "Apply admissibility at the chosen modulus. " * 7
        self.root.lean_code = self.header
        labels = (tactic[:40] + "...", idea.strip())
        for i, label in enumerate(labels):
            child = SearchNode(str(i), "root", 1, label, "⊢ False", "pending", 1,
                               lean_code=self.header + "\n  " + tactic + "\n    exact hpGood")
            self.root.children.append(child.id)
            self.session.nodes[child.id] = child
        self.session.status = "paused"
        with tempfile.TemporaryDirectory() as tmp, patch("search_manager.DB_PATH", Path(tmp) / "views.db"):
            manager = SearchManager(Path(tmp))
            manager._save_session_to_db(self.session)
            readers = [lambda key: manager.graph_page(self.session, key),
                       lambda key: manager.saved_graph_page("test", key)]
            for indexed in (True, False):
                if not indexed:
                    with closing(sqlite3.connect(Path(tmp) / "views.db")) as db, db:
                        db.execute("DELETE FROM graph_nodes")
                for read in readers:
                    for key, description in (("0", ""), ("1", idea.strip())):
                        node = read(key)["node"]
                        self.assertEqual(node["stepCode"], tactic + "\n  exact hpGood")
                        self.assertEqual(node["description"], description)
                    summaries = read("root")["children"]
                    self.assertLessEqual(len(summaries[1]["name"]), 180)
                    self.assertNotIn("stepCode", summaries[0])
                    self.assertNotIn("description", summaries[1])

    def test_node_budget_preserves_open_goals(self):
        self.session.budget.max_nodes = 1
        self.manager._search_loop(self.session)
        self.assertEqual(self.session.status, "stopped")
        self.assertEqual(self.session.report["reason"], "Node limit reached")
        self.session.lean.verify.assert_not_called()

    def test_provider_timeout_uses_another_open_goal_in_the_same_attempt(self):
        self.root.status = "expanded"
        for name in ("slow", "ready"):
            self.session.nodes[name] = SearchNode(
                name, "root", 2, name, "", "pending", 1,
                lean_code="theorem t : True := by", goal_state="⊢ True")
            self.root.children.append(name)
        seen = []

        def expand(session, node):
            seen.append(node.id)
            if node.id == "slow":
                raise TransientProviderError("Provider read timed out")
            session.stop_event.set()

        with patch.object(self.manager, "_expand_node", side_effect=expand), \
                patch("search_manager.provider_slots", GenerationSlots(1)):
            self.manager._search_loop(self.session)
        self.assertEqual(seen, ["slow", "ready"])
        self.assertEqual(self.session.nodes["slow"].status, "pending")
        self.assertEqual(self.session.report["lastProviderGoal"], "slow")

    def test_exhausted_frontier_reopens_distinct_branches_with_saved_history(self):
        self.root.status = "failed"
        first = SearchNode("a", "root", 1, "a", "", "failed", 1, goal_state="⊢ A")
        sibling = SearchNode("b", "root", 1, "b", "", "failed", 1, goal_state="⊢ B")
        deep = SearchNode("deep", "a", 2, "deep", "", "failed", 1, goal_state="⊢ C", tried=["simp"])
        first.children.append(deep.id)
        self.root.children.extend([first.id, sibling.id])
        self.session.nodes.update({node.id: node for node in (first, sibling, deep)})
        self.session.report.update(maxAttempts=0, usage=self.session.budget.snapshot())
        with patch("search_manager.provider_slots", GenerationSlots(3)):
            self.assertTrue(self.manager._retry_attempt(self.session))
        self.assertEqual(self.session.status, "queued")
        self.assertEqual((self.root.status, first.status, sibling.status, deep.status),
                         ("expanded", "expanded", "pending", "pending"))
        self.assertEqual(deep.tried, ["simp"])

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
        session.report.update(usage=budget.snapshot(), model="test")
        # Older checkpoints omitted beamWidth. Restoring one still allows all candidates.
        manager._restore_budget(session)
        full_idea = "Use admissibility for this modulus. " * 7
        manager._generate_tactics = Mock(return_value=[[
            {"idea": full_idea if i == 9 else f"Approach {i}", "tactic": f"step{i}"} for i in range(10)
        ] + ["step1"]])
        session.lean.verify.side_effect = lambda text, timeout: (
            (False, "unknown tactic", "") if text.endswith("step9") else (True, "", "⊢ True"))
        manager._expand_node(session, node)
        self.assertEqual(len(node.children), 10)
        self.assertEqual(session.nodes[node.children[8]].name, "Approach 8")
        rejected = session.nodes[node.children[9]]
        self.assertEqual(rejected.name, full_idea.strip())
        self.assertEqual((rejected.status, rejected.details), ("rejected", "unknown tactic"))
        self.assertEqual(session.lean.verify.call_count, 10)


class TestLeanDiagnostics(unittest.TestCase):
    def setUp(self):
        self.manager = SearchManager.__new__(SearchManager)
        self.node = SearchNode("n", None, 2, "step", "", "pending", 1,
                               lean_code="theorem t (h : True) : True := by", goal_state="⊢ True")
        self.session = SearchSession("s", "", "running", root_id="n", nodes={"n": self.node},
                                     lean=Mock(), budget=SearchBudget(max_calls=1))
        self.manager._generate_tactics = Mock(return_value=[["simplify", "exact?"]])

    def test_slow_check_retried_once_other_proposals_still_run(self):
        self.session.lean.verify.side_effect = lambda text, timeout: (
            (False, "Lean check timed out", "") if text.endswith("simplify") else (True, "", "⊢ True"))
        self.manager._expand_node(self.session, self.node)
        self.assertEqual(self.session.lean.verify.call_count, 3)
        statuses = [self.session.nodes[c].status for c in self.node.children]
        self.assertEqual(statuses, ["timed_out", "pending"])
        self.assertEqual(self.manager._select_node(self.session).status, "pending")

    def test_deadline_preserves_proposal_for_next_round(self):
        self.session.report.update(maxAttempts=0, attempt=2)
        self.session.budget.started -= 280
        self.session.lean.verify.return_value = (False, "Lean check timed out", "")
        with self.assertRaises(BudgetExceeded):
            self.manager._expand_node(self.session, self.node)
        self.assertFalse(self.node.children)
        self.assertEqual(self.node.proposals[0]["tactic"], "simplify")
        self.assertNotIn("_leanRetries", self.node.proposals[0])
        self.session.budget = SearchBudget(max_calls=1)
        self.session.lean.verify.return_value = (True, "", "⊢ True")
        self.manager._expand_node(self.session, self.node)
        retried = [call for call in self.session.lean.verify.call_args_list if call.args[0].endswith("simplify")]
        self.assertEqual(len(retried), 2)
        self.assertEqual(len(self.node.children), 2)
        self.manager._generate_tactics.assert_called_once()

    def test_longer_timeout_reaches_initial_check_and_retry(self):
        self.session.lean_check_seconds = 120
        self.session.lean.verify.side_effect = [(False, "Lean check timed out", ""),
                                                (True, "Open goals", "⊢ True")]
        proposal = {"tactic": "solve_step"}
        self.node.proposals = [proposal]
        checked = self.manager._initial_lean_check(self.session, self.node, proposal)
        self.manager._commit_lean_check(self.session, self.node, *checked)
        self.assertEqual([call.kwargs["timeout"] for call in self.session.lean.verify.mock_calls], [120, 120])

    @patch("search_manager.lean_slots", LeanSlots(3))
    def test_sibling_checks_overlap_and_preserve_budget_and_order(self):
        both = threading.Barrier(2)
        second_done = threading.Event()
        self.session.budget.max_nodes = 3  # Root plus two siblings in this round.
        self.manager._generate_tactics.return_value = [["slow", "fast", "later"]]
        def verify(text, timeout):
            both.wait(timeout=3)
            if text.endswith("slow"):
                self.assertTrue(second_done.wait(3))
            else:
                second_done.set()
            return True, "", "⊢ True"
        self.session.lean.verify.side_effect = verify
        with self.assertRaisesRegex(BudgetExceeded, "Node limit"):
            self.manager._expand_node(self.session, self.node)
        self.assertEqual(self.session.lean.verify.call_count, 2)
        self.assertEqual([self.session.nodes[c].name for c in self.node.children], ["slow", "fast"])
        self.assertEqual([p["tactic"] for p in self.node.proposals], ["later"])

    @patch("search_manager.lean_slots", LeanSlots(2))
    def test_free_lean_slot_is_reused_before_slow_sibling_finishes(self):
        later_started = threading.Event()
        self.manager._generate_tactics.return_value = [["slow", "fast", "later"]]

        def verify(text, timeout):
            if text.endswith("slow"):
                self.assertTrue(later_started.wait(3))
            if text.endswith("later"):
                later_started.set()
            return True, "", "⊢ True"

        self.session.lean.verify.side_effect = verify
        self.manager._expand_node(self.session, self.node)
        self.assertEqual([self.session.nodes[key].name for key in self.node.children],
                         ["slow", "fast", "later"])

    def test_legacy_recovery_is_idempotent(self):
        syntax = "have hav\u200b\u200boid := h"
        for id, tactic, diag in [("s", syntax, "expected token"), ("t", "slow", "Lean check timed out")]:
            leaf = SearchNode(id, self.node.id, 3, "idea", diag, "rejected", 0,
                              lean_code=self.node.lean_code + "\n  " + tactic)
            self.node.children.append(id)
            self.node.tried.append(tactic)
            self.session.nodes[id] = leaf
        for _ in range(2):
            self.manager._recover_inconclusive_checks(self.session)
        self.assertEqual([p["tactic"] for p in self.node.proposals], ["have havoid := h", "slow"])
        self.assertEqual(self.session.nodes["t"].status, "timed_out")
        self.assertEqual(self.node.tried, [syntax])
        self.assertEqual(self.manager._clean_tactic('exact "a\u200bb"'), 'exact "a\u200bb"')
