"""In-process fake chat model implementing arbiter.llm.ChatModel."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

from arbiter.llm import CallInfo, LLMError


@dataclass
class Resp:
    """A scripted response with an explicit finish reason (e.g. "length" = cut off)."""

    text: str
    finish_reason: str = "stop"
    reasoning_tokens: int | None = None


Responder = Callable[[list[dict[str, str]]], str]


@dataclass
class FakeLLM:
    """Scripted responses, consumed in order. A response may be a string, an exception, or a
    callable taking the messages. ``chunk`` controls stream chunk size."""

    responses: list[Any] = field(default_factory=list)
    model: str = "fake/model"
    chunk: int = 7
    calls: list[dict[str, Any]] = field(default_factory=list)
    default: str | None = None
    # Re-emit a leading JSON header pretty-printed over several lines (as real models may).
    multiline_headers: bool = False

    def _next(self, messages: list[dict[str, str]], info: CallInfo | None = None) -> str:
        if self.responses:
            r = self.responses.pop(0)
        elif self.default is not None:
            r = self.default
        else:
            raise AssertionError("FakeLLM: no scripted response left")
        if isinstance(r, BaseException):
            raise r
        out: Any = r(messages) if callable(r) else r
        finish, reasoning = "stop", None
        if isinstance(out, Resp):
            out, finish, reasoning = out.text, out.finish_reason, out.reasoning_tokens
        if info is not None:
            info.finish_reason = finish
            info.reasoning_tokens = reasoning
        if self.multiline_headers and out.lstrip().startswith("{"):
            obj, end = json.JSONDecoder().raw_decode(out.lstrip())
            out = json.dumps(obj, indent=2) + out.lstrip()[end:]
        return out

    async def complete(
        self,
        messages: Any,
        *,
        json_mode: bool = False,
        max_tokens: int = 400,
        reasoning_off: bool = False,
        info: CallInfo | None = None,
    ) -> str:
        self.calls.append(
            {
                "kind": "complete",
                "messages": list(messages),
                "json": json_mode,
                "max_tokens": max_tokens,
                "reasoning_off": reasoning_off,
            }
        )
        return self._next(list(messages), info)

    async def stream(
        self,
        messages: Any,
        *,
        max_tokens: int = 400,
        reasoning_off: bool = False,
        info: CallInfo | None = None,
    ) -> AsyncIterator[str]:
        self.calls.append(
            {
                "kind": "stream",
                "messages": list(messages),
                "max_tokens": max_tokens,
                "reasoning_off": reasoning_off,
            }
        )
        text = self._next(list(messages), info)
        for i in range(0, len(text), self.chunk):
            yield text[i : i + self.chunk]

    @property
    def prompts(self) -> list[str]:
        """All user-message payloads sent so far (what the model 'saw')."""
        return [m["content"] for c in self.calls for m in c["messages"]]


def timeout_error() -> LLMError:
    return LLMError("⚠️ AI provider timed out, try again")
