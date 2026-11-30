"""In-process stand-in for ``anthropic.AsyncAnthropic`` (no network): ``messages.stream`` and
``beta.messages.stream`` record their keyword arguments and replay scripted stream events
shaped like the SDK's (``message_start``, thinking + text ``content_block_delta``s,
``message_delta`` with ``stop_reason`` and usage, ``message_stop``)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2

REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def status_error(cls: type[anthropic.APIStatusError], status: int, headers=None):
    response = httpx2.Response(status, request=REQUEST, headers=headers or {})
    return cls("boom", response=response, body=None)


def connection_error() -> anthropic.APIConnectionError:
    return anthropic.APIConnectionError(request=REQUEST)


def timeout_error() -> anthropic.APITimeoutError:
    return anthropic.APITimeoutError(request=REQUEST)


@dataclass
class Reply:
    """One scripted response. ``text`` is streamed in ``chunk``-sized text deltas after a
    thinking block; ``raise_at`` raises an exception when the stream opens (0) or after that
    many text deltas."""

    text: str = ""
    stop_reason: str = "end_turn"
    model: str | None = None
    input_tokens: int = 1000
    cache_read: int = 0
    cache_write: int = 0
    output_tokens: int = 50
    thinking: str = "pondering"
    chunk: int = 6
    error: BaseException | None = None
    raise_at: int = 0
    hang: bool = False
    stop_details: Any = None
    iterations: list[Any] | None = None
    fallback_to: str | None = None  # a mid-stream server-side fallback block
    delta_input: bool = True  # message_delta usage repeats the input/cache counts

    def events(self, model: str) -> list[Any]:
        usage = SimpleNamespace(
            input_tokens=self.input_tokens,
            cache_read_input_tokens=self.cache_read,
            cache_creation_input_tokens=self.cache_write,
            output_tokens=1,
        )
        out: list[Any] = [
            SimpleNamespace(
                type="message_start",
                message=SimpleNamespace(model=self.model or model, usage=usage),
            ),
            SimpleNamespace(
                type="content_block_start", index=0, content_block=SimpleNamespace(type="thinking")
            ),
            SimpleNamespace(
                type="content_block_delta",
                index=0,
                delta=SimpleNamespace(type="thinking_delta", thinking=self.thinking),
            ),
            SimpleNamespace(
                type="content_block_delta",
                index=0,
                delta=SimpleNamespace(type="signature_delta", signature="sig"),
            ),
            SimpleNamespace(type="content_block_stop", index=0),
        ]
        if self.fallback_to:
            out.append(
                SimpleNamespace(
                    type="content_block_start",
                    index=1,
                    content_block=SimpleNamespace(
                        type="fallback",
                        to=SimpleNamespace(model=self.fallback_to),
                    ),
                )
            )
        for i in range(0, len(self.text), self.chunk):
            piece = self.text[i : i + self.chunk]
            out.append(
                SimpleNamespace(
                    type="content_block_delta",
                    index=1,
                    delta=SimpleNamespace(type="text_delta", text=piece),
                )
            )
            # the SDK helper also emits a "text" event per delta: it must not double the text
            out.append(SimpleNamespace(type="text", text=piece, snapshot=""))
        out.append(
            SimpleNamespace(
                type="message_delta",
                delta=SimpleNamespace(stop_reason=self.stop_reason, stop_details=self.stop_details),
                usage=SimpleNamespace(
                    input_tokens=self.input_tokens if self.delta_input else None,
                    cache_read_input_tokens=self.cache_read if self.delta_input else None,
                    cache_creation_input_tokens=self.cache_write if self.delta_input else None,
                    output_tokens=self.output_tokens,
                    output_tokens_details=SimpleNamespace(thinking_tokens=12),
                    iterations=self.iterations,
                ),
            )
        )
        out.append(SimpleNamespace(type="message_stop"))
        return out


class _Stream:
    def __init__(self, reply: Reply, model: str) -> None:
        self.reply = reply
        self.events = reply.events(model)

    def __aiter__(self) -> AsyncIterator[Any]:
        return self._gen()

    async def _gen(self) -> AsyncIterator[Any]:
        texts = 0
        for ev in self.events:
            if ev.type == "content_block_delta" and ev.delta.type == "text_delta":
                if (
                    self.reply.error is not None
                    and self.reply.raise_at
                    and texts >= (self.reply.raise_at)
                ):
                    raise self.reply.error
                texts += 1
            if self.reply.hang and ev.type == "message_delta":
                await asyncio.sleep(3600)
            yield ev


class _Manager:
    def __init__(self, owner: FakeAPI, reply: Reply, model: str) -> None:
        self.owner = owner
        self.reply = reply
        self.model = model

    async def __aenter__(self) -> _Stream:
        if self.reply.error is not None and not self.reply.raise_at:
            raise self.reply.error
        return _Stream(self.reply, self.model)

    async def __aexit__(self, *exc: object) -> None:
        self.owner.closed += 1


@dataclass
class FakeAPI:
    sdk: FakeAnthropic
    beta: bool
    closed: int = 0

    def stream(self, **kwargs: Any) -> _Manager:
        self.sdk.calls.append({"beta": self.beta, **kwargs})
        reply = self.sdk.next_reply()
        return _Manager(self, reply, kwargs["model"])


@dataclass
class FakeAnthropic:
    """Scripted replies (Reply or plain text), consumed in order; ``default`` when empty."""

    replies: list[Any] = field(default_factory=list)
    default: Any = None
    calls: list[dict[str, Any]] = field(default_factory=list)
    base_url: str = "https://api.anthropic.com"
    max_retries: int = 0
    closed: bool = False

    def __post_init__(self) -> None:
        self.messages = FakeAPI(self, beta=False)
        self.beta = SimpleNamespace(messages=FakeAPI(self, beta=True))

    def next_reply(self) -> Reply:
        if self.replies:
            r = self.replies.pop(0)
        elif self.default is not None:
            r = self.default
        else:
            raise AssertionError("FakeAnthropic: no scripted reply left")
        if callable(r) and not isinstance(r, Reply):
            r = r(self.calls[-1])
        return r if isinstance(r, Reply) else Reply(text=str(r))

    async def close(self) -> None:
        self.closed = True
