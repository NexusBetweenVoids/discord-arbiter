"""Thin async wrapper around an OpenAI-compatible chat completions endpoint (SPEC §4, §8)."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import openai
from openai import AsyncOpenAI

log = logging.getLogger(__name__)

ChatMessages = Sequence[dict[str, str]]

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

    @property
    def truncated(self) -> bool:
        return self.finish_reason == "length"


class LLMError(Exception):
    """Failure talking to the model. ``user_message`` is a safe one-liner for Discord."""

    def __init__(self, user_message: str, *, cause: BaseException | None = None) -> None:
        super().__init__(user_message)
        self.user_message = user_message
        self.__cause__ = cause


class ChatModel(Protocol):
    model: str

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
    """One persistent HTTP client per endpoint; temperature 0; provider prefs via extra_body."""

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
    ) -> None:
        self.model = model
        self.timeout = timeout
        self.provider_prefs = provider_prefs or {}
        self.reasoning = reasoning
        self._client = client or AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
            timeout=timeout,
            max_retries=1,
            default_headers={"X-Title": "Arbiter"},
        )

    def _extra_body(self, reasoning_off: bool = False) -> dict[str, Any] | None:
        body: dict[str, Any] = {}
        if self.provider_prefs:
            body["provider"] = self.provider_prefs
        reasoning = REASONING_OFF if reasoning_off else self.reasoning
        if reasoning is not None:
            body["reasoning"] = reasoning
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
        try:
            resp = await self._client.chat.completions.create(
                model=self.model,
                messages=list(messages),  # type: ignore[arg-type]
                temperature=0,
                max_tokens=max_tokens,
                extra_body=self._extra_body(reasoning_off),
                timeout=self.timeout,
                **kwargs,
            )
        except Exception as exc:
            raise _translate(exc) from exc
        if not resp.choices:
            raise LLMError("⚠️ AI provider returned nothing, try again")
        got = info if info is not None else CallInfo()
        got.finish_reason = resp.choices[0].finish_reason
        _fill_usage(got, getattr(resp, "usage", None))
        _log_call(self.model, "complete", max_tokens, got)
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
        try:
            stream = await self._client.chat.completions.create(
                model=self.model,
                messages=list(messages),  # type: ignore[arg-type]
                temperature=0,
                max_tokens=max_tokens,
                stream=True,
                stream_options={"include_usage": True},
                extra_body=self._extra_body(reasoning_off),
                timeout=self.timeout,
            )
            async for chunk in stream:
                if getattr(chunk, "usage", None) is not None:
                    _fill_usage(got, chunk.usage)
                if not chunk.choices:
                    continue
                choice = chunk.choices[0]
                if choice.finish_reason:
                    got.finish_reason = choice.finish_reason
                delta = choice.delta
                if delta is not None and delta.content:
                    yield delta.content
        except LLMError:
            raise
        except Exception as exc:
            raise _translate(exc) from exc
        _log_call(self.model, "stream", max_tokens, got)

    async def aclose(self) -> None:
        await self._client.close()


def _fill_usage(info: CallInfo, usage: Any) -> None:
    if usage is None:
        return
    info.prompt_tokens = getattr(usage, "prompt_tokens", None)
    info.completion_tokens = getattr(usage, "completion_tokens", None)
    details = getattr(usage, "completion_tokens_details", None)
    if isinstance(details, dict):
        info.reasoning_tokens = details.get("reasoning_tokens")
    elif details is not None:
        info.reasoning_tokens = getattr(details, "reasoning_tokens", None)


def _log_call(model: str, kind: str, max_tokens: int, info: CallInfo) -> None:
    log.debug(
        "LLM %s %s: finish_reason=%s prompt=%s completion=%s reasoning=%s max_tokens=%s",
        kind,
        model,
        info.finish_reason,
        info.prompt_tokens,
        info.completion_tokens,
        info.reasoning_tokens,
        max_tokens,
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
    cause = getattr(exc, "__cause__", None) if isinstance(exc, LLMError) else exc
    return getattr(cause, "status_code", None)


def _translate(exc: BaseException) -> LLMError:
    if isinstance(exc, openai.APITimeoutError | TimeoutError):
        return LLMError("⚠️ AI provider timed out, try again", cause=exc)
    if isinstance(exc, openai.RateLimitError):
        return LLMError("⚠️ AI provider is rate limiting, try again in a minute", cause=exc)
    if isinstance(exc, openai.AuthenticationError | openai.PermissionDeniedError):
        log.error("LLM authentication failed (check LLM_API_KEY)")
        return LLMError("⚠️ AI provider rejected the bot's credentials", cause=exc)
    if isinstance(exc, openai.APIConnectionError):
        return LLMError("⚠️ Couldn't reach the AI provider, try again", cause=exc)
    if isinstance(exc, openai.APIStatusError):
        log.warning("LLM API error: status %s", exc.status_code)
        return LLMError("⚠️ AI provider error, try again", cause=exc)
    log.exception("Unexpected LLM failure", exc_info=exc)
    return LLMError("⚠️ Something went wrong talking to the AI, try again", cause=exc)
