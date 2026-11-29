"""One-time welcome message per guild (WELCOME_MESSAGE)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord
import pytest

from arbiter import messages as msg
from arbiter import welcome
from arbiter.config import Settings

from .conftest import CHAN_A, CHAN_B, GUILD, GUILD2
from .test_bot import FakeChannel, FakeInteraction, bot, cmd  # noqa: F401


class JoinChannel(FakeChannel):
    def __init__(self, cid, position, *, can_post=True, guild_id=GUILD2):
        super().__init__(cid)
        self.position = position
        self.guild = SimpleNamespace(id=guild_id)
        self._post = can_post

    def permissions_for(self, member):
        return SimpleNamespace(view_channel=self._post, send_messages=self._post)


def joined_guild(*channels, system=None, gid=GUILD2):
    return SimpleNamespace(
        id=gid, me=SimpleNamespace(id=1), system_channel=system, text_channels=list(channels)
    )


@pytest.fixture
async def wbot(bot):  # noqa: F811
    bot.settings.welcome_message = True
    return bot


async def _settle(b):
    await asyncio.gather(*list(b._tasks), return_exceptions=True)


def test_text_is_short_and_ping_free():
    lines = msg.WELCOME.split("\n")
    assert 1 <= len(lines) <= 4
    t = msg.WELCOME
    assert "indefinitely" in t and "/arbiter pause" in t and "@Arbiter" in t
    assert "/ask" in t and "/tldr" in t
    assert "@everyone" not in t and "@here" not in t and "<@" not in t
    assert len(t) < 2000


def test_text_mentions_only_real_commands(bot):  # noqa: F811
    import re

    top = {c.name for c in bot.tree.get_commands()}
    for name in re.findall(r"`/([a-z-]+)", msg.WELCOME):
        assert name in top, name


def test_off_by_default(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    assert Settings().welcome_message is False  # type: ignore[call-arg]
    monkeypatch.setenv("WELCOME_MESSAGE", "true")
    assert Settings().welcome_message is True  # type: ignore[call-arg]


async def test_disabled_posts_nothing(bot):  # noqa: F811
    sysch = JoinChannel(1, 0)
    await bot.on_guild_join(joined_guild(sysch, system=sysch))
    assert sysch.sent == []
    assert not await welcome.already_posted(bot.db, GUILD2)


async def test_join_posts_once_in_system_channel(wbot):
    general, sysch = JoinChannel(1, 0), JoinChannel(2, 5)
    g = joined_guild(general, sysch, system=sysch)
    await wbot.on_guild_join(g)
    assert sysch.sent == [msg.WELCOME] and general.sent == []
    await wbot.on_guild_join(g)  # kicked and re-invited: still once
    assert len(sysch.sent) == 1
    assert await welcome.already_posted(wbot.db, GUILD2)


async def test_join_falls_back_to_first_postable_channel(wbot):
    locked_sys = JoinChannel(9, 0, can_post=False)
    a, b = JoinChannel(3, 2), JoinChannel(4, 1, can_post=False)
    await wbot.on_guild_join(joined_guild(a, b, locked_sys, system=locked_sys))
    assert a.sent and not b.sent and not locked_sys.sent


async def test_join_without_any_postable_channel_keeps_flag_free(wbot):
    await wbot.on_guild_join(joined_guild(JoinChannel(3, 0, can_post=False)))
    assert not await welcome.already_posted(wbot.db, GUILD2)


async def test_failed_send_releases_the_flag(wbot):
    ch = JoinChannel(3, 0)
    ch.can_send = False  # FakeChannel.send raises Forbidden
    assert not await welcome.post_once(wbot, GUILD2, ch)
    assert not await welcome.already_posted(wbot.db, GUILD2)
    ch.can_send = True
    assert await welcome.post_once(wbot, GUILD2, ch)


async def test_first_watch_in_guild_posts_welcome_after_notice(wbot):
    await wbot.db._write("DELETE FROM watched_channels")  # fresh guild
    target = FakeChannel(CHAN_B)
    await cmd(wbot, "watch").callback(FakeInteraction(), channel=target)
    await _settle(wbot)
    assert len(target.sent) == 2 and "logging this channel" in target.sent[0]
    assert target.sent[1] == msg.WELCOME
    # A second channel, and a re-watch: no more welcomes.
    other = FakeChannel(CHAN_A)
    await cmd(wbot, "watch").callback(FakeInteraction(), channel=other)
    await _settle(wbot)
    assert len(other.sent) == 1


async def test_watch_in_guild_that_already_watched_marks_done_silently(wbot):
    # The fixture's guild already watches CHAN_A (e.g. from before this feature).
    target = FakeChannel(CHAN_B)
    await cmd(wbot, "watch").callback(FakeInteraction(), channel=target)
    await _settle(wbot)
    assert len(target.sent) == 1  # only the consent notice
    assert await welcome.already_posted(wbot.db, GUILD)
    assert await wbot.db.get_meta(f"welcome:posted:{GUILD}") == "skipped"


async def test_welcome_after_join_means_no_second_on_watch(wbot):
    await wbot.db._write("DELETE FROM watched_channels")
    sysch = JoinChannel(7, 0, guild_id=GUILD)
    await wbot.on_guild_join(joined_guild(sysch, system=sysch, gid=GUILD))
    target = FakeChannel(CHAN_B)
    await cmd(wbot, "watch").callback(FakeInteraction(), channel=target)
    await _settle(wbot)
    assert len(sysch.sent) == 1 and len(target.sent) == 1


async def test_forum_watch_posts_in_notice_post(wbot, monkeypatch):
    await wbot.db._write("DELETE FROM watched_channels")
    post = FakeChannel(555)
    monkeypatch.setattr(wbot, "get_channel", lambda cid: post if cid == 555 else None)
    forum = SimpleNamespace(id=CHAN_B, guild=SimpleNamespace(id=GUILD))  # no .send
    assert await welcome.after_watch(wbot, forum, 555, first=True)
    assert post.sent == [msg.WELCOME]


async def test_sends_with_no_mentions(wbot):
    seen = {}

    class Spy(FakeChannel):
        async def send(self, content, **kw):
            seen.update(kw)
            return await super().send(content, **kw)

    assert await welcome.post_once(wbot, GUILD2, Spy(CHAN_A))
    am = seen["allowed_mentions"]
    assert isinstance(am, discord.AllowedMentions)
    assert not am.everyone and not am.users and not am.roles
