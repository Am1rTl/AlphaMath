import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from openrouter_client import (OpenRouterClient, OutputLimitReached, PermanentProviderError, ProviderReadTimeout,
                               TransientProviderError, available_models)
from generation_limits import GenerationSlots, spare_proposal
from research import BudgetExceeded, SearchBudget, active_budget


class TestResponsesClient(unittest.TestCase):
    @patch.dict(os.environ, {"LLM_WIRE_API": "chat_completions", "LLM_TACTIC_FULL_OUTPUT": "1"})
    @patch("openrouter_client.httpx.post")
    def test_chat_tactics_can_start_with_full_output_allowance(self, post):
        post.return_value = httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
        token = active_budget.set(SearchBudget(max_output_tokens=8192))
        try:
            self.assertEqual(OpenRouterClient(api_key="test").chat([], retry_read_timeout=False), "ok")
        finally:
            active_budget.reset(token)
        self.assertEqual(post.call_args.kwargs["json"]["max_tokens"], 8192)

    @patch.dict(os.environ, {"LLM_WIRE_API": "chat_completions", "LLM_TACTIC_FULL_OUTPUT": "1"})
    @patch("openrouter_client.httpx.post")
    def test_truncation_reports_requested_and_provider_counted_output(self, post):
        post.return_value = httpx.Response(200, json={
            "choices": [{"finish_reason": "length"}],
            "usage": {"completion_tokens": 8192, "total_tokens": 9200},
        })
        token = active_budget.set(SearchBudget(max_output_tokens=16000))
        try:
            with self.assertRaisesRegex(OutputLimitReached, "requested 16000 output tokens, provider reported 8192"):
                OpenRouterClient(api_key="test").chat([], retry_read_timeout=False)
        finally:
            active_budget.reset(token)
        post.assert_called_once()

    @patch.dict(os.environ, {"LLM_WIRE_API": "responses", "LLM_RESPONSES_TIMEOUT_SECONDS": "180"})
    @patch("openrouter_client.httpx.post")
    def test_long_responses_preserve_preview_and_attempt_deadlines(self, post):
        post.return_value = httpx.Response(200, json={"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]})
        for seconds, lower, upper in [(300, 180, 180), (70, 69, 70), (45, 44, 45)]:
            with self.subTest(seconds=seconds):
                budget = SearchBudget(max_seconds=seconds, max_calls=1, reasoning_effort="xhigh")
                token = active_budget.set(budget)
                try:
                    self.assertEqual(OpenRouterClient(api_key="test").chat([]), "ok")
                finally:
                    active_budget.reset(token)
                timeout = post.call_args.kwargs["timeout"]
                self.assertGreaterEqual(timeout.read, lower)
                self.assertLessEqual(timeout.read, upper)
                self.assertEqual(timeout.connect, 10)
                self.assertEqual(budget.calls, 1)

    @patch.dict(os.environ, {"LLM_WIRE_API": "responses", "LLM_RESPONSES_TIMEOUT_SECONDS": "120"})
    @patch("openrouter_client.httpx.post", side_effect=httpx.ReadTimeout("private provider details"))
    def test_read_timeout_reports_its_limit_without_provider_details(self, post):
        token = active_budget.set(SearchBudget(max_calls=1))
        try:
            with self.assertRaisesRegex(TransientProviderError, r"^Provider read timed out after 120s"):
                OpenRouterClient(api_key="test").chat([])
        finally:
            active_budget.reset(token)
        post.assert_called_once()

    @patch.dict(os.environ, {"LLM_WIRE_API": "responses", "OPENROUTER_API_KEY": "test"})
    @patch("openrouter_client.time.sleep")
    @patch("openrouter_client.httpx.post", side_effect=httpx.ReadTimeout("details"))
    def test_background_tactic_read_timeout_can_move_on_without_resubmitting(self, post, sleep):
        from llm_prompts import generate_next_tactic
        token = active_budget.set(SearchBudget(max_calls=3, reasoning_effort="xhigh"))
        try:
            with self.assertRaises(ProviderReadTimeout):
                generate_next_tactic("⊢ True", "theorem true_test : True := by")
        finally:
            active_budget.reset(token)
        post.assert_called_once()
        self.assertNotIn("retry_read_timeout", post.call_args.kwargs["json"])
        self.assertEqual(post.call_args.kwargs["json"]["reasoning"], {"effort": "xhigh"})
        sleep.assert_not_called()

    @patch.dict(os.environ, {"LLM_WIRE_API": "responses", "LLM_RESPONSES_TIMEOUT_SECONDS": "180"})
    @patch("openrouter_client.httpx.post")
    def test_late_tactic_request_is_deferred_before_spending_a_call(self, post):
        budget = SearchBudget(max_calls=2, max_seconds=300, reasoning_effort="high", started=time.monotonic() - 275)
        token = active_budget.set(budget)
        try:
            with self.assertRaisesRegex(BudgetExceeded, "deferring model requests"):
                OpenRouterClient(api_key="test").chat([], retry_read_timeout=False)
        finally:
            active_budget.reset(token)
        self.assertEqual(budget.calls, 0)
        post.assert_not_called()

    @patch("openrouter_client.time.sleep")
    @patch("openrouter_client.httpx.post")
    def test_preview_and_chat_can_retry_a_read_timeout(self, post, sleep):
        for wire in ("responses", "chat_completions"):
            with self.subTest(wire=wire), patch.dict(os.environ, {"LLM_WIRE_API": wire}):
                success = ({"status": "completed", "output": [
                    {"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]}
                    if wire == "responses" else {"choices": [{"message": {"content": "ok"}}]})
                post.side_effect = [httpx.ReadTimeout("details"), httpx.Response(200, json=success)]
                budget = SearchBudget(max_calls=2, max_seconds=45)
                token = active_budget.set(budget)
                try:
                    self.assertEqual(OpenRouterClient(api_key="test").chat(
                        [], retry_read_timeout=(wire == "responses")), "ok")
                finally:
                    active_budget.reset(token)
                self.assertEqual(budget.calls, 2)

    @patch.dict(os.environ, {"LLM_WIRE_API": "responses"})
    @patch("openrouter_client.httpx.post")
    def test_waiting_for_provider_slot_respects_round_budget(self, post):
        slots = GenerationSlots()
        budget = SearchBudget(max_calls=1, max_seconds=0.02)
        with slots.slot(), patch("openrouter_client.provider_slots", slots):
            token = active_budget.set(budget)
            try:
                with self.assertRaises(BudgetExceeded):
                    OpenRouterClient(api_key="test").chat([])
            finally:
                active_budget.reset(token)
            self.assertEqual(len(slots.waiting), 0)
        self.assertEqual(budget.calls, 0)
        post.assert_not_called()

    @patch.dict(os.environ, {"LLM_WIRE_API": "responses"})
    @patch("openrouter_client.httpx.post")
    def test_json_output_and_usage(self, post):
        post.return_value = httpx.Response(200, json={
            "status": "completed",
            "output": [{"type": "reasoning"}, {"type": "message", "content": [
                {"type": "output_text", "text": '{"ok":true}'}]}],
            "usage": {"total_tokens": 15},
        })
        client = OpenRouterClient(api_key="test", base_url="http://localhost/v1/", model="test")
        budget = SearchBudget(max_calls=1)
        token = active_budget.set(budget)
        try:
            self.assertEqual(client.chat_json([{"role": "user", "content": "Return JSON"}]), {"ok": True})
        finally:
            active_budget.reset(token)
        self.assertEqual(post.call_args.args[0], "http://localhost/v1/responses")
        self.assertEqual(post.call_args.kwargs["json"]["text"]["format"]["type"], "json_object")
        self.assertEqual((budget.calls, budget.tokens), (1, 15))

    @patch.dict(os.environ, {"LLM_WIRE_API": "responses", "LLM_MAX_OUTPUT_TOKENS": "8192"})
    @patch("openrouter_client.httpx.post")
    def test_truncated_output_retries_once_and_counts_both_calls(self, post):
        post.side_effect = [
            httpx.Response(200, json={"status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"}, "usage": {"total_tokens": 2100}}),
            httpx.Response(200, json={"status": "completed", "usage": {"total_tokens": 3000},
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "done"}]}]}),
        ]
        budget = SearchBudget(max_calls=2)
        token = active_budget.set(budget)
        try:
            self.assertEqual(OpenRouterClient(api_key="test").chat([]), "done")
        finally:
            active_budget.reset(token)
        self.assertEqual([c.kwargs["json"]["max_output_tokens"] for c in post.call_args_list], [2048, 8192])
        self.assertEqual((budget.calls, budget.tokens), (2, 5100))

    @patch.dict(os.environ, {"LLM_WIRE_API": "responses"})
    @patch("openrouter_client.httpx.post")
    def test_session_output_ceiling_reaches_provider(self, post):
        post.return_value = httpx.Response(200, json={"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]})
        token = active_budget.set(SearchBudget(max_output_tokens=128))
        try:
            self.assertEqual(OpenRouterClient(api_key="test").chat([]), "ok")
            self.assertEqual(post.call_args.kwargs["json"]["max_output_tokens"], 128)
        finally:
            active_budget.reset(token)

    @patch.dict(os.environ, {"LLM_WIRE_API": "responses"})
    @patch("openrouter_client.httpx.post")
    def test_long_reasoning_sends_full_token_budget_unless_explicitly_capped(self, post):
        post.return_value = httpx.Response(200, json={"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]})
        for effort, retry_timeout in (("xhigh", True), ("max", True), ("ultra", True), ("high", False)):
            with self.subTest(effort=effort):
                token = active_budget.set(SearchBudget(max_output_tokens=8192, reasoning_effort=effort))
                try:
                    client = OpenRouterClient(api_key="test")
                    self.assertEqual(client.chat([], retry_read_timeout=retry_timeout), "ok")
                    self.assertEqual(post.call_args.kwargs["json"]["max_output_tokens"], 8192)
                    self.assertEqual(client.chat([], max_tokens=1024), "ok")
                    self.assertEqual(post.call_args.kwargs["json"]["max_output_tokens"], 1024)
                finally:
                    active_budget.reset(token)

    def test_explanation_is_separate_and_long_prompt_is_bounded(self):
        from llm_prompts import explain_proof_to_human
        code = "theorem big : True := by\n" + "  skip\n" * 8000 + "  trivial"
        with patch("llm_prompts._client") as client:
            client.return_value.chat.return_value = "Explanation"
            answer = explain_proof_to_human("Prove True", code)
        prompt = client.return_value.chat.call_args.args[0][-1]["content"]
        self.assertLess(len(prompt), 17000)
        self.assertIn("middle of proof omitted", prompt)
        self.assertEqual(answer, "Explanation")


    def test_generation_options_use_provider_wire_names(self):
        for wire in ("responses", "chat_completions"):
            with self.subTest(wire=wire), patch.dict(os.environ, {"LLM_WIRE_API": wire}), \
                    patch("openrouter_client.httpx.post") as post:
                response = ({"status": "completed", "output": [{"type": "message",
                             "content": [{"type": "output_text", "text": "ok"}]}]} if wire == "responses"
                            else {"choices": [{"message": {"content": "ok"}}]})
                post.return_value = httpx.Response(200, json=response)
                budget = SearchBudget(model="test", reasoning_effort="high", service_tier="priority")
                token = active_budget.set(budget)
                try:
                    self.assertEqual(OpenRouterClient(api_key="test").chat([]), "ok")
                finally:
                    active_budget.reset(token)
                sent = post.call_args.kwargs["json"]
                self.assertEqual(sent["service_tier"], "priority")
                if wire == "responses":
                    self.assertEqual(sent["reasoning"], {"effort": "high"})
                else:
                    self.assertEqual(sent["reasoning_effort"], "high")

    @patch.dict(os.environ, {"LLM_WIRE_API": "responses"})
    @patch("openrouter_client.time.sleep")
    @patch("openrouter_client.httpx.post")
    def test_transient_retries_and_retry_after(self, post, sleep):
        post.side_effect = [
            httpx.ConnectError("unavailable"),
            httpx.Response(429, headers={"Retry-After": "5"}),
            httpx.Response(200, json={"status": "completed", "output": [
                {"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]}),
        ]
        budget = SearchBudget(max_calls=3)
        token = active_budget.set(budget)
        try:
            self.assertEqual(OpenRouterClient(api_key="test").chat([]), "ok")
        finally:
            active_budget.reset(token)
        self.assertEqual(budget.calls, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(sleep.call_args.args[0], 5)

    @patch.dict(os.environ, {"LLM_WIRE_API": "responses"})
    @patch("openrouter_client.time.sleep")
    @patch("openrouter_client.httpx.post")
    def test_retries_obey_call_budget_and_skip_permanent_errors(self, post, sleep):
        for status, error in [(503, TransientProviderError), (401, PermanentProviderError)]:
            with self.subTest(status=status):
                post.return_value = httpx.Response(status, json={"error": {}})
                budget = SearchBudget(max_calls=1 if status == 503 else 3)
                token = active_budget.set(budget)
                try:
                    with self.assertRaises(error):
                        OpenRouterClient(api_key="test").chat([])
                finally:
                    active_budget.reset(token)
                self.assertEqual(budget.calls, 1)
        sleep.assert_not_called()

    @patch.dict(os.environ, {"LLM_WIRE_API": "chat_completions", "LLM_CHAT_TIMEOUT_SECONDS": "600",
                            "OPENROUTER_BASE_URL": "https://primary.example/v1/",
                            "OPENROUTER_FALLBACK_BASE_URL": "https://mirror.example/v1/"})
    @patch("openrouter_client.time.sleep")
    @patch("openrouter_client.httpx.post")
    def test_chat_read_timeout_fails_over_for_a_background_tactic(self, post, sleep):
        post.side_effect = [
            httpx.ReadTimeout("primary timeout"),
            httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}],
                                      "usage": {"total_tokens": 15}}),
        ]
        budget = SearchBudget(max_calls=2, max_seconds=1800)
        token = active_budget.set(budget)
        spare = spare_proposal.set(True)
        try:
            self.assertEqual(OpenRouterClient(api_key="test").chat([], retry_read_timeout=False), "ok")
        finally:
            spare_proposal.reset(spare)
            active_budget.reset(token)
        self.assertEqual([call.args[0] for call in post.call_args_list], [
            "https://primary.example/v1/chat/completions",
            "https://mirror.example/v1/chat/completions",
        ])
        self.assertEqual([call.kwargs["timeout"].read for call in post.call_args_list], [600, 600])
        self.assertEqual((budget.calls, budget.tokens), (2, 15))
        sleep.assert_called_once()

    @patch.dict(os.environ, {"LLM_WIRE_API": "chat_completions", "LLM_CHAT_TIMEOUT_SECONDS": "600"})
    @patch("openrouter_client.httpx.post")
    def test_configured_chat_does_not_consume_a_call_at_the_end_of_an_attempt(self, post):
        budget = SearchBudget(max_seconds=1800, started=time.monotonic() - 1500)
        token = active_budget.set(budget)
        try:
            with self.assertRaisesRegex(BudgetExceeded, "deferring model requests"):
                OpenRouterClient(api_key="test").chat([], retry_read_timeout=False)
        finally:
            active_budget.reset(token)
        self.assertEqual(budget.calls, 0)
        post.assert_not_called()

    @patch.dict(os.environ, {"LLM_WIRE_API": "chat_completions",
                            "OPENROUTER_FALLBACK_BASE_URL": "https://mirror.example/v1"})
    @patch("openrouter_client.time.sleep")
    @patch("openrouter_client.httpx.post", return_value=httpx.Response(401))
    def test_invalid_key_does_not_send_a_request_to_the_mirror(self, post, sleep):
        with self.assertRaises(PermanentProviderError):
            OpenRouterClient(api_key="test", base_url="https://primary.example/v1").chat([])
        self.assertEqual(post.call_args.args[0], "https://primary.example/v1/chat/completions")
        post.assert_called_once()
        sleep.assert_not_called()

    @patch.dict(os.environ, {"OPENROUTER_BASE_URL": "https://primary.example/v1",
                            "OPENROUTER_FALLBACK_BASE_URL": "https://mirror.example/v1"})
    @patch("openrouter_client.httpx.get")
    def test_model_catalog_falls_back_to_the_mirror(self, get):
        get.side_effect = [
            httpx.Response(503, request=httpx.Request("GET", "https://primary.example/v1/models")),
            httpx.Response(200, request=httpx.Request("GET", "https://mirror.example/v1/models"),
                           json={"data": [{"id": "test"}]}),
        ]
        self.assertEqual(available_models(), ["test"])
        self.assertEqual([call.args[0] for call in get.call_args_list], [
            "https://primary.example/v1/models", "https://mirror.example/v1/models",
        ])
