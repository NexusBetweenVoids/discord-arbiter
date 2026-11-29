"""Thin async wrapper around an OpenAI-compatible chat completions endpoint (SPEC §4, §8)."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Sequence
from typing import Any, Protocol

import openai
from openai import AsyncOpenAI

log = logging.getLogger(__name__)

ChatMessages = Sequence[dict[str, str]]


class LLMError(Exception):
    """Failure talking to the model. ``user_message`` is a safe one-liner for Discord."""

    def __init__(self, user_message: str, *, cause: BaseException | None = None) -> None:
        super().__init__(user_message)
        self.user_message = user_message
        self.__cause__ = cause


class ChatModel(Protocol):
    model: str

    async def complete(
        self, messages: ChatMessages, *, json_mode: bool = False, max_tokens: int = 400
    ) -> str: ...

    def stream(self, messages: ChatMessages, *, max_tokens: int = 400) -> AsyncIterator[str]: ...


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
        client: AsyncOpenAI | None = None,
    ) -> None:
        self.model = model
        self.timeout = timeout
        self.provider_prefs = provider_prefs or {}
        self._client = client or AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
            timeout=timeout,
            max_retries=1,
            default_headers={"X-Title": "Arbiter"},
        )

    def _extra_body(self) -> dict[str, Any] | None:
        return {"provider": self.provider_prefs} if self.provider_prefs else None

    async def complete(
        self, messages: ChatMessages, *, json_mode: bool = False, max_tokens: int = 400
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
                extra_body=self._extra_body(),
                timeout=self.timeout,
                **kwargs,
            )
        except Exception as exc:
            raise _translate(exc) from exc
        if not resp.choices:
            raise LLMError("⚠️ AI provider returned nothing, try again")
        return resp.choices[0].message.content or ""

    async def stream(self, messages: ChatMessages, *, max_tokens: int = 400) -> AsyncIterator[str]:
        try:
            stream = await self._client.chat.completions.create(
                model=self.model,
                messages=list(messages),  # type: ignore[arg-type]
                temperature=0,
                max_tokens=max_tokens,
                stream=True,
                extra_body=self._extra_body(),
                timeout=self.timeout,
            )
            async for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if delta is not None and delta.content:
                    yield delta.content
        except LLMError:
            raise
        except Exception as exc:
            raise _translate(exc) from exc

    async def aclose(self) -> None:
        await self._client.close()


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
