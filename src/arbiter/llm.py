"""Thin async wrapper around an OpenAI-compatible chat completions endpoint (SPEC §4, §8)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, cast

import anthropic
import httpx2  # both SDKs (anthropic, openai >= 3) run on httpx2
import openai
from openai import AsyncOpenAI

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletion

from arbiter import messages as msg
from arbiter import telemetry

try:  # openai >= 3 ships on httpx2; older releases on httpx
    import httpx2 as _httpx  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - depends on the installed openai
    import httpx as _httpx  # type: ignore[import-not-found,no-redef]

log = logging.getLogger(__name__)

# Summons are minutes apart; httpx's default 5 s keep-alive would make nearly every summon pay
# DNS + TCP + TLS again. Idle connections are kept for 5 minutes instead.
KEEPALIVE_EXPIRY_SECONDS = 300.0

ChatMessages = Sequence[dict[str, str]]

# SDK exception families of both providers (LLM_PROVIDER=openrouter uses openai, =anthropic the
# anthropic SDK): arbiter.resilience classifies an LLMError by its cause through these.
# Raw transport errors (httpx2) can surface while an SSE stream is being read: the SDKs only
# wrap them in APIConnectionError / APITimeoutError while the request is being sent.
CONNECTION_ERRORS = (
    openai.APIConnectionError,
    anthropic.APIConnectionError,
    httpx2.TransportError,
)
SDK_TIMEOUT_ERRORS = (  # idle timeouts
    openai.APITimeoutError,
    anthropic.APITimeoutError,
    httpx2.TimeoutException,
)
SDK_API_ERRORS = (openai.APIError, anthropic.APIError)

# Hard wall-clock bound per call (round 12). LLM_TIMEOUT_SECONDS is an *idle* timeout: a provider
# that keeps sending SSE keep-alive comments (": OPENROUTER PROCESSING") never trips it, so one
# call could hang a summon forever. The automatic deadline is generous so it never cuts a
# legitimate answer: 60 s with reasoning off, 180 s with reasoning on, plus 1 s per 40 tokens
# above 1600 (retries with twice the budget get more time).
DEADLINE_REASONING_OFF = 60.0
DEADLINE_REASONING_ON = 180.0
DEADLINE_FREE_TOKENS = 1600
DEADLINE_TOKENS_PER_SECOND = 40.0
# The arbiter's calls also have to fit in the limit of the whole summon
# (pipeline.SUMMON_DEADLINE_SECONDS, 120 s): a call that only the summon's limit ended would
# never reach the circuit breaker. With a fallback model configured, one that hasn't sent any
# text after FIRST_TEXT_SECONDS (keep-alives don't count) is given up, so the fallback has as
# long again; once text arrives only the deadline applies.
CALL_DEADLINE_CAP = 110.0
FIRST_TEXT_SECONDS = 50.0
SUMMON_MARGIN_SECONDS = 10.0  # a summon's limit over an explicit LLM_DEADLINE_SECONDS


def auto_deadline(max_tokens: int, reasoning_on: bool) -> float:
    base = DEADLINE_REASONING_ON if reasoning_on else DEADLINE_REASONING_OFF
    return base + max(0, max_tokens - DEADLINE_FREE_TOKENS) / DEADLINE_TOKENS_PER_SECOND


class DeadlineExceeded(TimeoutError):
    """The call ran past its hard total deadline (keep-alives don't extend it)."""


# OpenRouter's unified `reasoning` request parameter (docs: /docs/use-cases/reasoning-tokens).
# Reasoning tokens count against max_tokens; a model that "thinks" too long returns
# finish_reason=length with empty or cut-off content. {"effort": "none"} disables reasoning.
REASONING_OFF: dict[str, Any] = {"effort": "none"}
_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")


def reasoning_param(value: str | None) -> dict[str, Any] | None:
    """Map LLM_REASONING to the request's ``reasoning`` object.

    off/none/empty -> {"effort": "none"} (disabled; the default)
    minimal|low|medium|high|xhigh|max -> {"effort": v, "exclude": true}
    <integer>      -> {"max_tokens": n, "exclude": true} (explicit reasoning-token cap)
    default        -> None: send nothing, the provider/model default applies
    """
    v = (value or "").strip().lower()
    if v in ("", "off", "none", "false", "0", "disabled"):
        return dict(REASONING_OFF)
    if v == "default":
        return None
    if v in _EFFORTS:
        return {"effort": v, "exclude": True}
    if v.isdigit():
        return {"max_tokens": int(v), "exclude": True}
    raise ValueError(
        "LLM_REASONING must be off, default, an effort "
        f"({', '.join(_EFFORTS)}) or a token count, got {value!r}"
    )


@dataclass(slots=True)
class CallInfo:
    """Filled in by a call when the caller passes one: why generation stopped and token use."""

    finish_reason: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None
    cached_tokens: int | None = None  # prompt tokens served from the provider's prompt cache
    cache_write_tokens: int | None = None  # prompt tokens written to the cache (Anthropic)
    cost: float | None = None  # USD; OpenRouter reports it as usage.cost (usage accounting)

    @property
    def truncated(self) -> bool:
        return self.finish_reason == "length"


class LLMError(Exception):
    """Failure talking to the model. ``user_message`` is a safe one-liner for Discord;
    ``kind`` a short code for logs/metrics (``llm_timeout``, ``llm_http_503`` …)."""

    def __init__(
        self,
        user_message: str,
        *,
        cause: BaseException | None = None,
        kind: str | None = None,
        status: int | None = None,
    ) -> None:
        super().__init__(user_message)
        self.user_message = user_message
        self.__cause__ = cause
        self._kind = kind
        # The effective HTTP status when the cause's own is misleading (an Anthropic SSE
        # `error` event mid-stream arrives on the stream's 200 response).
        self.status = status

    @property
    def kind(self) -> str:
        if self._kind:
            return self._kind
        status = http_status(self)
        if status is not None:
            return f"llm_http_{status}"
        cause = self.__cause__
        if isinstance(cause, DeadlineExceeded | TimeoutError) or "Timeout" in type(cause).__name__:
            return "llm_timeout"
        if isinstance(cause, CONNECTION_ERRORS):
            return "llm_unreachable"
        if self.user_message == msg.LLM_EMPTY:
            return "llm_empty"
        return "llm_error"


class ChatModel(Protocol):
    @property
    def model(self) -> str: ...

    async def complete(
        self,
        messages: ChatMessages,
        *,
        json_mode: bool = False,
        max_tokens: int = 400,
        reasoning_off: bool = False,
        info: CallInfo | None = None,
    ) -> str: ...

    def stream(
        self,
        messages: ChatMessages,
        *,
        max_tokens: int = 400,
        reasoning_off: bool = False,
        info: CallInfo | None = None,
    ) -> AsyncIterator[str]: ...


class LLMClient:
    """One persistent HTTP client per endpoint; temperature 0; provider prefs via extra_body.

    Pass ``client`` to share one connection pool between several clients (e.g. selector and
    arbiter on the same endpoint with different timeouts/retries)."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = 30,
        provider_prefs: dict[str, Any] | None = None,
        reasoning: dict[str, Any] | None = REASONING_OFF,
        client: AsyncOpenAI | None = None,
        max_retries: int = 0,
        deadline: float | None = None,
        deadline_cap: float | None = None,
        first_text_deadline: float | None = None,
        reasoning_control: bool = True,
        usage_accounting: bool = False,
    ) -> None:
        """``deadline``: hard total seconds per call; None = :func:`auto_deadline`, at most
        ``deadline_cap``. ``first_text_deadline``: seconds a stream may take to its first text.
        ``max_retries``: HTTP-level retries inside the SDK (0: arbiter.resilience retries).
        ``usage_accounting``: send OpenRouter's ``usage: {include: true}`` so responses carry
        ``usage.cost`` — only for OpenRouter URLs (other endpoints may reject the field)."""
        self.model = model
        self.timeout = timeout
        self.deadline = deadline
        self.deadline_cap = deadline_cap
        self.first_text_deadline = first_text_deadline
        # False for endpoints that don't know OpenRouter's ``reasoning`` parameter: a call's
        # ``reasoning_off`` then sends nothing instead of {"effort": "none"}.
        self.reasoning_control = reasoning_control
        self.usage_accounting = usage_accounting
        self.provider_prefs = provider_prefs or {}
        self.reasoning = reasoning
        self.base_url = base_url
        self._http: Any = None
        if client is None:
            self._http = make_http_client()
            client = AsyncOpenAI(
                base_url=base_url,
                api_key=api_key,
                timeout=timeout,
                max_retries=max_retries,
                default_headers={"X-Title": "Arbiter"},
                http_client=self._http,
            )
            self._owner = True
        else:
            if client.max_retries != max_retries:
                client = client.with_options(max_retries=max_retries)  # shares the pool
            self._owner = False
        self._client = client

    @property
    def client(self) -> AsyncOpenAI:
        return self._client

    async def warm_up(self) -> bool:
        """Open a pooled connection to the endpoint (DNS + TCP + TLS) without spending tokens:
        a plain unauthenticated HEAD to the base URL; any HTTP status will do. Never raises."""
        if self._http is None:
            return False
        try:
            await self._http.request("HEAD", self.base_url, timeout=5.0)
        except Exception as exc:  # noqa: BLE001 - best effort only
            log.debug("LLM warm-up to %s failed: %s", self.base_url, type(exc).__name__)
            return False
        return True

    def deadline_for(self, max_tokens: int, reasoning_off: bool = False) -> float:
        if self.deadline is not None and self.deadline > 0:
            return self.deadline
        off = reasoning_off and self.reasoning_control
        reasoning_on = not off and self.reasoning != REASONING_OFF
        return min(auto_deadline(max_tokens, reasoning_on), self.deadline_cap or math.inf)

    def _extra_body(self, reasoning_off: bool = False) -> dict[str, Any] | None:
        body: dict[str, Any] = {}
        if self.provider_prefs:
            body["provider"] = self.provider_prefs
        reasoning = REASONING_OFF if reasoning_off and self.reasoning_control else self.reasoning
        if reasoning is not None:
            body["reasoning"] = reasoning
        if self.usage_accounting:
            body["usage"] = {"include": True}
        return body or None

    async def complete(
        self,
        messages: ChatMessages,
        *,
        json_mode: bool = False,
        max_tokens: int = 400,
        reasoning_off: bool = False,
        info: CallInfo | None = None,
    ) -> str:
        kwargs: dict[str, Any] = {}
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        deadline = self.deadline_for(max_tokens, reasoning_off)
        try:
            async with asyncio.timeout(deadline):
                # **kwargs (response_format) defeats overload matching: name the result type.
                resp = cast(
                    "ChatCompletion",
                    await self._client.chat.completions.create(  # pyright: ignore[reportUnknownMemberType]
                        model=self.model,
                        messages=list(messages),  # type: ignore[arg-type]
                        temperature=0,
                        max_tokens=max_tokens,
                        extra_body=self._extra_body(reasoning_off),
                        timeout=self.timeout,
                        **kwargs,
                    ),
                )
        except TimeoutError:  # ours: openai.APITimeoutError is no TimeoutError
            err = deadline_error(self.model, "complete", deadline)
            raise err from err.__cause__
        except Exception as exc:
            raise _translate(exc) from exc
        if not resp.choices:
            raise LLMError(msg.LLM_EMPTY)
        got = info if info is not None else CallInfo()
        got.finish_reason = resp.choices[0].finish_reason
        _fill_usage(got, getattr(resp, "usage", None))
        log_call(self.model, "complete", max_tokens, got)
        note_call(self.model, got, streamed=False)
        return resp.choices[0].message.content or ""

    async def stream(
        self,
        messages: ChatMessages,
        *,
        max_tokens: int = 400,
        reasoning_off: bool = False,
        info: CallInfo | None = None,
    ) -> AsyncIterator[str]:
        got = info if info is not None else CallInfo()
        deadline = self.deadline_for(max_tokens, reasoning_off)
        loop = asyncio.get_running_loop()
        end = loop.time() + deadline
        # Until the first text, the sooner of the two deadlines counts.
        until_text = min(deadline, self.first_text_deadline or deadline)
        text_end = end - deadline + until_text
        stream: Any = None
        first = False
        try:
            # Per-step timeouts against one wall-clock end: the time the consumer spends
            # between chunks counts too, and a timeout never fires inside the consumer's code.
            stream = await asyncio.wait_for(
                self._client.chat.completions.create(
                    model=self.model,
                    messages=list(messages),  # type: ignore[arg-type]
                    temperature=0,
                    max_tokens=max_tokens,
                    stream=True,
                    stream_options={"include_usage": True},
                    extra_body=self._extra_body(reasoning_off),
                    timeout=self.timeout,
                ),
                max(0.0, text_end - loop.time()),
            )
            it = stream.__aiter__()
            while True:
                try:
                    left = (end if first else text_end) - loop.time()
                    chunk = await asyncio.wait_for(anext(it), max(0.0, left))
                except StopAsyncIteration:
                    break
                if getattr(chunk, "usage", None) is not None:
                    _fill_usage(got, chunk.usage)
                if not chunk.choices:
                    continue
                choice = chunk.choices[0]
                if choice.finish_reason:
                    got.finish_reason = choice.finish_reason
                delta = choice.delta
                if delta is not None and delta.content:
                    if not first:
                        first = True
                        telemetry.note_first_token()
                    yield delta.content
        except LLMError:
            raise
        except TimeoutError:  # ours: openai.APITimeoutError is no TimeoutError
            err = deadline_error(self.model, "stream", deadline if first else until_text)
            raise err from err.__cause__
        except Exception as exc:
            raise _translate(exc) from exc
        finally:
            if stream is not None:
                # Counted however the call ends: completed, failed mid-way, or closed early by
                # the consumer (e.g. a cached verdict found from the header) — with whatever
                # usage arrived by then.
                note_call(self.model, got, streamed=True)
                # Release the connection now (a keep-alive-only stream would hold it open).
                close = getattr(stream, "close", None)
                if close is not None:
                    with contextlib.suppress(Exception):  # best effort
                        await close()
        log_call(self.model, "stream", max_tokens, got)

    async def aclose(self) -> None:
        if self._owner:
            await self._client.close()


def make_http_client() -> Any:
    """openai's default async HTTP client with long-lived keep-alive connections."""
    return openai.DefaultAsyncHttpxClient(
        limits=_httpx.Limits(  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=KEEPALIVE_EXPIRY_SECONDS,
        )
    )


def _usage_cost(usage: Any) -> Any:
    if isinstance(usage, dict):
        return cast("dict[str, Any]", usage).get("cost")
    return getattr(usage, "cost", None)


def _fill_usage(info: CallInfo, usage: Any) -> None:
    if usage is None:
        return
    info.prompt_tokens = getattr(usage, "prompt_tokens", None)
    info.completion_tokens = getattr(usage, "completion_tokens", None)
    details = getattr(usage, "completion_tokens_details", None)
    if isinstance(details, dict):
        info.reasoning_tokens = cast("dict[str, Any]", details).get("reasoning_tokens")
    elif details is not None:
        info.reasoning_tokens = getattr(details, "reasoning_tokens", None)
    cost = _usage_cost(usage)
    if isinstance(cost, int | float) and not isinstance(cost, bool) and cost >= 0:
        info.cost = float(cost)
    prompt_details = getattr(usage, "prompt_tokens_details", None)
    if isinstance(prompt_details, dict):
        info.cached_tokens = cast("dict[str, Any]", prompt_details).get("cached_tokens")
    elif prompt_details is not None:
        info.cached_tokens = getattr(prompt_details, "cached_tokens", None)


def note_call(model: str, info: CallInfo, *, streamed: bool) -> None:
    telemetry.note_llm_call(
        model,
        prompt_tokens=info.prompt_tokens,
        completion_tokens=info.completion_tokens,
        cached_tokens=info.cached_tokens,
        cost=info.cost,
        streamed=streamed,
    )


def log_call(model: str, kind: str, max_tokens: int, info: CallInfo) -> None:
    log.debug(
        "LLM %s %s: finish_reason=%s prompt=%s cached=%s completion=%s reasoning=%s "
        "max_tokens=%s cost=%s",
        kind,
        model,
        info.finish_reason,
        info.prompt_tokens,
        info.cached_tokens,
        info.completion_tokens,
        info.reasoning_tokens,
        max_tokens,
        info.cost,
    )
    if info.truncated:
        log.warning(
            "LLM %s %s hit max_tokens=%s (finish_reason=length; completion=%s, reasoning=%s)",
            kind,
            model,
            max_tokens,
            info.completion_tokens,
            info.reasoning_tokens,
        )


def http_status(exc: BaseException | None) -> int | None:
    """HTTP status behind an LLMError (its cause), if any."""
    if isinstance(exc, LLMError) and exc.status is not None:
        return exc.status
    cause = getattr(exc, "__cause__", None) if isinstance(exc, LLMError) else exc
    return getattr(cause, "status_code", None)


def deadline_error(model: str, kind: str, deadline: float) -> LLMError:
    log.warning("LLM %s %s: hard deadline of %.0fs exceeded; call abandoned", kind, model, deadline)
    return LLMError(msg.LLM_TIMEOUT, cause=DeadlineExceeded(f"deadline {deadline:.0f}s"))


def _translate(exc: BaseException) -> LLMError:
    if isinstance(exc, openai.APITimeoutError | TimeoutError):
        return LLMError(msg.LLM_TIMEOUT, cause=exc)
    if isinstance(exc, openai.RateLimitError):
        return LLMError(msg.LLM_RATE_LIMITED, cause=exc, kind="llm_rate_limited")
    if isinstance(exc, openai.AuthenticationError | openai.PermissionDeniedError):
        log.error("LLM authentication failed (check LLM_API_KEY)")
        return LLMError(msg.LLM_AUTH, cause=exc, kind="llm_auth")
    if isinstance(exc, httpx2.TimeoutException):
        return LLMError(msg.LLM_TIMEOUT, cause=exc)  # mid-stream idle timeout
    if isinstance(exc, CONNECTION_ERRORS):
        return LLMError(msg.LLM_UNREACHABLE, cause=exc)
    if isinstance(exc, openai.APIStatusError):
        log.warning("LLM API error: status %s", exc.status_code)
        return LLMError(msg.LLM_ERROR, cause=exc)
    log.exception("Unexpected LLM failure", exc_info=exc)  # noqa: LOG004 - exc_info is explicit
    return LLMError(msg.LLM_UNEXPECTED, cause=exc, kind="llm_unexpected")
