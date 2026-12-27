"""Offline SDK stand-ins: the bot's REAL provider clients (``arbiter.llm.LLMClient`` for
openrouter, ``arbiter.anthropic_llm.AnthropicClient`` for anthropic) run on top of these, so an
offline eval exercises the same request building (system blocks, cache breakpoint, effort,
budgets) and response parsing (stream events, usage, finish reasons) as production, without a
network or a key. Answers come from a ``responder(messages) -> str`` (the scripted eval model).

Usage is synthesised with :mod:`evals.tokens` and a simple prompt-cache model per provider:

* anthropic: the first system block (``cache_control``) is a cache read when that exact text was
  sent before on the same model, a cache write when it is new and at least
  :data:`ANTHROPIC_MIN_CACHE` estimated Claude tokens (:func:`tokens.claude`), otherwise
  uncached (the API silently skips short prefixes);
* openrouter: automatic prefix caching (DeepSeek-style) in :data:`PREFIX_UNIT`-token units of
  the longest prefix shared with an earlier request on the same model.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Callable, Sequence
from types import SimpleNamespace
from typing import Any

from . import tokens

Responder = Callable[[list[dict[str, str]]], str]

ANTHROPIC_MIN_CACHE = 512  # minimum cacheable prefix of Opus / Sonnet 5.6 + 5.5, Haiku 5.5, Fable
CACHE_MARGIN = 1.15  # wanted headroom over the minimum (tokenizer estimates are estimates)
PREFIX_UNIT = 64


def cacheable(n: int) -> bool:
    """Whether a block counted as ``n`` (:func:`tokens.count`) reaches Anthropic's minimum, in
    estimated Claude tokens."""
    return tokens.claude(n) >= ANTHROPIC_MIN_CACHE


def cache_flag(n: int) -> str:
    """Inventory flag for a cacheable block of ``n`` tokens: "<min-cache" (below Anthropic's
    minimum, never cached), "~min-cache" (cached, but with less than CACHE_MARGIN headroom)
    or "" (comfortably cacheable). The prompt tests hold arbiter blocks to ""."""
    claude = tokens.claude(n)
    if claude < ANTHROPIC_MIN_CACHE:
        return "<min-cache"
    return "~min-cache" if claude < ANTHROPIC_MIN_CACHE * CACHE_MARGIN else ""


def _prompt_text(messages: Sequence[dict[str, Any]]) -> str:
    return "\n".join(str(m.get("content", "")) for m in messages)


# --------------------------------------------------------------------------- openai-compatible
class _Completions:
    def __init__(self, sdk: OfflineOpenAI) -> None:
        self.sdk = sdk

    async def create(self, **kw: Any) -> Any:
        messages = list(kw["messages"])
        self.sdk.calls.append(kw)
        text = self.sdk.responder(messages)
        prompt = _prompt_text(messages)
        cached = self.sdk.cached_prefix(kw["model"], prompt)
        usage = SimpleNamespace(
            prompt_tokens=tokens.count(prompt),
            completion_tokens=tokens.count(text),
            completion_tokens_details=None,
            prompt_tokens_details=SimpleNamespace(cached_tokens=cached),
            cost=None,
        )
        if not kw.get("stream"):
            msg = SimpleNamespace(content=text)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=msg, finish_reason="stop")], usage=usage
            )
        return _chunks(text, usage)


async def _chunks(text: str, usage: Any) -> AsyncIterator[Any]:
    for i in range(0, len(text), 16):
        delta = SimpleNamespace(content=text[i : i + 16])
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=delta, finish_reason=None)], usage=None
        )
    yield SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(content=None), finish_reason="stop")],
        usage=None,
    )
    yield SimpleNamespace(choices=[], usage=usage)


class OfflineOpenAI:
    """Enough of ``openai.AsyncOpenAI`` for :class:`arbiter.llm.LLMClient`."""

    max_retries = 0

    def __init__(self, responder: Responder) -> None:
        self.responder = responder
        self.calls: list[dict[str, Any]] = []
        self.seen: dict[str, list[str]] = {}
        self.chat = SimpleNamespace(completions=_Completions(self))

    def cached_prefix(self, model: str, prompt: str) -> int:
        seen = self.seen.setdefault(model, [])
        best = max((len(os.path.commonprefix([p, prompt])) for p in seen), default=0)  # noqa: RUF071
        seen.append(prompt)
        return tokens.count(prompt[:best]) // PREFIX_UNIT * PREFIX_UNIT if best else 0

    def with_options(self, **_: Any) -> OfflineOpenAI:
        return self

    async def close(self) -> None:
        return None


# --------------------------------------------------------------------------- anthropic
class _Manager:
    def __init__(self, events: list[Any]) -> None:
        self.events = events

    async def __aenter__(self) -> AsyncIterator[Any]:
        return self._gen()

    async def _gen(self) -> AsyncIterator[Any]:
        for ev in self.events:
            yield ev

    async def __aexit__(self, *exc: object) -> None:
        return None


class _Messages:
    def __init__(self, sdk: OfflineAnthropic, beta: bool) -> None:
        self.sdk, self.beta = sdk, beta

    def stream(self, **kw: Any) -> _Manager:
        self.sdk.calls.append({"beta": self.beta, **kw})
        blocks: list[dict[str, Any]] = list(kw.get("system") or [])
        system = "\n\n".join(b["text"] for b in blocks)
        convo = [{"role": "system", "content": system}, *kw["messages"]]
        text = self.sdk.responder(convo)
        read = write = 0
        if blocks and blocks[0].get("cache_control"):
            stable = tokens.count(blocks[0]["text"])
            key = (kw["model"], blocks[0]["text"])
            if key in self.sdk.cache:
                read = stable
            elif cacheable(stable):
                write = stable
                self.sdk.cache.add(key)
        total = tokens.count(_prompt_text(convo))
        usage = SimpleNamespace(
            input_tokens=total - read - write,
            cache_read_input_tokens=read,
            cache_creation_input_tokens=write,
            output_tokens=tokens.count(text),
            output_tokens_details=None,
            iterations=None,
        )
        start = SimpleNamespace(
            type="message_start", message=SimpleNamespace(model=kw["model"], usage=usage)
        )
        deltas = [
            SimpleNamespace(
                type="content_block_delta",
                index=0,
                delta=SimpleNamespace(type="text_delta", text=text[i : i + 16]),
            )
            for i in range(0, len(text), 16)
        ]
        end = SimpleNamespace(
            type="message_delta",
            delta=SimpleNamespace(stop_reason="end_turn", stop_details=None),
            usage=usage,
        )
        return _Manager([start, *deltas, end])


class OfflineAnthropic:
    """Enough of ``anthropic.AsyncAnthropic`` for :class:`arbiter.anthropic_llm.AnthropicClient`
    (``messages.stream`` and ``beta.messages.stream``)."""

    base_url = "https://offline.invalid"

    def __init__(self, responder: Responder) -> None:
        self.responder = responder
        self.calls: list[dict[str, Any]] = []
        self.cache: set[tuple[str, str]] = set()
        self.messages = _Messages(self, beta=False)
        self.beta = SimpleNamespace(messages=_Messages(self, beta=True))

    async def close(self) -> None:
        return None
