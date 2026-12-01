import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from openrouter_client import OpenRouterClient, PermanentProviderError, TransientProviderError
from research import SearchBudget, active_budget


class TestResponsesClient(unittest.TestCase):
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

    def test_long_proof_is_attached_verbatim(self):
        from llm_prompts import explain_proof_to_human
        code = "theorem big : True := by\n" + "  skip\n" * 8000 + "  trivial"
        with patch("llm_prompts._client") as client:
            client.return_value.chat.return_value = "Explanation"
            answer = explain_proof_to_human("Prove True", code)
        prompt = client.return_value.chat.call_args.args[0][-1]["content"]
        self.assertLess(len(prompt), 17000)
        self.assertIn("middle of proof omitted", prompt)
        self.assertIn(code, answer)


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
