"""Native Anthropic provider (``LLM_PROVIDER=anthropic``): the Messages API through the official
``anthropic`` SDK (``AsyncAnthropic``), behind the same :class:`arbiter.llm.ChatModel` interface
as the OpenRouter client, so the pipeline, the selector and :mod:`arbiter.resilience` don't care
which provider answers.

Request shape (per call):

* ``model`` = LLM_MODEL / SELECTOR_MODEL / LLM_FALLBACK_MODEL, ``output_config.effort`` set
  explicitly (LLM_EFFORT / SELECTOR_EFFORT; the API default differs per model). No
  ``temperature``/``top_p``/``top_k`` and no ``thinking`` field: these models think
  adaptively; Opus/Sonnet 5.6 and 5.5 reject ``{"type": "disabled"}`` and all reject a budget, so
  effort is the one control used for every model.
* ``system`` = the stable prompt as the first block with ``cache_control: ephemeral`` (prompt
  caching is a prefix match, so it holds no per-server data), then the server's personality
  fragment as a second, uncached block. The chat window goes in ``messages``.
* Opus and Sonnet 5.6 / 5.5 and Fable 5.2 / 5.1 opt in to the server-side refusal fallback
  (``fallbacks="default"`` under the ``server-side-fallback-2026-07-01`` beta); Haiku 5.5 has
  none, so its requests use the plain Messages API.

Only ``text`` deltas reach the caller (thinking blocks are omitted by default and ignored here).
``stop_reason`` ``max_tokens`` maps to ``finish_reason="length"`` (the pipeline's truncation
path) and ``refusal`` to an :class:`LLMError` with a one-line user message. The SDK's own retries
are off: :mod:`arbiter.resilience` owns retries, the fallback model and the circuit breaker.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import AsyncIterator
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Final, cast

import anthropic
import httpx2  # the anthropic SDK's HTTP library
from anthropic import AsyncAnthropic

from arbiter import messages as msg
from arbiter import prompts, telemetry
from arbiter.llm import (
    CALL_DEADLINE_CAP,
    KEEPALIVE_EXPIRY_SECONDS,
    CallInfo,
    ChatMessages,
    LLMError,
    auto_deadline,
    deadline_error,
    log_call,
    note_call,
)

if TYPE_CHECKING:
    from arbiter.config import Settings

log = logging.getLogger(__name__)

DEFAULT_ANTHROPIC_MODEL: Final = "claude-opus-5-6"
RECOMMENDED_MODELS: Final = ("claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5")
EFFORTS: Final = ("low", "medium", "high", "xhigh", "max")
DEFAULT_EFFORT: Final = "low"  # chat bot: latency matters; "medium" is better but slower
# reasoning_off (the pipeline's retry after a truncated/empty reply): thinking can't be turned
# off on these models, so the retry asks for the least of it instead.
LOWEST_EFFORT: Final = "low"

FALLBACK_BETA: Final = "server-side-fallback-2026-07-01"
# Models that take the server-side refusal fallback (whole ids: "claude-fable-5" is a prefix of
# the 5.1 / 5.2 ids). Haiku 5.5 has none (a list is a 400 and "default" does nothing), so it is
# left out on purpose.
SERVER_FALLBACK_MODELS: Final = frozenset(
    {
        "claude-opus-5-6",
        "claude-opus-5-5",
        "claude-sonnet-5-6",
        "claude-sonnet-5-5",
        "claude-fable-5-2",
        "claude-fable-5-1",
    }
)

# Thinking counts toward max_tokens even when its text isn't returned: each call gets this much
# on top of the caller's answer budget, so a short reply isn't cut off by its own thinking.
THINKING_HEADROOM: Final = 2048

# The ``finish_reason`` names the pipeline already understands (OpenAI-style).
_FINISH: Final[dict[str, str]] = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
}

# An SSE `error` event mid-stream becomes an APIStatusError carrying the stream's 200 status;
# its error type tells what really happened (shared/error-codes.md).
_ERROR_TYPE_STATUS: Final[dict[str, int]] = {
    "overloaded_error": 529,
    "api_error": 500,
    "rate_limit_error": 429,
    "timeout_error": 504,
    "invalid_request_error": 400,
    "authentication_error": 401,
    "permission_error": 403,
    "not_found_error": 404,
    "request_too_large": 413,
}


# ---------------------------------------------------------------------------- cost
@dataclass(frozen=True, slots=True)
class Price:
    """USD per million tokens. Cache writes (5-minute TTL) cost 1.25x input."""

    input: float
    output: float
    cache_read: float
    # Above this many prompt tokens the long-context card applies (None: one card only).
    long_above: int | None = None
    long_input: float = 0.0
    long_output: float = 0.0

    def cost(self, *, uncached: int, cache_read: int, cache_write: int, output: int) -> float:
        prompt = uncached + cache_read + cache_write
        if self.long_above is not None and prompt > self.long_above:
            scale = self.long_input / self.input
            inp, out, read = self.long_input, self.long_output, self.cache_read * scale
        else:
            inp, out, read = self.input, self.output, self.cache_read
        return (uncached * inp + cache_write * inp * 1.25 + cache_read * read + output * out) / 1e6


PRICES: Final[dict[str, Price]] = {
    # Opus / Sonnet 5.6 and 5.5: cache reads 0.05x input.
    "claude-opus-5-6": Price(4.0, 20.0, 0.20),
    "claude-sonnet-5-6": Price(2.0, 10.0, 0.10),
    "claude-opus-5-5": Price(4.0, 20.0, 0.20),
    "claude-sonnet-5-5": Price(2.0, 10.0, 0.10),
    # Haiku 5.5: cache reads 0.1x input; prompts over 100K tokens use the $0.50 / $2.50 card.
    "claude-haiku-5-5": Price(0.10, 0.50, 0.01, 100_000, 0.50, 2.50),
    # Fable: cache reads 0.025x input.
    "claude-fable-5-2": Price(8.0, 40.0, 0.20),
    "claude-fable-5-1": Price(10.0, 50.0, 0.25),
    # Only as targets of the server-side refusal fallback, so a declined call stays priced.
    "claude-opus-5": Price(5.0, 25.0, 0.50),
    "claude-opus-4-8": Price(5.0, 25.0, 0.50),
    "claude-sonnet-5": Price(2.0, 10.0, 0.20),
}


def price_for(model: str | None) -> Price | None:
    return PRICES.get(model or "")


def _int(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def usage_cost(model: str | None, usage: Any) -> float | None:
    """USD for one response's ``usage``; None when a model in it has no known price.

    With a server-side fallback the top-level usage covers only the attempt that produced the
    message; ``usage.iterations`` lists every attempt (declined ones included) with its own
    model, so it is summed when present."""
    iterations = getattr(usage, "iterations", None)
    entries: list[tuple[str | None, Any]] = []
    if isinstance(iterations, list) and iterations:
        items = cast("list[Any]", iterations)
        for it in items:
            if getattr(it, "type", None) not in ("message", "fallback_message"):
                return None  # compaction/advisor entries: not priced here
            entries.append((getattr(it, "model", None) or model, it))
    else:
        entries.append((model, usage))
    total = 0.0
    for m, u in entries:
        price = price_for(m)
        if price is None:
            return None
        total += price.cost(
            uncached=_int(getattr(u, "input_tokens", 0)),
            cache_read=_int(getattr(u, "cache_read_input_tokens", 0)),
            cache_write=_int(getattr(u, "cache_creation_input_tokens", 0)),
            output=_int(getattr(u, "output_tokens", 0)),
        )
    return total


# ---------------------------------------------------------------------------- request
def validate_effort(value: str | None, name: str = "LLM_EFFORT") -> str | None:
    if value is None:
        return None
    v = value.strip().lower()
    if not v:
        return None
    if v not in EFFORTS:
        raise ValueError(f"{name} must be one of {', '.join(EFFORTS)}")
    return v


def system_blocks(text: str) -> list[dict[str, Any]]:
    """The stable prompt first, marked for caching; the personality fragment (if any) after the
    breakpoint, so every server shares the cached prefix."""
    stable, variable = prompts.split_cacheable(text)
    blocks: list[dict[str, Any]] = [
        {"type": "text", "text": stable, "cache_control": {"type": "ephemeral"}}
    ]
    if variable:
        blocks.append({"type": "text", "text": variable})
    return blocks


def split_messages(messages: ChatMessages) -> tuple[str, list[dict[str, Any]]]:
    """OpenAI-style chat messages -> (system text, Messages API ``messages``)."""
    system: list[str] = []
    convo: list[dict[str, Any]] = []
    for m in messages:
        role, content = m.get("role", "user"), m.get("content", "")
        if role == "system":
            system.append(content)
        else:
            convo.append(
                {"role": "assistant" if role == "assistant" else "user", "content": content}
            )
    if not convo or convo[0]["role"] != "user":
        convo.insert(0, {"role": "user", "content": "(no data)"})
    return "\n\n".join(system), convo


def build_request(
    model: str, messages: ChatMessages, *, max_tokens: int, effort: str
) -> tuple[bool, dict[str, Any]]:
    """(use the beta API, keyword arguments for ``messages.stream``)."""
    system, convo = split_messages(messages)
    kwargs: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens + THINKING_HEADROOM,
        "messages": convo,
        "output_config": {"effort": effort},
    }
    if system:
        kwargs["system"] = system_blocks(system)
    beta = model in SERVER_FALLBACK_MODELS
    if beta:
        kwargs["betas"] = [FALLBACK_BETA]
        kwargs["fallbacks"] = "default"
    return beta, kwargs


# ---------------------------------------------------------------------------- client
class AnthropicClient:
    """One persistent ``AsyncAnthropic`` per model role, implementing :class:`ChatModel`.

    Pass ``client`` to share a connection pool (and its key) between several of them."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        effort: str = DEFAULT_EFFORT,
        timeout: float = 30,
        deadline: float | None = None,
        deadline_cap: float | None = None,
        first_text_deadline: float | None = None,
        client: Any = None,
    ) -> None:
        self.model = model
        self.effort = effort
        self.timeout = timeout
        self.deadline = deadline
        # As in arbiter.llm.LLMClient.
        self.deadline_cap = deadline_cap
        self.first_text_deadline = first_text_deadline
        self._http: Any = None
        if client is None:
            self._http = make_http_client()
            client = AsyncAnthropic(
                api_key=api_key,
                timeout=timeout,
                max_retries=0,  # arbiter.resilience retries (bounded, jittered, Retry-After)
                http_client=self._http,
            )
            self._owner = True
        else:
            self._owner = False
        self._client: Any = client
        self.base_url = str(getattr(client, "base_url", ""))

    @property
    def client(self) -> Any:
        return self._client

    async def warm_up(self) -> bool:
        """Open a pooled connection (DNS + TCP + TLS) without spending tokens. Never raises."""
        if self._http is None:
            return False
        try:
            await self._http.request("HEAD", self.base_url, timeout=5.0)
        except Exception as exc:  # noqa: BLE001 - best effort only
            log.debug("LLM warm-up to %s failed: %s", self.base_url, type(exc).__name__)
            return False
        return True

    def deadline_for(self, max_tokens: int, reasoning_off: bool = False) -> float:
        del reasoning_off  # thinking is always on (adaptive): the reasoning-on deadline applies
        if self.deadline is not None and self.deadline > 0:
            return self.deadline
        return min(auto_deadline(max_tokens, True), self.deadline_cap or math.inf)

    def request(
        self, messages: ChatMessages, *, max_tokens: int, reasoning_off: bool = False
    ) -> tuple[bool, dict[str, Any]]:
        effort = LOWEST_EFFORT if reasoning_off else self.effort
        return build_request(self.model, messages, max_tokens=max_tokens, effort=effort)

    async def complete(
        self,
        messages: ChatMessages,
        *,
        json_mode: bool = False,
        max_tokens: int = 400,
        reasoning_off: bool = False,
        info: CallInfo | None = None,
    ) -> str:
        # json_mode: the selector / planner prompts demand one JSON object and the parser
        # tolerates chatter around it; no response_format exists here (and no prefill).
        del json_mode
        parts = [
            c
            async for c in self._run(
                messages,
                max_tokens=max_tokens,
                reasoning_off=reasoning_off,
                info=info,
                streamed=False,
            )
        ]
        return "".join(parts)

    def stream(
        self,
        messages: ChatMessages,
        *,
        max_tokens: int = 400,
        reasoning_off: bool = False,
        info: CallInfo | None = None,
    ) -> AsyncIterator[str]:
        return self._run(
            messages, max_tokens=max_tokens, reasoning_off=reasoning_off, info=info, streamed=True
        )

    async def _run(
        self,
        messages: ChatMessages,
        *,
        max_tokens: int,
        reasoning_off: bool,
        info: CallInfo | None,
        streamed: bool,
    ) -> AsyncIterator[str]:
        got = info if info is not None else CallInfo()
        state = _Usage()
        beta, kwargs = self.request(messages, max_tokens=max_tokens, reasoning_off=reasoning_off)
        api: Any = self._client.beta.messages if beta else self._client.messages
        deadline = self.deadline_for(max_tokens, reasoning_off)
        loop = asyncio.get_running_loop()
        end = loop.time() + deadline
        until_text = min(deadline, self.first_text_deadline or deadline)
        text_end = end - deadline + until_text
        manager: Any = None
        opened = False
        first = False
        kind = "stream" if streamed else "complete"
        try:
            # Per-request idle timeout: the selector shares the arbiter's SDK client.
            manager = api.stream(**kwargs, timeout=self.timeout)
            # Per-step timeouts against one wall-clock end, as in arbiter.llm.LLMClient.stream.
            stream = await asyncio.wait_for(manager.__aenter__(), max(0.0, text_end - loop.time()))
            opened = True
            it = stream.__aiter__()
            while True:
                try:
                    left = (end if first else text_end) - loop.time()
                    event = await asyncio.wait_for(anext(it), max(0.0, left))
                except StopAsyncIteration:
                    break
                text = state.feed(event)
                if text:
                    if streamed and not first:
                        telemetry.note_first_token()
                    first = True
                    yield text
            state.fill(got, self.model)
            if state.stop_reason == "refusal":
                log.warning(
                    "LLM %s %s: refused (category %s)", kind, self.model, state.refusal_category
                )
                raise LLMError(msg.LLM_REFUSED, kind="llm_refused")
        except LLMError:
            raise
        except TimeoutError:  # ours: anthropic.APITimeoutError is no TimeoutError
            err = deadline_error(self.model, kind, deadline if first else until_text)
            raise err from err.__cause__
        except Exception as exc:
            raise translate(exc) from exc
        finally:
            if opened:
                # Counted once the stream opened, however it ends: completed, failed mid-way,
                # or closed early (as LLMClient.stream; failed attempts aren't calls).
                state.fill(got, self.model)
                note_call(state.model or self.model, got, streamed=streamed)
                if manager is not None:
                    try:
                        await manager.__aexit__(None, None, None)
                    except Exception as exc:  # noqa: BLE001 - releasing the connection only
                        log.debug("closing the Anthropic stream failed: %s", type(exc).__name__)
        log_call(self.model, kind, max_tokens, got)

    async def aclose(self) -> None:
        if self._owner:
            await self._client.close()


@dataclass(frozen=True, slots=True)
class _Counts:
    input_tokens: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int
    output_tokens: int


class _Usage:
    """Accumulates one response from its stream events (``message_start`` / ``message_delta``
    carry the model, usage and stop reason; ``content_block_delta`` the text)."""

    def __init__(self) -> None:
        self.model: str | None = None
        self.stop_reason: str | None = None
        self.refusal_category: str | None = None
        self.input_tokens: int | None = None
        self.cache_read: int | None = None
        self.cache_write: int | None = None
        self.output_tokens: int | None = None
        self.thinking_tokens: int | None = None
        self.usage: Any = None

    def _take_usage(self, usage: Any) -> None:
        if usage is None:
            return
        self.usage = usage
        for attr, field in (
            ("input_tokens", "input_tokens"),
            ("cache_read_input_tokens", "cache_read"),
            ("cache_creation_input_tokens", "cache_write"),
            ("output_tokens", "output_tokens"),
        ):
            v = getattr(usage, attr, None)
            if isinstance(v, int) and not isinstance(v, bool):
                setattr(self, field, v)
        details = getattr(usage, "output_tokens_details", None)
        thinking = getattr(details, "thinking_tokens", None)
        if isinstance(thinking, int):
            self.thinking_tokens = thinking

    def feed(self, event: Any) -> str:
        """Record one stream event; the visible text it adds ("" for anything else)."""
        etype = getattr(event, "type", None)
        if etype == "content_block_delta":
            delta = getattr(event, "delta", None)
            if getattr(delta, "type", None) == "text_delta":
                return str(getattr(delta, "text", "") or "")
            return ""  # thinking / signature deltas never reach Discord
        if etype == "content_block_start":
            block = getattr(event, "content_block", None)
            if getattr(block, "type", None) == "fallback":
                # Server-side fallback mid-stream: the rest comes from another model.
                to_model = getattr(getattr(block, "to", None), "model", None)
                if isinstance(to_model, str) and to_model:
                    self.model = to_model
            return ""
        if etype == "message_start":
            message = getattr(event, "message", None)
            model = getattr(message, "model", None)
            if isinstance(model, str) and model:
                self.model = model  # with a server-side fallback: the model that answers
            self._take_usage(getattr(message, "usage", None))
        elif etype == "message_delta":
            delta = getattr(event, "delta", None)
            reason = getattr(delta, "stop_reason", None)
            if isinstance(reason, str):
                self.stop_reason = reason
            details = getattr(delta, "stop_details", None)
            category = getattr(details, "category", None)
            if isinstance(category, str):
                self.refusal_category = category
            self._take_usage(getattr(event, "usage", None))
        return ""

    def fill(self, info: CallInfo, model: str) -> None:
        if self.stop_reason is not None:
            info.finish_reason = _FINISH.get(self.stop_reason, self.stop_reason)
        if self.input_tokens is None and self.output_tokens is None:
            return
        uncached = self.input_tokens or 0
        read = self.cache_read or 0
        write = self.cache_write or 0
        # prompt_tokens keeps the OpenAI meaning (cached tokens included) for /arbiter status.
        info.prompt_tokens = uncached + read + write
        info.completion_tokens = self.output_tokens
        info.cached_tokens = read
        info.cache_write_tokens = write
        info.reasoning_tokens = self.thinking_tokens
        # Priced from the merged counts (a message_delta may omit input/cache fields); only
        # the per-attempt iterations of a server-side fallback come from the raw usage.
        merged = _Counts(uncached, read, write, self.output_tokens or 0)
        iterations = getattr(self.usage, "iterations", None)
        info.cost = usage_cost(
            self.model or model,
            merged if not iterations else SimpleNamespace(iterations=iterations),
        )


def make_http_client() -> Any:
    """The SDK's default async HTTP client with long-lived keep-alive connections."""
    return anthropic.DefaultAsyncHttpxClient(
        limits=httpx2.Limits(
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=KEEPALIVE_EXPIRY_SECONDS,
        )
    )


def translate(exc: BaseException) -> LLMError:
    """Typed anthropic SDK exceptions -> LLMError (its ``__cause__`` drives arbiter.resilience:
    429 / >= 500 / connection errors are transient, other 4xx are not)."""
    if isinstance(exc, anthropic.APITimeoutError | TimeoutError | httpx2.TimeoutException):
        return LLMError(msg.LLM_TIMEOUT, cause=exc)
    if isinstance(exc, anthropic.APIStatusError) and exc.status_code < 400:
        # A mid-stream SSE `error` event (HTTP 200 stream): classify by its error type.
        status = _ERROR_TYPE_STATUS.get(str(getattr(exc, "type", "") or ""), 502)
        log.warning("LLM API error mid-stream: %s (as HTTP %s)", getattr(exc, "type", "?"), status)
        if status == 429:
            return LLMError(msg.LLM_RATE_LIMITED, cause=exc, kind="llm_rate_limited", status=429)
        return LLMError(msg.LLM_ERROR, cause=exc, status=status)
    if isinstance(exc, anthropic.RateLimitError):
        return LLMError(msg.LLM_RATE_LIMITED, cause=exc, kind="llm_rate_limited")
    if isinstance(exc, anthropic.AuthenticationError | anthropic.PermissionDeniedError):
        log.error("LLM authentication failed (check ANTHROPIC_API_KEY)")
        return LLMError(msg.LLM_AUTH, cause=exc, kind="llm_auth")
    if isinstance(exc, anthropic.APIConnectionError | httpx2.TransportError):
        return LLMError(msg.LLM_UNREACHABLE, cause=exc)
    if isinstance(exc, anthropic.APIStatusError):
        log.warning("LLM API error: status %s (%s)", exc.status_code, type(exc).__name__)
        return LLMError(msg.LLM_ERROR, cause=exc)
    if isinstance(exc, anthropic.APIError):  # e.g. a response the SDK could not validate
        log.warning("LLM API error: %s", type(exc).__name__)
        return LLMError(msg.LLM_ERROR, cause=exc)
    log.exception("Unexpected LLM failure", exc_info=exc)  # noqa: LOG004 - exc_info is explicit
    return LLMError(msg.LLM_UNEXPECTED, cause=exc, kind="llm_unexpected")


# ---------------------------------------------------------------------------- wiring
@dataclass(slots=True)
class AnthropicClients:
    arbiter: AnthropicClient
    selector: AnthropicClient
    fallback: AnthropicClient | None


def build_clients(settings: Settings) -> AnthropicClients:
    """Arbiter, selector and (optional) fallback clients for LLM_PROVIDER=anthropic. All share
    one connection pool and ANTHROPIC_API_KEY; the fallback is another Anthropic model."""
    key = settings.anthropic_api_key
    assert key is not None  # noqa: S101 - Settings validation requires it for this provider
    ignored = [
        name
        for name, value in (
            ("SELECTOR_BASE_URL", settings.selector_base_url),
            ("SELECTOR_API_KEY", settings.selector_api_key),
            ("LLM_FALLBACK_BASE_URL", settings.llm_fallback_base_url),
            ("LLM_FALLBACK_API_KEY", settings.llm_fallback_api_key),
            ("LLM_FALLBACK_REASONING", settings.llm_fallback_reasoning),
        )
        if value is not None
    ]
    if ignored:  # names only, never values
        log.warning("LLM_PROVIDER=anthropic ignores %s", ", ".join(ignored))
    deadline = settings.llm_deadline_seconds or None
    arbiter = AnthropicClient(
        api_key=key.get_secret_value(),
        model=settings.llm_model,
        effort=settings.llm_effort,
        timeout=settings.llm_timeout_seconds,
        deadline=deadline,
        deadline_cap=CALL_DEADLINE_CAP,
        first_text_deadline=settings.first_text_deadline,
    )
    selector = AnthropicClient(
        api_key="",
        model=settings.effective_selector_model,
        effort=settings.effective_selector_effort,
        timeout=min(settings.selector_timeout_seconds, settings.llm_timeout_seconds),
        deadline=settings.selector_deadline,
        client=arbiter.client,
    )
    fallback = None
    if settings.llm_fallback_model:
        fallback = AnthropicClient(
            api_key="",
            model=settings.llm_fallback_model,
            effort=settings.llm_effort,
            timeout=settings.llm_timeout_seconds,
            deadline=deadline,
            deadline_cap=CALL_DEADLINE_CAP,
            client=arbiter.client,
        )
    return AnthropicClients(arbiter, selector, fallback)
