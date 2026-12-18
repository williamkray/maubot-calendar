"""LLM backends. Internal message format == OpenAI chat format. See SPEC.md §3.1."""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, Optional

import aiohttp


class LLMError(Exception):
    pass


class ToolsUnsupportedError(LLMError):
    """The endpoint/model rejected tool definitions."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]      # parsed; {"_raw": str, "_error": str} if JSON was invalid


@dataclass
class AssistantTurn:
    content: Optional[str]
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = ""
    raw_message: dict = field(default_factory=dict)   # assistant message to append verbatim
    usage: dict = field(default_factory=dict)


class Backend:
    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg

    async def chat(self, http: aiohttp.ClientSession, messages: list[dict],
                   tools: list[dict]) -> AssistantTurn:
        raise NotImplementedError


class OpenAICompatBackend(Backend):
    """cfg keys: base_url (…/v1), api_key, model, temperature?, max_tokens?, timeout? (s, default 60).
    POST {base_url}/chat/completions with tools + tool_choice "auto"."""

    _TOOL_WORDS = ("tool", "function")
    _UNSUPPORTED_WORDS = ("not support", "unsupported", "does not support", "not available")

    async def chat(self, http: aiohttp.ClientSession, messages: list[dict],
                   tools: list[dict]) -> AssistantTurn:
        cfg = self.cfg
        url = str(cfg.get("base_url", "")).rstrip("/") + "/chat/completions"
        body: dict[str, Any] = {"model": cfg.get("model"), "messages": messages}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        if cfg.get("temperature") is not None:
            body["temperature"] = cfg["temperature"]
        if cfg.get("max_tokens"):
            body["max_tokens"] = cfg["max_tokens"]
        headers = {"Authorization": f"Bearer {cfg.get('api_key', '')}"}
        timeout = aiohttp.ClientTimeout(total=float(cfg.get("timeout") or 60))
        try:
            async with http.post(url, json=body, headers=headers, timeout=timeout) as resp:
                text = await resp.text()
                status = resp.status
        except asyncio.TimeoutError as e:
            raise LLMError("LLM request timed out") from e
        except aiohttp.ClientError as e:
            raise LLMError(self._scrub(f"LLM request failed: {type(e).__name__}")) from e
        if status >= 400:
            self._raise_http(status, text, bool(tools))
        try:
            data = json.loads(text)
            choice = data["choices"][0]
            msg = choice["message"]
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise LLMError("LLM returned an unexpected response") from e
        calls = []
        for i, c in enumerate(msg.get("tool_calls") or []):
            fn = c.get("function") or {}
            calls.append(ToolCall(id=c.get("id") or f"call_{i}", name=fn.get("name") or "",
                                  arguments=self._parse_args(fn.get("arguments"))))
        raw = {k: v for k, v in msg.items() if k != "reasoning_content"}
        raw["role"] = "assistant"
        raw.setdefault("content", None)
        if not raw.get("tool_calls"):
            raw.pop("tool_calls", None)
        for i, c in enumerate(raw.get("tool_calls") or []):
            c.setdefault("id", f"call_{i}")
        return AssistantTurn(content=msg.get("content"), tool_calls=calls,
                             finish_reason=choice.get("finish_reason") or "",
                             raw_message=raw, usage=data.get("usage") or {})

    @staticmethod
    def _parse_args(raw: Any) -> dict[str, Any]:
        if isinstance(raw, dict):
            return raw
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return {}
        try:
            val = json.loads(raw)
        except (ValueError, TypeError) as e:
            return {"_raw": str(raw), "_error": f"invalid JSON arguments: {e}"}
        if not isinstance(val, dict):
            return {"_raw": str(raw), "_error": "arguments JSON is not an object"}
        return val

    def _scrub(self, text: str) -> str:
        key = str(self.cfg.get("api_key") or "")
        return text.replace(key, "***") if key else text

    def _raise_http(self, status: int, text: str, had_tools: bool) -> None:
        detail = ""
        try:
            err = json.loads(text).get("error")
            detail = err.get("message", "") if isinstance(err, dict) else str(err or "")
        except (ValueError, AttributeError):
            detail = text
        detail = self._scrub(" ".join(str(detail).split())[:200])
        low = text.lower()
        if (status in (400, 422) and had_tools and any(w in low for w in self._TOOL_WORDS)
                and any(w in low for w in self._UNSUPPORTED_WORDS)):
            raise ToolsUnsupportedError(
                f"endpoint rejected tool calling (HTTP {status}): {detail}")
        if status in (401, 403):
            raise LLMError(f"LLM authentication failed (HTTP {status})")
        if status == 429:
            raise LLMError("LLM rate limit hit (HTTP 429)")
        raise LLMError(f"LLM error (HTTP {status}): {detail}" if detail else f"LLM error (HTTP {status})")


def make_backend(cfg: dict) -> Backend:
    """Dispatch on cfg["type"]; v1 supports "openai_compat" only. Unknown -> LLMError."""
    t = cfg.get("type", "openai_compat")
    if t == "openai_compat":
        return OpenAICompatBackend(cfg)
    raise LLMError(f"unknown backend type: {t!r}")
