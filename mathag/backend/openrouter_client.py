import json
import os
from typing import Any, Dict, List, Optional

from openai import OpenAI


class OpenRouterError(Exception):
    """Raised when an OpenRouter request fails."""


class OpenRouterClient:
    """Thin wrapper around the OpenRouter chat/completions API."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        model: Optional[str] = None,
        site_url: Optional[str] = None,
        app_name: Optional[str] = None,
        base_url: Optional[str] = None,
    ) -> None:
        self.api_key = api_key or os.getenv("OPENROUTER_API_KEY", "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")
        #self.model = model or os.getenv("OPENROUTER_MODEL", "deepseek/deepseek-r1-0528-qwen3-8b")
        #self.model = "google/gemini-2.0-flash-lite-001"
        #self.model = "qwen/qwen3-32b"
        #self.model = "openai/gpt-5-nano"
        #self.model = "google/gemini-2.5-flash-lite-preview-09-2025"
        self.model = "google/gemini-2.5-flash"
        self.site_url = site_url or os.getenv("OPENROUTER_SITE_URL", "https://example.com")
        self.app_name = app_name or os.getenv("OPENROUTER_APP_NAME", "MathAG Agent")
        self.base_url = base_url or os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")

        if not self.api_key:
            raise OpenRouterError(
                "OPENROUTER_API_KEY is not set. Please provide it via environment variable."
            )

        self.client = OpenAI(api_key=self.api_key, base_url=self.base_url)
        self._default_headers = {
            "HTTP-Referer": self.site_url,
            "X-Title": self.app_name,
        }

    def _content_to_text(self, content: Any) -> str:
        if isinstance(content, list):
            return "".join(getattr(part, "text", "") or "" for part in content)
        return str(content or "")

    def chat(self, messages: List[Dict[str, str]], **kwargs: Any) -> str:
        request_kwargs: Dict[str, Any] = {
            "model": kwargs.pop("model", self.model),
            "messages": messages,
            "extra_headers": kwargs.pop("extra_headers", self._default_headers),
            "extra_body": kwargs.pop("extra_body", {}),
        }
        max_tokens = kwargs.pop("max_tokens", None)
        if max_tokens is not None:
            request_kwargs["max_tokens"] = max_tokens
        request_kwargs.update(kwargs)

        response = self.client.chat.completions.create(**request_kwargs)

        if not response.choices:
            raise OpenRouterError("OpenRouter response contained no choices")

        content = response.choices[0].message.content
        text_content = self._content_to_text(content)

        if os.getenv("PRINT_LLM_OUTPUT") == "1":
            print("\n" + "=" * 40)
            print(" [LLM REQUEST] ")
            print("=" * 40)
            for msg in messages:
                role = msg.get("role", "unknown").upper()
                c = msg.get("content", "")
                print(f"[{role}]:\n{c}\n")
            print("-" * 40)
            print(" [LLM RESPONSE] ")
            print("-" * 40)
            print(text_content)
            print("=" * 40 + "\n")

        return text_content

    def chat_json(self, messages: List[Dict[str, str]], **kwargs: Any) -> Dict[str, Any]:
        response_format = kwargs.pop("response_format", {"type": "json_object"})
        text_response = self.chat(messages, response_format=response_format, **kwargs)
        try:
            return json.loads(text_response)
        except json.JSONDecodeError:
            # Attempt to salvage JSON substring
            start = text_response.find("{")
            end = text_response.rfind("}")
            if start != -1 and end != -1 and end > start:
                candidate = text_response[start : end + 1]
                try:
                    return json.loads(candidate)
                except json.JSONDecodeError:
                    pass
            # Fallback to raw text so callers can handle gracefully
            return {"raw_response": text_response.strip()}
