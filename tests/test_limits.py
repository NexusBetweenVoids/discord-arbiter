"""Cooldowns, daily caps, per-guild override, LIMITS_ENABLED."""

from __future__ import annotations

from arbiter.limits import LimitConfig, Limiter

from .conftest import CHAN_A, CHAN_B, GUILD, GUILD2


async def test_user_cooldown(db, clock):
    lim = Limiter(db, LimitConfig(user_cooldown=20, channel_cooldown=0), clock)
    assert await lim.check_and_record(GUILD, CHAN_A, 1) is None
    clock.advance(5)
    msg = await lim.check_and_record(GUILD, CHAN_B, 1)
    assert msg and "15s" in msg
    assert await lim.check_and_record(GUILD, CHAN_B, 2) is None  # other user fine
    clock.advance(16)
    assert await lim.check_and_record(GUILD, CHAN_A, 1) is None


async def test_channel_cooldown(db, clock):
    lim = Limiter(db, LimitConfig(user_cooldown=0, channel_cooldown=5), clock)
    assert await lim.check_and_record(GUILD, CHAN_A, 1) is None
    assert "channel" in await lim.check_and_record(GUILD, CHAN_A, 2)
    assert await lim.check_and_record(GUILD, CHAN_B, 2) is None
    clock.advance(5)
    assert await lim.check_and_record(GUILD, CHAN_A, 2) is None


async def test_daily_cap_and_override(db, clock):
    lim = Limiter(db, LimitConfig(user_cooldown=0, channel_cooldown=0, guild_daily_cap=3), clock)
    for u in range(3):
        assert await lim.check_and_record(GUILD, CHAN_A, u) is None
    assert "Daily limit" in await lim.check_and_record(GUILD, CHAN_A, 9)
    assert await lim.check_and_record(GUILD2, CHAN_B, 9) is None  # per guild
    await db.set_daily_cap(GUILD, 10)
    assert await lim.check_and_record(GUILD, CHAN_A, 9) is None
    clock.advance(86400)
    await db.set_daily_cap(GUILD, None)
    assert await lim.check_and_record(GUILD, CHAN_A, 9) is None  # new day


async def test_limits_disabled_still_counts_usage(db, clock):
    lim = Limiter(db, LimitConfig(enabled=False, guild_daily_cap=1), clock)
    for _ in range(5):
        assert await lim.check_and_record(GUILD, CHAN_A, 1) is None
    assert await db.usage_today(GUILD, clock()) == 5
