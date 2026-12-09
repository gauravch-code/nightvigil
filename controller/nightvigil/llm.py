"""One client for any provider that speaks the OpenAI chat-completions protocol with tools.

Gemini, OpenAI, Ollama, vLLM and most gateways do. Free tiers are rate limited, so calls are spaced out
and 429/5xx answers are retried with backoff. Any other failure raises LLMError, and the caller hands the
incident to a person: a missing model must never turn into an action.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any, Protocol

import httpx

PROVIDERS = {
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "openai": "https://api.openai.com/v1",
    "ollama": "http://localhost:11434/v1",
}


class LLMError(RuntimeError):
    pass


class LLM(Protocol):
    name: str

    def chat(self, messages: list[dict], tools: list[dict]) -> dict:
        """Returns the assistant message: {"content": str | None, "tool_calls": [...]} as the provider sent it."""
        ...


class ChatClient:
    def __init__(self, base_url: str, model: str, api_key: str = "", *, min_interval_s: float = 0.0,
                 retries: int = 4, timeout: float = 60.0, client: httpx.Client | None = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic):
        self.name, self.model = model, model
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.http = client or httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout, headers=headers)
        self.min_interval, self.retries = min_interval_s, retries
        self.sleep, self.clock = sleep, clock
        self._lock, self._last = threading.Lock(), -1e9
        self._tool_choice = "required"

    def _space(self) -> None:
        with self._lock:  # shared by every agent and incident: the free tier counts requests per minute
            wait = self._last + self.min_interval - self.clock()
            if wait > 0:
                self.sleep(wait)
            self._last = self.clock()

    def chat(self, messages: list[dict], tools: list[dict]) -> dict:
        body: dict[str, Any] = {"model": self.model, "messages": messages, "temperature": 0}
        if tools:
            body["tools"], body["tool_choice"] = tools, self._tool_choice
        last = ""
        for attempt in range(self.retries + 1):
            self._space()
            try:
                r = self.http.post("/chat/completions", json=body)
            except httpx.HTTPError as e:
                last = f"{type(e).__name__}: {e}"
            else:
                if r.status_code == 400 and "temperature" in r.text and "temperature" in body:
                    body.pop("temperature")  # some models only accept their default
                    continue
                if r.status_code == 400 and body.get("tool_choice") == "required":
                    # some providers only accept "auto"; remember and ask again
                    self._tool_choice = body["tool_choice"] = "auto"
                    continue
                if r.status_code == 429 or r.status_code >= 500:
                    last = f"{r.status_code} {r.text[:200]}"
                    retry_after = r.headers.get("retry-after", "")
                    if retry_after.isdigit() and attempt < self.retries:
                        self.sleep(min(float(retry_after), 60))
                        continue
                elif r.status_code >= 400:
                    raise LLMError(f"{r.status_code} {r.text[:300]}")
                else:
                    try:
                        msg = r.json()["choices"][0]["message"]
                    except (ValueError, KeyError, IndexError, TypeError) as e:
                        raise LLMError(f"unreadable answer: {e}") from e
                    msg.setdefault("content", None)
                    msg["tool_calls"] = msg.get("tool_calls") or []
                    u = r.json().get("usage") or {}
                    # kept apart from the message, which is sent back to the model as it came
                    msg["_usage"] = {"in": int(u.get("prompt_tokens") or 0),
                                     "out": int(u.get("completion_tokens") or 0)}
                    return msg
            if attempt < self.retries:
                self.sleep(min(2 ** attempt * 2, 30))
        raise LLMError(f"model unavailable after {self.retries + 1} tries: {last}")


def from_settings(s) -> LLM | None:
    """None when no model is configured; incidents are then handed to a person."""
    if not s.llm_provider:
        return None
    base = s.llm_base_url or PROVIDERS.get(s.llm_provider, "")
    if not base:
        raise ValueError(f"llm_base_url is required for provider {s.llm_provider!r}")
    return ChatClient(base, s.llm_model, s.llm_api_key, min_interval_s=s.llm_min_interval_s)
