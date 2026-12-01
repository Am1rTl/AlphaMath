import json
import logging
import math
import os
import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional

import httpx

from generation_limits import provider_slots, spare_proposal
from research import BudgetExceeded, active_budget


REASONING_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")
SERVICE_TIERS = ("default", "priority")
TRANSIENT_CODES = (408, 409, 425, 429)


def default_model():
    return os.getenv("OPENROUTER_MODEL", "google/gemini-2.5-flash-lite-preview-09-2025")


def available_models():
    base = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
    key = os.getenv("OPENROUTER_API_KEY")
    response = httpx.get(base.rstrip("/") + "/models", timeout=5,
                         headers={"Authorization": "Bearer " + key} if key else {})
    response.raise_for_status()
    return sorted({item["id"] for item in response.json()["data"] if isinstance(item.get("id"), str)})


class OpenRouterError(Exception):
    """Provider request failed."""


class PermanentProviderError(OpenRouterError):
    """Credentials, model, parameters or request content require a change."""


class TransientProviderError(OpenRouterError):
    def __init__(self, message, retry_after=0):
        super().__init__(message)
        self.retry_after = retry_after


class ProviderReadTimeout(TransientProviderError):
    """The provider failed to produce a response before the read deadline."""


class OutputLimitReached(OpenRouterError):
    """Provider explicitly stopped generating because its output allowance was used."""


def retry_after_seconds(response):
    value = response.headers.get("Retry-After")
    if not value:
        return 0
    try:
        return max(0, int(value))
    except ValueError:
        try:
            until = parsedate_to_datetime(value)
            return max(0, (until - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return 0


class OpenRouterClient:
    """OpenAI-compatible Responses and Chat Completions transports."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        model: Optional[str] = None,
        site_url: Optional[str] = None,
        app_name: Optional[str] = None,
        base_url: Optional[str] = None,
    ) -> None:
        self.api_key = api_key or os.getenv("OPENROUTER_API_KEY")
        budget = active_budget.get()
        self.model = model or (budget.model if budget else "") or default_model()
        self.site_url = site_url or os.getenv("OPENROUTER_SITE_URL", "https://example.com")
        self.app_name = app_name or os.getenv("OPENROUTER_APP_NAME", "MathAG Agent")
        self.base_url = base_url or os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
        self.wire_api = os.getenv("LLM_WIRE_API", "chat_completions")
        if not self.api_key:
            raise PermanentProviderError("OPENROUTER_API_KEY is not set")
        if self.wire_api not in {"responses", "chat_completions"}:
            raise PermanentProviderError("LLM_WIRE_API must be chat_completions or responses")

    def _post(self, path, payload, headers, budget, *, tactic_request=False):
        request_limit = 45
        if budget and path == "/responses":
            try:
                request_limit = float(os.getenv("LLM_RESPONSES_TIMEOUT_SECONDS", "180"))
            except ValueError:
                request_limit = 0
            if not math.isfinite(request_limit) or request_limit <= 0:
                raise PermanentProviderError("LLM_RESPONSES_TIMEOUT_SECONDS must be a positive number")
        minimum_time = 0
        if budget and path == "/responses" and tactic_request:
            expected_time = 70 if budget.reasoning_effort in {"high", "xhigh", "max", "ultra"} else 45
            minimum_time = min(expected_time, request_limit, budget.max_seconds / 2)
        try:
            with provider_slots.slot(timeout=budget.remaining() if budget else None):
                read_timeout = budget.before_model(request_limit, minimum_time=minimum_time) if budget else request_limit
                connect_timeout = min(10, read_timeout)
                timeout = httpx.Timeout(read_timeout, connect=connect_timeout, write=connect_timeout,
                                        pool=connect_timeout)
                response = httpx.post(self.base_url.rstrip("/") + path, json=payload,
                                      headers=headers, timeout=timeout)
        except TimeoutError as exc:
            raise BudgetExceeded(str(exc)) from exc
        except httpx.ReadTimeout as exc:
            raise ProviderReadTimeout(
                f"Provider read timed out after {read_timeout:g}s (ReadTimeout)"
            ) from exc
        except httpx.TransportError as exc:
            raise TransientProviderError(f"Provider connection failed ({type(exc).__name__})") from exc
        if response.status_code in TRANSIENT_CODES or response.status_code >= 500:
            raise TransientProviderError(f"Provider returned HTTP {response.status_code}",
                                         retry_after_seconds(response))
        if not response.is_success:
            # Raw error bodies can include prompts or other sensitive material.
            try:
                error = response.json().get("error") or {}
                code = error.get("code") if isinstance(error, dict) else None
            except (ValueError, AttributeError):
                code = None
            if code in ("context_length_exceeded", "context_window_exceeded"):
                raise PermanentProviderError(f"{self.model}: provider context window exceeded")
            hints = {400: "Check model settings and input", 401: "Check API credentials",
                     403: "Access denied", 404: "Check model and endpoint",
                     422: "Check model settings and input"}
            hint = hints.get(response.status_code, "Request rejected")
            raise PermanentProviderError(f"{self.model}: HTTP {response.status_code}. {hint}")
        try:
            result = response.json()
            if isinstance(result, dict):
                return result
        except ValueError:
            pass
        raise TransientProviderError("Provider returned an invalid JSON response")

    def _request(self, messages, max_tokens, *, tactic_request=False, **kwargs):
        budget = active_budget.get()
        is_responses = self.wire_api == "responses"
        headers = {"Authorization": "Bearer " + self.api_key}
        if not is_responses:
            headers.update({"HTTP-Referer": self.site_url, "X-Title": self.app_name})
        headers.update(kwargs.pop("extra_headers", {}))
        extra = kwargs.pop("extra_body", {})
        payload = {"model": kwargs.pop("model", self.model), **kwargs}
        if budget and budget.reasoning_effort:
            if is_responses:
                payload["reasoning"] = {"effort": budget.reasoning_effort}
            else:
                payload["reasoning_effort"] = budget.reasoning_effort
        if budget and budget.service_tier:
            payload["service_tier"] = budget.service_tier
        if is_responses:
            payload.update(input=messages, store=False, max_output_tokens=max_tokens)
            if "response_format" in payload:
                payload["text"] = {"format": payload.pop("response_format")}
            path = "/responses"
        else:
            payload.update(messages=messages, max_tokens=max_tokens)
            path = "/chat/completions"
        result = self._post(path, {**payload, **extra}, headers, budget, tactic_request=tactic_request)
        usage = result.get("usage") or {}
        if budget and isinstance(usage, dict):
            budget.record_usage(usage.get("total_tokens") or 0, usage.get("cost"))
        if is_responses:
            if (result.get("status") == "incomplete" and
                    (result.get("incomplete_details") or {}).get("reason") == "max_output_tokens"):
                raise OutputLimitReached(f"{self.model}: response exceeded {max_tokens} output tokens")
            if result.get("status") != "completed":
                code = (result.get("error") or {}).get("code")
                if code in ("server_error", "rate_limit_exceeded"):
                    raise TransientProviderError(f"Provider reported {code}")
                raise OpenRouterError(f"Responses API status: {result.get('status', 'unknown')}")
            parts = (p for item in result.get("output", []) if item.get("type") == "message"
                     for p in item.get("content", []) if p.get("type") == "output_text")
            text = "".join(p.get("text", "") for p in parts)
        else:
            choices = result.get("choices")
            if not choices:
                raise TransientProviderError("Provider returned no choices")
            if choices[0].get("finish_reason") == "length":
                raise OutputLimitReached(f"{self.model}: response exceeded {max_tokens} output tokens")
            text = (choices[0].get("message") or {}).get("content")
            if isinstance(text, list):
                text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
        if not isinstance(text, str) or not text.strip():
            raise OpenRouterError("Provider returned no text")
        if os.getenv("PRINT_LLM_OUTPUT") == "1":
            print("[LLM REQUEST]", messages, "\n[LLM RESPONSE]", text)
        return text

    def chat(self, messages: List[Dict[str, str]], *, retry_read_timeout: bool = True, **kwargs: Any) -> str:
        budget = active_budget.get()
        limit = (budget.max_output_tokens if budget and budget.max_output_tokens is not None
                 else int(os.getenv("LLM_MAX_OUTPUT_TOKENS", "8192")))
        if limit < 1:
            raise PermanentProviderError("LLM_MAX_OUTPUT_TOKENS must be positive")
        explicit_limit = kwargs.pop("max_tokens", None)
        # Responses counts reasoning against max_output_tokens. High-effort
        # tactics can exhaust 2048 tokens before returning any usable Lean.
        use_ceiling = (self.wire_api == "responses" and budget
                       and (budget.reasoning_effort in {"xhigh", "max", "ultra"}
                            or (not retry_read_timeout and budget.reasoning_effort == "high")))
        default_output = limit if use_ceiling else 2048
        output_tokens = min(limit, explicit_limit if explicit_limit is not None else default_output)
        retries = 0
        while True:
            try:
                return self._request(messages, max_tokens=output_tokens, tactic_request=not retry_read_timeout, **kwargs)
            except OutputLimitReached:
                if spare_proposal.get() or explicit_limit is not None or output_tokens >= limit or (budget and not budget.calls_left()):
                    raise
                output_tokens = limit
            except TransientProviderError as exc:
                # The search can spend the remaining round on a different open goal.
                if (budget and self.wire_api == "responses" and not retry_read_timeout
                        and isinstance(exc, ProviderReadTimeout)):
                    raise
                if spare_proposal.get() or retries >= 2 or (budget and not budget.calls_left()):
                    raise
                delay = max(exc.retry_after, 2 ** retries + random.uniform(0, 0.25))
                # Longer cooldowns belong to the job scheduler, freeing its worker.
                if delay > 30 or (budget and delay >= budget.remaining()):
                    raise
                logging.getLogger(__name__).warning("Retrying %s in %.1fs: %s", self.model, delay, exc)
                time.sleep(delay)
                retries += 1

    def chat_json(self, messages: List[Dict[str, str]], **kwargs: Any) -> Dict[str, Any]:
        response_format = kwargs.pop("response_format", {"type": "json_object"})
        text_response = self.chat(messages, response_format=response_format, **kwargs)
        try:
            return json.loads(text_response)
        except json.JSONDecodeError:
            start = text_response.find("{")
            end = text_response.rfind("}")
            if start != -1 and end > start:
                try:
                    return json.loads(text_response[start:end + 1])
                except json.JSONDecodeError:
                    pass
            return {"raw_response": text_response.strip()}
