"""HTTP regressions for statement review and exact verified-proof downloads."""
from contextlib import ExitStack
import hashlib
import importlib
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from search_queue import SearchSettings


class TestProofAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Import the real routes without recovering persisted jobs or touching a DB.
        prior_module = sys.modules.pop("app", None)

        def restore_module():
            sys.modules.pop("app", None)
            if prior_module is not None:
                sys.modules["app"] = prior_module

        cls.addClassCleanup(restore_module)
        with patch("search_manager.SearchManager"), patch("dotenv.load_dotenv"), \
                patch.dict(os.environ, {"ALPHAMATH_REQUIRE_AUTH": "0", "ALPHAMATH_PASSWORD_HASH": ""}):
            cls.module = importlib.import_module("app")
        cls.module.app.config["TESTING"] = True

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.manager = Mock()
        self.manager.settings = SearchSettings()
        self.manager.sessions = {}
        self.manager.create_session.return_value = SimpleNamespace(id="a" * 32)
        stack.enter_context(patch.object(self.module, "search_manager", self.manager))
        self.formalize = stack.enter_context(patch.object(
            self.module, "formalize_problem_statement", side_effect=AssertionError("Unexpected formalization")
        ))
        stack.enter_context(patch("httpx.post", side_effect=AssertionError("Unexpected provider request")))
        self.client = self.module.app.test_client()

    def test_multiple_declarations_and_axioms_are_rejected_before_generation(self):
        malformed = (
            "theorem decoy : True := by trivial\naxiom fabricated : False\ntheorem target : False := by",
            "axiom fabricated : False\ntheorem target : False := by",
            "import Mathlib\ntheorem first : True := by trivial\ntheorem second : True := by",
            "theorem already_closed : True := by\n  trivial",
        )
        for source in malformed:
            with self.subTest(source=source):
                response = self.client.post("/api/session", json={"problem": source})
                self.assertEqual(response.status_code, 422)
                self.assertTrue(response.get_json()["error"])
        self.formalize.assert_not_called()
        self.manager.create_session.assert_not_called()

    def test_reuse_metrics_render_before_any_lean_process_is_started(self):
        from lean_service import LeanCheckService
        service = LeanCheckService(ROOT / "Lean", mode="incremental")
        self.addCleanup(service.close)
        self.manager.lean_service = service
        self.manager.queue.counts.return_value = {"running": 0, "queued": 0}
        response = self.client.get("/api/settings")
        self.assertEqual(response.status_code, 200)
        execution = response.get_json()["leanExecution"]
        self.assertEqual(execution["cache"]["hits"], 0)
        self.assertEqual(execution["workers"], 0)
        self.assertEqual(execution["coldChecks"], 0)
        page = self.client.get("/settings")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Reused Lean work", page.data)
        self.assertIn(b"0 cached results", page.data)

    def test_leading_comments_and_unicode_statement_are_accepted_verbatim(self):
        source = (
            "/- Reviewed statement /- nested comment -/ -/\n"
            "-- Only the proof body will be searched.\n"
            "import Mathlib\n"
            "theorem sample (n : ℕ) : n + 0 = n := by -- open proof"
        )
        response = self.client.post("/api/session", json={"problem": source, "maxCalls": 0})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"sessionId": "a" * 32})
        self.formalize.assert_not_called()
        self.assertEqual(self.manager.create_session.call_args.args[0], source)
        self.assertEqual(self.manager.create_session.call_args.kwargs["budget"].max_calls, 0)

    def test_natural_language_review_filters_and_deduplicates_single_headers(self):
        first = "theorem first : True := by"
        second = "lemma second (n : Nat) : n = n := by"
        third = "example : True := by"
        self.formalize.side_effect = None
        self.formalize.return_value = [
            "axiom unsupported : False\ntheorem bad : False := by",
            first, "  " + first + "  ", None, {"statement": first},
            "theorem finished : True := by trivial", second, third,
            "theorem fourth : 1 = 1 := by",
        ]
        response = self.client.post("/api/session", json={"problem": "Prove a simple identity."})
        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertEqual(result["status"], "review")
        self.assertEqual(result["statements"], [first, second, third])
        self.manager.create_session.assert_not_called()

    def test_review_with_no_supported_statement_returns_422(self):
        self.formalize.side_effect = None
        self.formalize.return_value = [None, "theorem done : True := by trivial"]
        response = self.client.post("/api/session", json={"problem": "Prove something."})
        self.assertEqual(response.status_code, 422)
        self.manager.create_session.assert_not_called()

    def test_download_preserves_exact_utf8_source(self):
        source = ("import Mathlib\n\n-- Проверенный исходник\ntheorem sample (n : ℕ) : n = n := by\n"
                  + "  skip -- Long proof source must remain intact.\n" * 500 + "  rfl")
        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
        self.manager.proof_artifact.return_value = (True, {"leanCode": source, "sha256": digest})
        response = self.client.get("/api/session/example/proof")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, source.encode("utf-8"))
        self.assertEqual(response.content_type, "text/plain; charset=utf-8")
        self.assertEqual(response.headers["Content-Disposition"],
                         f'attachment; filename="alphamath-{digest[:12]}.lean"')
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertTrue(response.cache_control.private)
        self.assertTrue(response.cache_control.no_store)
        self.manager.proof_artifact.assert_called_once_with("example")

    def test_download_distinguishes_unknown_session_and_no_audited_proof(self):
        for exists, expected in ((False, 404), (True, 409)):
            with self.subTest(exists=exists):
                self.manager.proof_artifact.return_value = (exists, None)
                response = self.client.get("/api/session/example/proof")
                self.assertEqual(response.status_code, expected)
                self.assertIsInstance(response.get_json()["error"], str)
                self.assertNotIn("Content-Disposition", response.headers)

    def test_stop_reports_actual_completed_status(self):
        self.manager.stop_session.return_value = True
        self.manager.get_session.return_value = SimpleNamespace(status="completed")
        response = self.client.post("/api/session/example/control", json={"command": "stop"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "completed"})
        self.manager.stop_session.assert_called_once_with("example")

    def test_call_limit_control_targets_the_selected_search(self):
        path = "/api/session/example/control"
        for value in (None, True, 0, "50", 100001):
            with self.subTest(value=value):
                response = self.client.post(path, json={"command": "call-limit", "maxCalls": value})
                self.assertEqual(response.status_code, 422)
        self.manager.update_call_limit.assert_not_called()

        payload = {"command": "call-limit", "maxCalls": 50}
        self.manager.get_session.return_value = None
        self.assertEqual(self.client.post(path, json=payload).status_code, 404)
        task = SimpleNamespace(status="running")
        self.manager.get_session.return_value = task
        self.manager.update_call_limit.return_value = "running"
        response = self.client.post(path, json=payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "running", "maxCalls": 50})
        self.manager.update_call_limit.assert_called_once_with(task, 50)
        self.manager.update_call_limit.side_effect = ValueError("Completed search")
        self.assertEqual(self.client.post(path, json=payload).status_code, 409)

    def test_output_limit_control_targets_the_selected_search(self):
        path = "/api/session/example/control"
        for value in (None, True, 0, "16000", 1000001):
            with self.subTest(value=value):
                payload = {"command": "output-limit", "maxOutputTokens": value}
                self.assertEqual(self.client.post(path, json=payload).status_code, 422)
        self.manager.update_output_limit.assert_not_called()
        task = SimpleNamespace(status="running")
        self.manager.get_session.return_value = task
        self.manager.update_output_limit.return_value = "running"
        payload = {"command": "output-limit", "maxOutputTokens": 16000}
        response = self.client.post(path, json=payload)
        self.assertEqual(response.get_json(), {"status": "running", "maxOutputTokens": 16000})
        self.manager.update_output_limit.assert_called_once_with(task, 16000)


if __name__ == "__main__":
    unittest.main()
