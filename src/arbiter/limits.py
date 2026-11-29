"""Usage limits: per-user and per-channel cooldowns, per-guild daily cap (SPEC §5)."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass

from arbiter.db import Database


@dataclass(frozen=True, slots=True)
class LimitConfig:
    enabled: bool = True
    user_cooldown: float = 20
    channel_cooldown: float = 5
    guild_daily_cap: int = 200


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

    async def daily_cap(self, guild_id: int) -> int:
        _, override = await self.db.get_guild_settings(guild_id)
        return override if override is not None else self.cfg.guild_daily_cap

    async def check_and_record(self, guild_id: int, channel_id: int, user_id: int) -> str | None:
        """Return a one-line refusal, or None and record the request."""
        now = self.clock()
        if self.cfg.enabled:
            last_user = self._user_last.get((guild_id, user_id))
            if last_user is not None and now - last_user < self.cfg.user_cooldown:
                wait = math.ceil(self.cfg.user_cooldown - (now - last_user))
                return f"⏳ Slow down — you can summon me again in {wait}s."
            last_chan = self._channel_last.get(channel_id)
            if last_chan is not None and now - last_chan < self.cfg.channel_cooldown:
                wait = math.ceil(self.cfg.channel_cooldown - (now - last_chan))
                return f"⏳ Still on cooldown in this channel, try again in {wait}s."
            cap = await self.daily_cap(guild_id)
            if await self.db.usage_today(guild_id, now) >= cap:
                return (
                    f"🛑 Daily limit reached for this server ({cap} requests). Resets at 00:00 UTC."
                )
        self._user_last[(guild_id, user_id)] = now
        self._channel_last[channel_id] = now
        await self.db.increment_usage(guild_id, now)
        return None
