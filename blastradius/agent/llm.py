"""Chat model behind the agent. To use another provider, add a class with the
same `chat` method and return it from `default_model`."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Protocol

import httpx

from blastradius.config import COHERE_AGENT_MODEL


class ModelError(RuntimeError):
    pass


class BadToolCall(ModelError):
    """The model kept producing unusable output, usually invalid tool calls; the conversation is still usable."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str  # raw JSON as written by the model


@dataclass
class Reply:
    text: str
    tool_calls: list[ToolCall]
    message: dict  # provider message, appended to the conversation unchanged
    finish_reason: str = ""


class ChatModel(Protocol):
    calls: int

    def chat(self, messages: list[dict], tools: list[dict]) -> Reply: ...

    def tool_result(self, call: ToolCall, content: str) -> dict: ...


@dataclass
class CohereChat:
    """Cohere v2 chat API. Trial keys allow 20 requests/minute and 1,000/month."""
    api_key: str = field(repr=False)
    model: str = COHERE_AGENT_MODEL
    calls: int = 0
    max_retries: int = 4

    def chat(self, messages: list[dict], tools: list[dict]) -> Reply:
        body: dict = {"model": self.model, "messages": messages, "temperature": 0.2}
        if tools:
            body["tools"] = tools
        data = self._post(body)
        msg = data.get("message") or {}
        text = "".join(c.get("text", "") for c in msg.get("content") or [] if c.get("type") == "text")
        calls = [ToolCall(c["id"], c["function"]["name"], c["function"].get("arguments") or "{}")
                 for c in msg.get("tool_calls") or []]
        message = {k: v for k, v in msg.items() if k in ("role", "content", "tool_calls", "tool_plan") and v}
        return Reply(text, calls, message, data.get("finish_reason", ""))

    def tool_result(self, call: ToolCall, content: str) -> dict:
        return {"role": "tool", "tool_call_id": call.id, "content": content}

    def _post(self, body: dict) -> dict:
        for attempt in range(self.max_retries + 1):
            self.calls += 1
            try:
                r = httpx.post("https://api.cohere.com/v2/chat", json=body, timeout=180,
                               headers={"Authorization": f"Bearer {self.api_key}"})
            except httpx.TransportError as e:
                error, retry, wait = f"network error: {type(e).__name__}", True, 2.0 ** attempt
            else:
                if r.status_code == 200:
                    return r.json()
                try:
                    detail = r.json().get("message", "")
                except ValueError:
                    detail = r.text[:300]
                error = f"HTTP {r.status_code}: {detail}"
                if r.status_code == 422:
                    # Cohere's status for unusable model output: a tool that isn't offered,
                    # a malformed call, or no valid response at all. Try again with its
                    # output constrained to the tool schemas. If no tools were
                    # offered at all, the caller has to change the conversation.
                    if attempt >= 2 or not body.get("tools"):
                        raise BadToolCall(f"Cohere request failed: {error}")
                    body = body | {"strict_tools": True}
                    continue
                # A used-up monthly quota is also a 429, but waiting won't help.
                retry = r.status_code >= 500 or (r.status_code == 429 and "month" not in detail.lower())
                wait = 15.0 if r.status_code == 429 else 2.0 ** attempt
            if not retry or attempt == self.max_retries:
                raise ModelError(f"Cohere request failed: {error}")
            time.sleep(wait)
        raise AssertionError("unreachable")


def default_model() -> ChatModel:
    key = (os.environ.get("COHERE_API_KEY") or "").strip()
    if not key:
        raise ModelError("COHERE_API_KEY is not set. Add it to .env "
                         "(free trial key: https://dashboard.cohere.com/api-keys).")
    return CohereChat(key)
