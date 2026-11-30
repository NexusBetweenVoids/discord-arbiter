"""/arbiter status: the current model, its price and this server's spend (owner request
2026-11-30: "just show the costs of the current model and how much we've spent")."""

from __future__ import annotations

import time
from types import SimpleNamespace

from arbiter import commands, telemetry
from arbiter.anthropic_llm import PRICES
from arbiter.db import METRICS_CARRY_DAY, METRICS_KEEP_DAYS
from arbiter.telemetry import Metrics, SummonEvent, utc_day

from .conftest import CHAN_A, GUILD
from .test_bot import FakeInteraction, Perms, bot, cmd  # noqa: F401

DAY = 86400.0


def event(at: float, *, cost: float | None, calls: int = 1, guild: int = GUILD) -> SummonEvent:
    e = SummonEvent(kind="question", guild_id=guild, channel_id=CHAN_A, total_ms=10)
    e.at, e.cost, e.llm_calls = at, cost, calls
    e.unpriced_calls = calls if cost is None else 0
    return e


def guild(gid: int = GUILD) -> SimpleNamespace:
    return SimpleNamespace(id=gid)


# ---------------------------------------------------------------- pure text
def test_status_text_shows_price_spend_and_averages():
    text = commands.status_text(
        provider="anthropic",
        model="claude-opus-5-5",
        price=PRICES["claude-opus-5-5"],
        selector_model="claude-haiku-5-5",
        selector_price=PRICES["claude-haiku-5-5"],
        periods=[
            ("Today", {"summons": 4, "cost_usd": 0.2}),
            ("7 days", {"summons": 10, "cost_usd": 1.0, "unpriced_calls": 1}),
            ("30 days", {}),
            ("All time (since 2026-10-01)", {"summons": 1, "cost_usd": 0.004}),
        ],
    )
    lines = text.splitlines()
    assert lines[0] == "**Arbiter costs** · anthropic · model `claude-opus-5-5`"
    assert lines[1] == "Price: $4.00 in · $20.00 out · $0.20 cache read per 1M tokens"
    assert lines[2].startswith("Selector `claude-haiku-5-5`: $0.10 in · $0.50 out · $0.01")
    assert "($0.50 / $2.50 above 100k prompt tokens)" in lines[2]
    assert "• Today: $0.20 · 4 summons · avg $0.05" in lines
    assert "• 7 days: ≥ $1.00 · 10 summons · avg ≥ $0.10" in lines
    assert "• 30 days: $0.00 · no summons" in lines
    assert "• All time (since 2026-10-01): $0.0040 · 1 summon · avg $0.0040" in lines
    assert lines[-1].startswith("≥: some calls had no known price")
    assert len(text) < 1900


def test_status_text_unknown_price_and_same_selector():
    text = commands.status_text(
        provider="openrouter",
        model="vendor/model",
        price=None,
        selector_model="vendor/model",
        selector_price=None,
        periods=[("Today", {})],
    )
    assert "Price: price unknown" in text and "Selector" not in text and "≥" not in text


# ---------------------------------------------------------------- telemetry
def test_unpriced_calls_are_counted_and_rolled_up():
    with telemetry.summon("question", GUILD, CHAN_A) as ev:
        telemetry.note_llm_call(
            "m", prompt_tokens=1, completion_tokens=1, cached_tokens=0, cost=None, streamed=True
        )
        telemetry.note_llm_call(
            "m", prompt_tokens=1, completion_tokens=1, cached_tokens=0, cost=0.5, streamed=False
        )
    assert ev.unpriced_calls == 1 and ev.cost == 0.5
    assert telemetry.rollup_deltas(ev)["unpriced_calls"] == 1


# ---------------------------------------------------------------- the bot
async def test_bot_status_sums_windows_from_rollups_and_pending(bot):  # noqa: F811
    now = time.time()
    bot.metrics.record(event(now - 3 * DAY, cost=0.3))
    bot.metrics.record(event(now - 20 * DAY, cost=1.0))
    bot.metrics.record(event(now - 100 * DAY, cost=None))  # unpriced
    bot.metrics.record(event(now - 100 * DAY, cost=0.5, guild=GUILD + 1))  # another server
    await bot.flush_metrics()
    bot.metrics = Metrics()  # restart: only the rollups are left
    bot.metrics.record(event(now, cost=0.2))  # not flushed yet
    text = await bot.status_text(guild())
    first = utc_day(now - 100 * DAY)
    assert "**Arbiter costs** · openrouter" in text and "Price: price unknown" in text
    assert "• Today: $0.20 · 1 summon · avg $0.20" in text
    assert "• 7 days: $0.50 · 2 summons · avg $0.25" in text
    assert "• 30 days: $1.50 · 3 summons · avg $0.50" in text
    assert f"• All time (since {first}): ≥ $1.50 · 4 summons · avg ≥ $0.38" in text


async def test_bot_status_prices_the_anthropic_model(bot):  # noqa: F811
    bot.settings.llm_provider = "anthropic"
    bot.settings.llm_model = "claude-opus-5-5"
    bot.settings.selector_model = "claude-unknown-9"
    text = await bot.status_text(guild())
    assert "Price: $4.00 in · $20.00 out · $0.20 cache read per 1M tokens" in text
    assert "Selector `claude-unknown-9`: price unknown" in text


async def test_all_time_survives_the_rollup_pruning(db):
    now = time.time()
    old = utc_day(now - (METRICS_KEEP_DAYS + 5) * DAY)
    await db.add_daily_metrics({(old, GUILD, "cost_usd"): 2.0, (old, GUILD, "summons"): 3.0}, now)
    # the next write prunes the old day into the carry row
    await db.add_daily_metrics({(utc_day(now), GUILD, "cost_usd"): 1.0}, now)
    await db.add_daily_metrics({(old, GUILD, "cost_usd"): 0.5}, now)  # late delta, old day
    await db.add_daily_metrics({(utc_day(now), GUILD, "summons"): 1.0}, now)
    days = await db.daily_metrics(GUILD, METRICS_CARRY_DAY)
    assert old not in days
    assert days[METRICS_CARRY_DAY] == {"cost_usd": 2.5, "summons": 3.0}
    assert telemetry.sum_days(days, METRICS_CARRY_DAY) == {"cost_usd": 3.5, "summons": 4.0}


async def test_all_time_label_without_a_start_day_once_pruned(bot):  # noqa: F811
    now = time.time()
    old = utc_day(now - (METRICS_KEEP_DAYS + 5) * DAY)
    await bot.db.add_daily_metrics({(old, GUILD, "summons"): 1.0}, now)
    await bot.db.add_daily_metrics({(utc_day(now), GUILD, "summons"): 1.0}, now)
    text = await bot.status_text(guild())
    assert "• All time: $0.00 · 2 summons · avg $0.00" in text


async def test_status_command_keeps_its_permission_model(bot):  # noqa: F811
    it = FakeInteraction(perms=Perms())
    await cmd(bot, "arbiter", "status").callback(it)
    assert "Manage Server" in " ".join(str(x) for x in it.timeline)
    ok = FakeInteraction(perms=Perms(manage_guild=True))
    await cmd(bot, "arbiter", "status").callback(ok)
    assert ok.timeline[0] == "defer(ephemeral=True)" and "Arbiter costs" in ok.edits[-1]
