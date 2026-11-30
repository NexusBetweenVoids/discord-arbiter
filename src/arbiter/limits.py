"""Usage limits: per-user and per-channel cooldowns, per-guild daily cap (SPEC §5).

Protocol: ``acquire`` (refusal string or a :class:`Ticket`) then ``finish(ticket, ok)``.
Cooldown slots are claimed synchronously before any ``await`` so concurrent summons can't
race past them. The daily quota is charged only for requests that complete successfully;
refused requests cost nothing, and a failed request also gives the cooldown back so the user
can simply retry.
"""

from __future__ import annotations

import math
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from arbiter import messages as msg
from arbiter.db import Database


@dataclass(frozen=True, slots=True)
class LimitConfig:
    enabled: bool = True
    user_cooldown: float = 20
    channel_cooldown: float = 5
    guild_daily_cap: int = 200


@dataclass(slots=True)
class Ticket:
    guild_id: int
    channel_id: int
    user_id: int
    at: float
    prev_user: float | None
    prev_channel: float | None
    exempt: bool
    done: bool = False


PRUNE_AT = 4096


class Refusal(str):
    """A refusal line for the user (still a plain ``str``) with a short ``reason`` code for
    the summon log line / metrics: cooldown, channel_cooldown, daily_cap, paused."""

    reason: str

    def __new__(cls, text: str, reason: str) -> Refusal:
        obj = super().__new__(cls, text)
        obj.reason = reason
        return obj


def refusal_reason(value: object, default: str = "refused") -> str:
    return getattr(value, "reason", None) or default


class Limiter:
    """Cooldowns are in memory (reset on restart is fine); daily counts live in SQLite."""

    def __init__(
        self, db: Database, cfg: LimitConfig, clock: Callable[[], float] = time.time
    ) -> None:
        self.db = db
        self.cfg = cfg
        self.clock = clock
        self._user_last: dict[tuple[int, int], float] = {}
        self._channel_last: dict[int, float] = {}
        self._inflight: dict[int, int] = defaultdict(int)
        self._prune_at = PRUNE_AT
        self._prune_after = -math.inf

    async def daily_cap(self, guild_id: int) -> int:
        _, override = await self.db.get_guild_settings(guild_id)
        return override if override is not None else self.cfg.guild_daily_cap

    def claim_cooldown(
        self, guild_id: int, channel_id: int, user_id: int, *, exempt: bool = False
    ) -> str | Ticket:
        """Synchronous: check and claim the cooldown slots (no awaits)."""
        now = self.clock()
        ukey = (guild_id, user_id)
        prev_user = self._user_last.get(ukey)
        prev_chan = self._channel_last.get(channel_id)
        if self.cfg.enabled and not exempt:
            if prev_user is not None and now - prev_user < self.cfg.user_cooldown:
                wait = math.ceil(self.cfg.user_cooldown - (now - prev_user))
                return Refusal(msg.cooldown_user(wait), "cooldown")
            if prev_chan is not None and now - prev_chan < self.cfg.channel_cooldown:
                wait = math.ceil(self.cfg.channel_cooldown - (now - prev_chan))
                return Refusal(msg.cooldown_channel(wait), "channel_cooldown")
        self._prune(now)
        if not exempt:
            # Exempt summons (clarify replies, verdict follow-ups, appeals) continue an earlier
            # summon: they neither check nor reset the cooldown timers.
            self._user_last[ukey] = now
            self._channel_last[channel_id] = now
        return Ticket(guild_id, channel_id, user_id, now, prev_user, prev_chan, exempt)

    def _prune(self, now: float) -> None:
        """Expired cooldown stamps can't refuse anything: drop them once the maps grow (an
        unbounded dict per user ever seen otherwise). A stamp is kept for twice the longest
        cooldown so ``finish`` can still restore a previous one."""
        size = len(self._user_last) + len(self._channel_last)
        if size < PRUNE_AT or (size < self._prune_at and now < self._prune_after):
            return
        keep = 2 * max(self.cfg.user_cooldown, self.cfg.channel_cooldown, 1)
        _drop_expired(self._user_last, now, keep)
        _drop_expired(self._channel_last, now, keep)
        # Mostly live stamps (a burst of many users): scan again once the maps doubled or the
        # surviving stamps can have expired — not on every claim (each one O(n) during a burst).
        self._prune_at = 2 * (len(self._user_last) + len(self._channel_last))
        self._prune_after = now + keep

    async def acquire(
        self, guild_id: int, channel_id: int, user_id: int, *, exempt: bool = False
    ) -> str | Ticket:
        """Cooldowns (unless ``exempt``) and the daily cap (always). Exempt: clarify replies,
        follow-ups on a verdict and appeals."""
        claimed = self.claim_cooldown(guild_id, channel_id, user_id, exempt=exempt)
        if isinstance(claimed, str):
            return claimed
        self._inflight[guild_id] += 1
        if self.cfg.enabled:
            try:
                cap = await self.daily_cap(guild_id)
                used = await self.db.usage_today(guild_id, claimed.at)
            except BaseException:
                # e.g. database busy: hand back the cooldown and the in-flight slot.
                await self.finish(claimed, ok=False)
                raise
            if used + self._inflight[guild_id] > cap:
                await self.finish(claimed, ok=False)
                # In-flight requests count as used (this refused one is not); never shown
                # above the cap (a cap lowered below today's usage reads "cap/cap").
                shown = min(used + self._inflight[guild_id], cap)
                return Refusal(msg.daily_cap(shown, cap, 86400 - claimed.at % 86400), "daily_cap")
        return claimed

    async def finish(self, ticket: Ticket, ok: bool) -> None:
        if ticket.done:
            return
        ticket.done = True
        left = self._inflight.get(ticket.guild_id, 0) - 1
        if left > 0:
            self._inflight[ticket.guild_id] = left
        else:
            self._inflight.pop(ticket.guild_id, None)
        if ok:
            await self.db.increment_usage(ticket.guild_id, ticket.at)
            return
        if ticket.exempt:
            return  # exempt tickets never claimed the cooldown slots
        # Give the cooldown back unless a newer request has claimed it since.
        ukey = (ticket.guild_id, ticket.user_id)
        if self._user_last.get(ukey) == ticket.at:
            _restore(self._user_last, ukey, ticket.prev_user)
        if self._channel_last.get(ticket.channel_id) == ticket.at:
            _restore(self._channel_last, ticket.channel_id, ticket.prev_channel)

    # Back-compat convenience used by tests / simple callers.
    async def check_and_record(self, guild_id: int, channel_id: int, user_id: int) -> str | None:
        t = await self.acquire(guild_id, channel_id, user_id)
        if isinstance(t, str):
            return t
        await self.finish(t, ok=True)
        return None


def _drop_expired(d: dict[Any, float], now: float, keep: float) -> None:
    for k in [k for k, t in d.items() if now - t > keep]:
        del d[k]


def _restore(d: dict[Any, float], key: object, prev: float | None) -> None:
    if prev is None:
        d.pop(key, None)
    else:
        d[key] = prev
