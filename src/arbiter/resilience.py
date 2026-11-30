"""LLM call resilience (round 12): bounded retries, an optional fallback model and a circuit
breaker around :class:`arbiter.llm.LLMClient`.

* **Retries** — only failures that happen *before any output* and are transient by nature
  (HTTP 429 / 5xx / 408, connection errors) are retried, with full-jitter exponential backoff
  or the provider's ``Retry-After`` when that fits (``MAX_RETRY_AFTER``). Timeouts are not
  retried here (the hard deadline already bounds them; the fallback model gets a turn instead).
  The SDK's own retries are off (``max_retries=0``) so nothing retries twice.
* **Fallback** — when the primary model fails for a provider-side reason (not a user/config
  error such as 400/401/403/413) before streaming anything, the same request goes to
  ``LLM_FALLBACK_MODEL`` once. Logged, counted and shown in ``/arbiter status``.
* **Circuit breaker** — ``threshold`` consecutive provider failures within ``window`` seconds
  open the circuit: calls fail fast (one-line error, or straight to the fallback) for
  ``cooldown`` seconds; then one probe call is let through, and its success closes it again.
"""

from __future__ import annotations

import asyncio
import email.utils
import logging
import random
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from arbiter import messages as msg
from arbiter import telemetry
from arbiter.llm import (
    CONNECTION_ERRORS,
    SDK_API_ERRORS,
    SDK_TIMEOUT_ERRORS,
    CallInfo,
    ChatMessages,
    ChatModel,
    DeadlineExceeded,
    LLMError,
    http_status,
)

log = logging.getLogger(__name__)

BASE_BACKOFF = 0.5
MAX_BACKOFF = 8.0
MAX_RETRY_AFTER = 20.0  # a longer Retry-After is not waited for: fail (or fall back) instead
DEFAULT_THRESHOLD = 5
DEFAULT_WINDOW = 120.0
DEFAULT_COOLDOWN = 60.0
# Provider-side HTTP statuses: 404 covers OpenRouter's "model gone / no endpoints available".
# Both providers' SDK exceptions carry ``status_code`` (Anthropic's 529 overloaded is >= 500).
PROVIDER_STATUSES = frozenset({404, 408, 409, 425, 429})
RETRYABLE_STATUSES = frozenset({408, 409, 425, 429})


class CircuitOpenError(LLMError):
    """Failing fast: the provider failed repeatedly and is cooling off."""

    def __init__(self, retry_in: float) -> None:
        super().__init__(msg.LLM_CIRCUIT_OPEN, kind="circuit_open")
        self.retry_in = retry_in


def is_provider_failure(exc: BaseException) -> bool:
    """A failure of the provider (counts for the breaker, eligible for the fallback), as
    opposed to one caused by the request or the configuration (400/401/403/413/422 …)."""
    if isinstance(exc, CircuitOpenError) or not isinstance(exc, LLMError):
        return False
    status = http_status(exc)
    if status is not None:
        return status in PROVIDER_STATUSES or status >= 500
    cause = exc.__cause__
    if isinstance(cause, (*CONNECTION_ERRORS, TimeoutError, DeadlineExceeded)):
        return True  # incl. the SDKs' APITimeoutError (idle timeout) and our hard deadline
    if exc.user_message == msg.LLM_EMPTY:
        return True
    # Garbage the SDK could not parse (APIResponseValidationError, JSON errors) is the
    # provider's fault too; anything else unexpected is more likely ours.
    return isinstance(cause, (*SDK_API_ERRORS, ValueError))


def is_retryable(exc: BaseException) -> bool:
    """Transient and fast: worth one more try on the same model."""
    if not isinstance(exc, LLMError) or isinstance(exc, CircuitOpenError):
        return False
    status = http_status(exc)
    if status is not None:
        return status in RETRYABLE_STATUSES or status >= 500
    cause = exc.__cause__
    return isinstance(cause, CONNECTION_ERRORS) and not isinstance(cause, SDK_TIMEOUT_ERRORS)


def retry_after(exc: BaseException, now: float | None = None) -> float | None:
    """Seconds from the provider's ``Retry-After`` / ``retry-after-ms`` header, if any."""
    cause = getattr(exc, "__cause__", None)
    response = getattr(cause, "response", None)
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    raw_ms = headers.get("retry-after-ms")
    if raw_ms:
        try:
            return max(0.0, float(raw_ms) / 1000)
        except ValueError:
            pass
    raw = headers.get("retry-after")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    return max(0.0, when.timestamp() - (time.time() if now is None else now))


def backoff(attempt: int, rand: Callable[[], float] = random.random) -> float:
    """Full jitter: uniform in [0, min(MAX_BACKOFF, BASE_BACKOFF * 2**attempt)]."""
    return rand() * min(MAX_BACKOFF, BASE_BACKOFF * 2**attempt)


class CircuitBreaker:
    """Consecutive provider failures within ``window`` s open the circuit for ``cooldown`` s.
    ``threshold`` <= 0 disables it."""

    def __init__(
        self,
        threshold: int = DEFAULT_THRESHOLD,
        window: float = DEFAULT_WINDOW,
        cooldown: float = DEFAULT_COOLDOWN,
        *,
        name: str = "llm",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.threshold = threshold
        self.window = window
        self.cooldown = cooldown
        self.name = name
        self.clock = clock
        self._failures: deque[float] = deque()
        self.opened_at: float | None = None
        self._probing = False
        self.trips = 0
        self.trip_times: deque[float] = deque(maxlen=256)  # clock() of each trip (24 h stats)
        self.last_failure: str | None = None
        self.last_failure_at: float | None = None  # clock() of last_failure

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        if self.clock() - self.opened_at < self.cooldown:
            return "open"
        return "half-open"

    def retry_in(self) -> float:
        if self.opened_at is None:
            return 0.0
        return max(0.0, self.cooldown - (self.clock() - self.opened_at))

    def allow(self) -> bool:
        if self.threshold <= 0:
            return True
        state = self.state
        if state == "closed":
            return True
        if state == "open" or self._probing:
            return False
        self._probing = True  # half-open: exactly one probe call at a time
        return True

    def record_success(self) -> None:
        if self.opened_at is not None:
            log.info("LLM circuit %s closed: the provider answers again", self.name)
        self._failures.clear()
        self.opened_at = None
        self._probing = False

    def record_failure(self, reason: str = "") -> None:
        if self.threshold <= 0:
            return
        now = self.clock()
        self.last_failure = reason or self.last_failure
        self.last_failure_at = now
        if self.opened_at is not None:
            # A failed probe (or a call that started before the circuit opened): stay open.
            if self._probing or self.state != "open":
                log.warning("LLM circuit %s: probe failed (%s); open again", self.name, reason)
            self.opened_at = now
            self._probing = False
            return
        self._failures.append(now)
        while self._failures and now - self._failures[0] > self.window:
            self._failures.popleft()
        if len(self._failures) >= self.threshold:
            self.opened_at = now
            self.trips += 1
            self.trip_times.append(now)
            self._failures.clear()
            log.error(
                "LLM circuit %s OPEN after %d consecutive provider failures within %.0fs "
                "(last: %s): failing fast for %.0fs",
                self.name,
                self.threshold,
                self.window,
                reason or "?",
                self.cooldown,
            )

    def release(self) -> None:
        """A call ended without telling anything about the provider's health."""
        self._probing = False

    @property
    def recent_failures(self) -> int:
        return len(self._failures)

    def trips_within(self, seconds: float) -> int:
        now = self.clock()
        return sum(1 for t in self.trip_times if now - t <= seconds)


@dataclass(slots=True)
class FallbackUse:
    count: int = 0
    last_at: float | None = None


class ResilientChat:
    """A :class:`ChatModel` with retries, an optional fallback model and a circuit breaker.

    ``primary``/``fallback`` are LLMClients (or anything implementing ChatModel). The fallback
    has its own breaker, so a dead fallback fails fast too."""

    def __init__(
        self,
        primary: ChatModel,
        *,
        fallback: ChatModel | None = None,
        breaker: CircuitBreaker | None = None,
        fallback_breaker: CircuitBreaker | None = None,
        retries: int = 1,
        name: str = "arbiter",
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        wall: Callable[[], float] = time.time,
        rand: Callable[[], float] = random.random,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.breaker = breaker or CircuitBreaker(name=name)
        self.fallback_breaker = (
            fallback_breaker or CircuitBreaker(name=f"{name}-fallback")
            if fallback is not None
            else None
        )
        self.retries = max(0, retries)
        self.name = name
        self.sleep = sleep
        self.wall = wall
        self.rand = rand
        self.fallback_use = FallbackUse()

    @property
    def model(self) -> str:
        return self.primary.model

    def _targets(self) -> list[tuple[ChatModel, CircuitBreaker, bool]]:
        out: list[tuple[ChatModel, CircuitBreaker, bool]] = [(self.primary, self.breaker, False)]
        if self.fallback is not None and self.fallback_breaker is not None:
            out.append((self.fallback, self.fallback_breaker, True))
        return out

    async def _retry_delay(self, exc: LLMError, attempt: int) -> float | None:
        """Seconds to wait before retry ``attempt`` (1-based), or None: don't retry."""
        if attempt > self.retries or not is_retryable(exc):
            return None
        hinted = retry_after(exc, self.wall())
        if hinted is not None:
            if hinted > MAX_RETRY_AFTER:
                log.warning(
                    "LLM %s: Retry-After %.0fs is too long; not retrying", self.name, hinted
                )
                return None
            return hinted + self.rand() * 0.25
        return backoff(attempt - 1, self.rand)

    def _note_fallback(self, reason: str) -> None:
        self.fallback_use.count += 1
        self.fallback_use.last_at = self.wall()
        telemetry.note_fallback(getattr(self.fallback, "model", "?"))
        log.warning(
            "LLM %s: answered by fallback model %s (primary %s: %s)",
            self.name,
            getattr(self.fallback, "model", "?"),
            self.primary.model,
            reason,
        )

    def _open_error(self) -> CircuitOpenError:
        waits = [b.retry_in() for _, b, _ in self._targets()]
        return CircuitOpenError(min(waits) if waits else 0.0)

    async def complete(
        self,
        messages: ChatMessages,
        *,
        json_mode: bool = False,
        max_tokens: int = 400,
        reasoning_off: bool = False,
        info: CallInfo | None = None,
    ) -> str:
        last: LLMError | None = None
        for client, breaker, is_fallback in self._targets():
            # Taken in half-open state, this call is the single probe: whatever
            # happens (incl. cancellation in a retry sleep), the slot is freed.
            probe = breaker.state == "half-open"
            if not breaker.allow():
                continue
            try:
                attempt = 0
                while True:
                    try:
                        out = await client.complete(
                            messages,
                            json_mode=json_mode,
                            max_tokens=max_tokens,
                            reasoning_off=reasoning_off,
                            info=info,
                        )
                    except LLMError as exc:
                        attempt += 1
                        delay = await self._retry_delay(exc, attempt)
                        if delay is not None:
                            log.warning(
                                "LLM %s %s: %s; retry %d in %.1fs",
                                self.name,
                                client.model,
                                _reason(exc),
                                attempt,
                                delay,
                            )
                            await self.sleep(delay)
                            continue
                        if not is_provider_failure(exc):
                            breaker.release()
                            raise
                        breaker.record_failure(_reason(exc))
                        last = exc
                        break
                    except BaseException:
                        breaker.release()
                        raise
                    breaker.record_success()
                    if is_fallback:
                        self._note_fallback(_reason(last) if last else "circuit open")
                    return out
            finally:
                if probe:
                    breaker.release()
        raise last if last is not None else self._open_error()

    async def stream(  # noqa: C901 - one retry/fallback/breaker state machine
        self,
        messages: ChatMessages,
        *,
        max_tokens: int = 400,
        reasoning_off: bool = False,
        info: CallInfo | None = None,
    ) -> AsyncIterator[str]:
        last: LLMError | None = None
        for client, breaker, is_fallback in self._targets():
            # Taken in half-open state, this call is the single probe: whatever
            # happens (incl. cancellation in a retry sleep), the slot is freed.
            probe = breaker.state == "half-open"
            if not breaker.allow():
                continue
            try:
                attempt = 0
                while True:
                    yielded = False
                    gen = client.stream(
                        messages, max_tokens=max_tokens, reasoning_off=reasoning_off, info=info
                    )
                    try:
                        async for chunk in gen:
                            if not yielded:
                                yielded = True
                                breaker.record_success()  # the provider is answering
                                if is_fallback:
                                    self._note_fallback(_reason(last) if last else "circuit open")
                            yield chunk
                    except LLMError as exc:
                        if yielded:
                            # Mid-stream: the consumer already has part of the answer, so neither
                            # a retry nor the fallback can continue it transparently.
                            if is_provider_failure(exc):
                                breaker.record_failure(_reason(exc))
                            raise
                        attempt += 1
                        delay = await self._retry_delay(exc, attempt)
                        if delay is not None:
                            log.warning(
                                "LLM %s %s: %s; retry %d in %.1fs",
                                self.name,
                                client.model,
                                _reason(exc),
                                attempt,
                                delay,
                            )
                            await self.sleep(delay)
                            continue
                        if not is_provider_failure(exc):
                            breaker.release()
                            raise
                        breaker.record_failure(_reason(exc))
                        last = exc
                        break
                    except BaseException:
                        if not yielded:
                            breaker.release()
                        raise
                    finally:
                        aclose = getattr(gen, "aclose", None)
                        if aclose is not None:
                            await aclose()
                    if not yielded:
                        breaker.record_success()  # an empty but successful reply
                        if is_fallback:
                            self._note_fallback(_reason(last) if last else "circuit open")
                    return
            finally:
                if probe:
                    breaker.release()
        raise last if last is not None else self._open_error()

    # ----------------------------------------------------------------- status
    def health_line(self, now: float | None = None, recent: float = 86400.0) -> str:
        """One line for /arbiter status; empty when there is nothing to report."""
        now = self.wall() if now is None else now
        parts: list[str] = []
        for _, b, is_fallback in self._targets():
            label = "fallback" if is_fallback else "provider"
            state = b.state
            if state == "open":
                parts.append(f"⚠️ {label} failing — fast-fail for {b.retry_in():.0f}s more")
            elif state == "half-open":
                parts.append(f"⚠️ {label} recovering (probing)")
            elif b.recent_failures:
                parts.append(f"{label}: {b.recent_failures} recent error(s)")
        use = self.fallback_use
        if self.fallback is not None and use.last_at is not None and now - use.last_at <= recent:
            parts.append(
                f"fallback `{self.fallback.model}` used {use.count}× "
                f"(last {_ago(now - use.last_at)} ago)"
            )
        return f"LLM: {' · '.join(parts)}" if parts else ""

    def status_line(self, now: float | None = None, recent: float = 86400.0) -> str:
        """Always one line for /arbiter status: breaker state, trips and last provider
        error in the last 24 h, and the fallback model (configured / used)."""
        now = self.wall() if now is None else now
        degraded = self.health_line(now, recent)
        parts = [degraded.removeprefix("LLM: ")] if degraded else ["✓ ok"]
        trips = sum(b.trips_within(recent) for _, b, _ in self._targets())
        if trips:
            parts.append(f"breaker tripped {trips}× in 24 h")
        last = max(
            (b for _, b, _ in self._targets() if b.last_failure_at is not None),
            key=lambda b: b.last_failure_at or 0.0,
            default=None,
        )
        if last is not None and last.last_failure_at is not None:
            age = last.clock() - last.last_failure_at
            if age <= recent:
                parts.append(f"last error {last.last_failure or '?'} ({_ago(age)} ago)")
        if self.fallback is None:
            parts.append("no fallback")
        elif not (
            self.fallback_use.last_at is not None and now - self.fallback_use.last_at <= recent
        ):
            parts.append(f"fallback `{self.fallback.model}` unused")
        return "LLM: " + " · ".join(parts)


def _reason(exc: BaseException | None) -> str:
    if exc is None:
        return "?"
    status = http_status(exc)
    if status is not None:
        return f"HTTP {status}"
    cause = getattr(exc, "__cause__", None)
    if isinstance(cause, DeadlineExceeded):
        return "deadline exceeded"
    if cause is not None:
        return type(cause).__name__
    return type(exc).__name__


def _ago(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.0f} h"
