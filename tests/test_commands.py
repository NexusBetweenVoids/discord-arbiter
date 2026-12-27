"""Command helpers: permission checks, status/version text."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

from arbiter import periods
from arbiter.commands import (
    can_edit_alias_of,
    can_manage_channels,
    can_manage_server,
    version_text,
)

from .test_bot import FakeInteraction, bot, cmd, seed, verdict  # noqa: F401


def perms(**kw):
    base = {"administrator": False, "manage_channels": False, "manage_guild": False}
    base.update(kw)
    return SimpleNamespace(**base)


def test_permissions():
    assert can_manage_channels(perms(manage_channels=True))
    assert can_manage_channels(perms(administrator=True))
    assert not can_manage_channels(perms(manage_guild=True))
    assert can_manage_server(perms(manage_guild=True))
    assert not can_manage_server(perms(manage_channels=True))
    assert can_edit_alias_of(1, 1, perms())  # self
    assert not can_edit_alias_of(1, 2, perms())
    assert can_edit_alias_of(1, 2, perms(manage_guild=True))


def test_version_text():
    t = version_text("0.2.0", "abcdef1234567890", "deepseek/x", "deepseek/x")
    assert t == "Arbiter 0.2.0 · commit abcdef123456 · model `deepseek/x` · selector same"
    assert "selector `cheap`" in version_text("1", "unknown", "big", "cheap")


async def test_tldr_and_summarize_take_a_period(bot):  # noqa: F811
    """All four commands offer the same period choices, and the chosen one is used."""
    await seed(bot.db)
    seen = []
    orig = bot.pipeline.run

    async def spy(req, progress):
        seen.append(req.period)
        return await orig(req, progress)

    bot.pipeline.run = spy
    bot.limiter.cfg = dataclasses.replace(bot.limiter.cfg, enabled=False)
    for name in ("tldr", "tldr-private", "summarize", "summarize-private"):
        c = cmd(bot, name)
        option = next(p for p in c.parameters if p.name == "period")
        assert [ch.value for ch in option.choices] == [v for v, _ in periods.CHOICES]
        assert not option.required
        bot.pipeline.arbiter.responses.append(verdict("📝 gist", "answer"))
        await c.callback(FakeInteraction(), topic=None, period=option.choices[-1])
    assert seen == ["7d"] * 4
