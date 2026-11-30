"""Per-summon telemetry (round 15): one structured log line per summon/command and the
daily rollups behind the spend in ``/arbiter status`` (plus in-memory rolling metrics).

Every summon runs inside :func:`summon` which puts a :class:`SummonEvent` in a context
variable. The pipeline annotates it (kind, path, window size, selector time), the LLM client
adds token usage / time to first token / cost, and the resilience layer marks a fallback
answer. When the summon is done, :meth:`Metrics.finish` logs **the** summon line and records
the event — the log line and the metrics come from the same object, so they always agree.

No message content, user names or channel names ever go into an event: only ids, counts,
timings, the model id and short outcome codes.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from collections import Counter, deque
from collections.abc import Callable, Generator, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

WINDOW_SECONDS = 86400.0  # rolling metrics cover the last 24 h
MAX_EVENTS = 5000  # remembered summons per guild (one busy guild can't evict another's)
MAX_GUILDS = 200  # guilds with remembered events (the least recently active is dropped)
MAX_PENDING_KEYS = 4096  # unflushed rollup deltas (a dead DB can't grow this forever)


def utc_day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


@dataclass(slots=True)
class SummonEvent:
    """Everything the summon line reports. ids and numbers only — never content or names."""

    kind: str = "question"
    path: str = "none"
    guild_id: int = 0
    channel_id: int = 0
    window_msgs: int | None = None
    window_tokens: int | None = None
    # Why the chat context has the size it has (pipeline: general | chat | window |
    # selector-question | fallback …) and how many chat messages the arbiter call got.
    scope: str | None = None
    context_msgs: int | None = None
    selector_ms: int | None = None
    ttft_ms: int | None = None
    total_ms: int | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    cost: float | None = None  # USD, when the provider reports it (OpenRouter usage.cost)
    unpriced_calls: int = 0  # LLM calls without a known cost (spend shown as "≥ $x")
    model: str | None = None
    fallback: bool = False
    llm_calls: int = 0
    outcome: str = "ok"  # ok | error:<kind> | refused:<kind>
    at: float = 0.0  # wall clock at completion
    started: float = field(default=0.0, repr=False)  # monotonic

    # ------------------------------------------------------------------ outcome helpers
    def error(self, kind: str) -> None:
        self.outcome = f"error:{kind}"

    def refuse(self, kind: str) -> None:
        self.outcome = f"refused:{kind}"

    @property
    def outcome_class(self) -> str:
        return self.outcome.split(":", 1)[0]

    def fields(self) -> dict[str, Any]:
        return {
            "event": "summon",
            "kind": self.kind,
            "path": self.path,
            "guild": self.guild_id,
            "channel": self.channel_id,
            "window_msgs": self.window_msgs,
            "window_tokens": self.window_tokens,
            "scope": self.scope,
            "context_msgs": self.context_msgs,
            "selector_ms": self.selector_ms,
            "ttft_ms": self.ttft_ms,
            "total_ms": self.total_ms,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cached_tokens": self.cached_tokens,
            "cost": None if self.cost is None else round(self.cost, 6),
            "model": self.model,
            "fallback": self.fallback,
            "llm_calls": self.llm_calls,
            "outcome": self.outcome,
        }

    def line(self) -> str:
        """``summon kind=verdict path=selector guild=… … outcome=ok`` (logfmt-style)."""
        parts: list[str] = []
        for k, v in self.fields().items():
            if k == "event":
                continue
            if v is None:
                shown = "-"
            elif isinstance(v, bool):
                shown = "true" if v else "false"
            else:
                shown = v
            parts.append(f"{k}={shown}")
        return "summon " + " ".join(parts)


_current: ContextVar[SummonEvent | None] = ContextVar("arbiter_summon", default=None)


def current() -> SummonEvent:
    """The running summon's event, or a throwaway one outside a summon (never None, so
    callers annotate unconditionally)."""
    ev = _current.get()
    return ev if ev is not None else SummonEvent()


def active() -> SummonEvent | None:
    return _current.get()


@contextlib.contextmanager
def summon(
    kind: str,
    guild_id: int,
    channel_id: int,
    *,
    monotonic: Callable[[], float] = time.monotonic,
) -> Generator[SummonEvent]:
    """Track one summon in the current context (LLM calls made inside it are attributed)."""
    ev = SummonEvent(kind=kind, guild_id=guild_id, channel_id=channel_id, started=monotonic())
    token = _current.set(ev)
    try:
        yield ev
    finally:
        _current.reset(token)


def _elapsed_ms(ev: SummonEvent, now: float | None = None) -> int:
    return max(0, round(((time.monotonic() if now is None else now) - ev.started) * 1000))


# ---------------------------------------------------------------------- hooks (LLM layer)
def note_llm_call(
    model: str,
    *,
    prompt_tokens: int | None,
    completion_tokens: int | None,
    cached_tokens: int | None,
    cost: float | None,
    streamed: bool,
) -> None:
    ev = _current.get()
    if ev is None:
        return
    ev.llm_calls += 1
    ev.prompt_tokens += prompt_tokens or 0
    ev.completion_tokens += completion_tokens or 0
    ev.cached_tokens += cached_tokens or 0
    if cost is not None:
        ev.cost = (ev.cost or 0.0) + cost
    else:
        ev.unpriced_calls += 1
    # The streamed (arbiter) call names the model that answered; a selector-only summon
    # (e.g. it asked to clarify) still reports the selector's model.
    if streamed or ev.model is None:
        ev.model = model


def note_first_token() -> None:
    """First streamed token of the summon's answer (time to first token)."""
    ev = _current.get()
    if ev is not None and ev.ttft_ms is None:
        ev.ttft_ms = _elapsed_ms(ev)


def note_fallback(model: str) -> None:
    ev = _current.get()
    if ev is not None:
        ev.fallback = True
        ev.model = model


# ---------------------------------------------------------------------- math
def percentile(values: Iterable[float], p: float) -> float | None:
    """Nearest-rank percentile (p in 0..100); None for no values."""
    vals = sorted(values)
    if not vals:
        return None
    rank = max(1, math.ceil(p / 100 * len(vals)))
    return vals[min(rank, len(vals)) - 1]


def rollup_deltas(ev: SummonEvent) -> dict[str, float]:
    """Counters one event adds to its day's rollup (``metrics_daily``)."""
    d: dict[str, float] = {
        "summons": 1,
        f"kind.{ev.kind}": 1,
        f"outcome.{ev.outcome_class}": 1,
    }
    if ev.outcome_class == "error":
        d[f"error.{ev.outcome.split(':', 1)[1]}"] = 1
    tokens = {
        "prompt_tokens": ev.prompt_tokens,
        "completion_tokens": ev.completion_tokens,
        "cached_tokens": ev.cached_tokens,
    }
    d.update({key: val for key, val in tokens.items() if val})
    if ev.cost:
        d["cost_usd"] = ev.cost
    if ev.unpriced_calls:
        d["unpriced_calls"] = ev.unpriced_calls
    if ev.fallback:
        d["fallback"] = 1
    if ev.path == "cached":
        d["cache_hits"] = 1
    return d


@dataclass(slots=True)
class Snapshot:
    """Rolling 24 h view for one guild (or all)."""

    summons: int = 0
    by_kind: Counter[str] = field(default_factory=Counter[str])
    by_outcome: Counter[str] = field(default_factory=Counter[str])
    errors: Counter[str] = field(default_factory=Counter[str])
    p50_ms: float | None = None
    p95_ms: float | None = None
    ttft_p50_ms: float | None = None
    ttft_p95_ms: float | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    cost: float | None = None
    fallbacks: int = 0
    cache_hits: int = 0
    cache_eligible: int = 0  # verdicts answered (fresh or from the cache)


class Metrics:
    """Bounded rolling window of summon events plus not-yet-persisted daily rollups."""

    def __init__(
        self,
        *,
        window: float = WINDOW_SECONDS,
        max_events: int = MAX_EVENTS,
        max_guilds: int = MAX_GUILDS,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.window = window
        self.clock = clock
        self.monotonic = monotonic
        self.max_events = max_events
        self.max_guilds = max_guilds
        # guild_id -> its events, oldest first; dict order = least recently active guild first
        self._events: dict[int, deque[SummonEvent]] = {}
        # (day, guild_id, key) -> delta not yet written to metrics_daily
        self._pending: dict[tuple[str, int, str], float] = {}
        self._flush_lock = asyncio.Lock()
        self._writing: asyncio.Future[Any] | None = None  # a write that outlived a cancel

    def __len__(self) -> int:
        return sum(len(q) for q in self._events.values())

    # ------------------------------------------------------------------ recording
    def finish(self, ev: SummonEvent) -> SummonEvent:
        """Close ``ev``: total time, the summon log line, the rolling metrics and rollups.
        The single place a summon is counted."""
        if ev.total_ms is None:
            ev.total_ms = _elapsed_ms(ev, self.monotonic())
        ev.at = self.clock()
        log.info(ev.line(), extra={"fields": ev.fields()})
        self.record(ev)
        return ev

    def record(self, ev: SummonEvent) -> None:
        q = self._events.pop(ev.guild_id, None)
        if q is None:
            q = deque[SummonEvent](maxlen=self.max_events)
        self._events[ev.guild_id] = q  # (re)inserted last: most recently active
        q.append(ev)
        while len(self._events) > self.max_guilds:
            self._events.pop(next(iter(self._events)))
        self._prune(ev.at)
        day = utc_day(ev.at)
        for key, val in rollup_deltas(ev).items():
            k = (day, ev.guild_id, key)
            if k not in self._pending and len(self._pending) >= MAX_PENDING_KEYS:
                self._pending.pop(next(iter(self._pending)))  # oldest first: lose old deltas
            self._pending[k] = self._pending.get(k, 0.0) + val

    def _prune(self, now: float) -> None:
        for gid in list(self._events):
            q = self._events[gid]
            while q and now - q[0].at > self.window:
                q.popleft()
            if not q:
                del self._events[gid]

    # ------------------------------------------------------------------ queries
    def snapshot(self, guild_id: int | None = None, now: float | None = None) -> Snapshot:
        now = self.clock() if now is None else now
        self._prune(now)
        s = Snapshot()
        totals: list[float] = []
        ttfts: list[float] = []
        cost = 0.0
        any_cost = False
        if guild_id is None:
            events: Iterable[SummonEvent] = [e for q in self._events.values() for e in q]
        else:
            events = self._events.get(guild_id, ())
        for ev in events:
            if now - ev.at > self.window:
                continue
            s.summons += 1
            s.by_kind[ev.kind] += 1
            s.by_outcome[ev.outcome_class] += 1
            if ev.outcome_class == "error":
                s.errors[ev.outcome.split(":", 1)[1]] += 1
            s.prompt_tokens += ev.prompt_tokens
            s.completion_tokens += ev.completion_tokens
            s.cached_tokens += ev.cached_tokens
            if ev.cost is not None:
                cost += ev.cost
                any_cost = True
            s.fallbacks += int(ev.fallback)
            if ev.kind == "verdict" and ev.outcome == "ok":
                s.cache_eligible += 1
                s.cache_hits += int(ev.path == "cached")
            if ev.outcome == "ok":
                if ev.total_ms is not None:
                    totals.append(ev.total_ms)
                if ev.ttft_ms is not None:
                    ttfts.append(ev.ttft_ms)
        s.cost = cost if any_cost else None
        s.p50_ms, s.p95_ms = percentile(totals, 50), percentile(totals, 95)
        s.ttft_p50_ms, s.ttft_p95_ms = percentile(ttfts, 50), percentile(ttfts, 95)
        return s

    def pending_for(self, guild_id: int) -> dict[str, dict[str, float]]:
        """Unflushed rollups of one guild: day -> key -> value."""
        out: dict[str, dict[str, float]] = {}
        for (day, gid, key), val in self._pending.items():
            if gid == guild_id:
                out.setdefault(day, {})[key] = out.get(day, {}).get(key, 0.0) + val
        return out

    # ------------------------------------------------------------------ persistence
    def take_pending(self) -> dict[tuple[str, int, str], float]:
        out, self._pending = self._pending, {}
        return out

    def restore_pending(self, deltas: Mapping[tuple[str, int, str], float]) -> None:
        """A failed flush: put the deltas back (merged with anything recorded meanwhile)."""
        for k, v in deltas.items():
            if k not in self._pending and len(self._pending) >= MAX_PENDING_KEYS:
                continue
            self._pending[k] = self._pending.get(k, 0.0) + v

    async def flush(self, db: Any) -> int:
        """Write pending rollups to the database (one transaction). Returns rows touched.

        Flushes are serialised, and a write is never abandoned half-way: cancelling a flush
        (shutdown) lets its write finish in the background — a commit that already happened
        must not be retried (double counts) — and the next flush waits for it first. Only a
        write that failed puts its deltas back."""
        async with self._flush_lock:
            if self._writing is not None:
                with contextlib.suppress(BaseException):
                    await asyncio.shield(self._writing)
                self._writing = None
            deltas = self.take_pending()
            if not deltas:
                return 0
            task: asyncio.Future[Any] = asyncio.ensure_future(db.add_daily_metrics(deltas))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.done():
                    self._writing = task
                    task.add_done_callback(lambda t: self._settle(t, deltas))
                raise
            except Exception:
                self.restore_pending(deltas)
                raise
            return len(deltas)

    def _settle(
        self, task: asyncio.Future[Any], deltas: Mapping[tuple[str, int, str], float]
    ) -> None:
        """A background write (its flush was cancelled) ended: failed -> deltas back."""
        if not task.cancelled() and task.exception() is not None:
            self.restore_pending(deltas)


def merge_days(
    *sources: Mapping[str, Mapping[str, float]],
) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    for src in sources:
        for day, vals in src.items():
            tgt = out.setdefault(day, {})
            for k, v in vals.items():
                tgt[k] = tgt.get(k, 0.0) + v
    return out


def sum_days(days: Mapping[str, Mapping[str, float]], since_day: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for day, vals in days.items():
        if day >= since_day:
            for k, v in vals.items():
                out[k] = out.get(k, 0.0) + v
    return out
