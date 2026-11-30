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
    assert "Channel cooldown" in await lim.check_and_record(GUILD, CHAN_A, 2)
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


async def test_exempt_skips_cooldown_but_not_cap(db, clock):
    lim = Limiter(db, LimitConfig(user_cooldown=20, channel_cooldown=5, guild_daily_cap=2), clock)
    assert await lim.check_and_record(GUILD, CHAN_A, 1) is None
    t = await lim.acquire(GUILD, CHAN_A, 1, exempt=True)  # e.g. clarify reply 3 s later
    assert not isinstance(t, str)
    await lim.finish(t, ok=True)
    assert "Daily limit" in await lim.acquire(GUILD, CHAN_A, 1, exempt=True)


async def test_exempt_does_not_reset_cooldown_timers(db, clock):
    lim = Limiter(db, LimitConfig(user_cooldown=20, channel_cooldown=5, guild_daily_cap=10), clock)
    assert await lim.check_and_record(GUILD, CHAN_A, 1) is None
    clock.advance(19)
    t = await lim.acquire(GUILD, CHAN_A, 1, exempt=True)  # follow-up just before cooldown ends
    assert not isinstance(t, str)
    await lim.finish(t, ok=True)
    clock.advance(2)  # 21 s after the normal summon, 2 s after the exempt one
    assert await lim.check_and_record(GUILD, CHAN_A, 1) is None
    assert await db.usage_today(GUILD, clock()) == 3  # exempt still counts toward the cap


async def test_failed_exempt_leaves_cooldown_alone(db, clock):
    lim = Limiter(db, LimitConfig(user_cooldown=20, channel_cooldown=5), clock)
    assert await lim.check_and_record(GUILD, CHAN_A, 1) is None
    clock.advance(1)
    t = await lim.acquire(GUILD, CHAN_A, 1, exempt=True)
    await lim.finish(t, ok=False)
    assert "⏳ Cooldown:" in await lim.check_and_record(GUILD, CHAN_A, 1)


async def test_cooldown_claimed_before_any_await(db, clock):
    import asyncio

    lim = Limiter(db, LimitConfig(user_cooldown=20, channel_cooldown=0), clock)
    a, b = await asyncio.gather(lim.acquire(GUILD, CHAN_A, 1), lim.acquire(GUILD, CHAN_B, 1))
    assert sum(isinstance(x, str) for x in (a, b)) == 1  # exactly one wins the race


async def test_refused_and_failed_requests_cost_nothing(db, clock):
    lim = Limiter(db, LimitConfig(user_cooldown=20, channel_cooldown=5, guild_daily_cap=1), clock)
    t = await lim.acquire(GUILD, CHAN_A, 1)
    await lim.finish(t, ok=False)  # e.g. AI timeout
    assert await db.usage_today(GUILD, clock()) == 0
    t = await lim.acquire(GUILD, CHAN_A, 1)  # cooldown given back: retry works immediately
    assert not isinstance(t, str)
    assert "Daily limit" in await lim.acquire(GUILD, CHAN_B, 2)  # in-flight counts toward cap
    await lim.finish(t, ok=True)
    assert await db.usage_today(GUILD, clock()) == 1
