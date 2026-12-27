"""Reaction summon: ⚖️ on a message in a watched channel summons a judgement anchored there."""

from __future__ import annotations

import itertools
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import discord
import pytest

from arbiter import reaction_summon
from arbiter.bot import make_intents
from arbiter.config import Settings
from arbiter.reaction_summon import DEDUPE_TTL, ReactionSummoner, emoji_matches

from .conftest import CHAN_A, CHAN_B, GUILD, msg
from .test_bot import BOT_ID, FakeChannel, FakeMessage, bot, seed, verdict  # noqa: F401

_seq = itertools.count(1)


def snowflake(age: float = 0.0) -> int:
    base = discord.utils.time_snowflake(datetime.fromtimestamp(time.time() - age, UTC))
    return base + next(_seq)  # unique within the same millisecond


class ReactChannel(FakeChannel):
    def __init__(self, cid=CHAN_A):
        super().__init__(cid)
        self.messages: dict[int, FakeMessage] = {}
        self.fetches = 0

    def add(self, content="pineapple is a crime", *, author=2, age=0.0) -> FakeMessage:
        m = FakeMessage(content, author=author, channel=self)
        m.id = snowflake(age)
        self.messages[m.id] = m
        return m

    async def fetch_message(self, mid):
        self.fetches += 1
        return self.messages[mid]


def payload(m, *, user=5, emoji="⚖️", bot_user=False, author_id=None):
    member = SimpleNamespace(id=user, bot=bot_user, name=f"u{user}", display_name=f"User{user}")
    return SimpleNamespace(
        guild_id=GUILD,
        channel_id=m.channel.id,
        message_id=m.id,
        user_id=user,
        member=member,
        emoji=discord.PartialEmoji(name=emoji),
        message_author_id=author_id if author_id is not None else m.author.id,
        burst=False,
    )


@pytest.fixture
async def rbot(bot, monkeypatch):  # noqa: F811
    bot.settings.reaction_summon = True
    ch = ReactChannel()
    channels = {CHAN_A: ch, CHAN_B: ReactChannel(CHAN_B)}
    monkeypatch.setattr(bot, "get_channel", lambda cid: channels.get(cid))
    await seed(bot.db)
    bot.ch = ch
    return bot


async def test_off_by_default(bot):  # noqa: F811
    assert Settings().reaction_summon is False  # type: ignore[call-arg]
    assert Settings().reaction_summon_emoji == "⚖️"  # type: ignore[call-arg]
    assert not make_intents().guild_reactions
    assert not bot.intents.guild_reactions
    m = ReactChannel().add()
    assert not await bot.reaction_summoner.handle(payload(m))
    assert bot.pipeline.arbiter.calls == []


def test_intent_added_only_when_enabled(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    monkeypatch.setenv("REACTION_SUMMON", "true")
    monkeypatch.setenv("REACTION_SUMMON_EMOJI", "")
    s = Settings()  # type: ignore[call-arg]
    assert s.reaction_summon_emoji == "⚖️"
    intents = reaction_summon.apply_intents(make_intents(), s)
    assert intents.guild_reactions and intents.message_content and intents.members
    assert not intents.dm_reactions


def test_emoji_matching():
    assert emoji_matches(discord.PartialEmoji(name="⚖️"), "⚖️")
    assert emoji_matches(discord.PartialEmoji(name="⚖"), "⚖️")  # no variation selector
    assert emoji_matches(discord.PartialEmoji(name="⚖️"), "⚖")
    assert not emoji_matches(discord.PartialEmoji(name="👍"), "⚖️")
    custom = discord.PartialEmoji(name="gavel", id=123456789012345678)
    for configured in ("<:gavel:123456789012345678>", "gavel:123456789012345678", "gavel"):
        assert emoji_matches(custom, configured)
    assert not emoji_matches(custom, "⚖️")
    assert not emoji_matches(discord.PartialEmoji(name="⚖️"), "")


async def test_first_reaction_summons_anchored_at_message(rbot):
    rbot.pipeline.arbiter.responses.append(verdict())
    m = rbot.ch.add("pineapple on pizza is objectively wrong", author=2)
    await rbot.ingestor.on_message(m)  # stored live, as in a watched channel
    assert await rbot.reaction_summoner.handle(payload(m, user=5))
    assert m.log[0][0] == "reply" and m.log[-1][1].startswith("⚖️ Kim wins")
    user_payload = rbot.pipeline.arbiter.calls[0]["messages"][1]["content"]
    assert "objectively wrong" in user_payload  # the reacted message is the anchor
    v = await rbot.db.last_verdict(CHAN_A)
    assert v.bot_message_id == m.replies[0].id
    assert await rbot.db.usage_today(GUILD) == 1
    stored = await rbot.db.get_message(CHAN_A, m.id)
    assert stored is not None and not stored.is_summon  # the anchor is not a summon message

    # Only the first ⚖️ per message: a second reactor, and a "restart", do nothing.
    assert not await rbot.reaction_summoner.handle(payload(m, user=6))
    assert not await ReactionSummoner(rbot).handle(payload(m, user=7))
    assert len(rbot.pipeline.arbiter.calls) == 1


async def test_reactor_is_the_summoner_and_cooldowns_apply(rbot):
    rbot.pipeline.arbiter.responses.append(verdict())
    a, b = rbot.ch.add("first"), rbot.ch.add("second")
    assert await rbot.reaction_summoner.handle(payload(a, user=5))
    # Same reactor right away: user cooldown (20 s) → refusal reply, message not claimed.
    assert not await rbot.reaction_summoner.handle(payload(b, user=5))
    assert "Cooldown" in b.log[-1][1]
    assert not await reaction_summon.already_claimed(rbot.db, CHAN_A, b.id)


async def test_daily_cap_applies(rbot):
    await rbot.db.set_daily_cap(GUILD, 1)
    await rbot.db.increment_usage(GUILD)
    m = rbot.ch.add()
    assert not await rbot.reaction_summoner.handle(payload(m))
    assert "Daily limit" in m.log[-1][1]
    assert rbot.pipeline.arbiter.calls == []


async def test_paused_is_silent_and_does_not_claim(rbot):
    await rbot.db.set_paused(GUILD, True)
    m = rbot.ch.add()
    assert not await rbot.reaction_summoner.handle(payload(m))
    assert m.log == [] and rbot.pipeline.arbiter.calls == []
    await rbot.db.set_paused(GUILD, False)
    rbot.pipeline.arbiter.responses.append(verdict())
    assert await rbot.reaction_summoner.handle(payload(m))


async def test_ignored_reactions(rbot):
    m = rbot.ch.add()
    h = rbot.reaction_summoner.handle
    assert not await h(payload(m, emoji="👍"))
    assert not await h(payload(m, bot_user=True))  # bots never summon
    assert not await h(payload(m, user=BOT_ID))  # our own reaction
    own = rbot.ch.add("⚖️ Kim wins", author=BOT_ID)
    assert not await h(payload(own, author_id=BOT_ID))  # ⚖️ on Arbiter's own reply
    old = rbot.ch.add(age=DEDUPE_TTL + 60)
    assert not await h(payload(old))
    unwatched = ReactChannel(CHAN_B).add()
    unwatched.channel = rbot.get_channel(CHAN_B)
    assert not await h(payload(unwatched))
    assert unwatched.log == []  # silent, unlike an @mention in an unwatched channel
    no_dm = payload(m)
    no_dm.guild_id = None
    assert not await h(no_dm)
    assert rbot.pipeline.arbiter.calls == [] and rbot.ch.fetches == 0


async def test_trusted_bot_reactor_allowed(rbot):
    rbot.settings.trusted_bot_ids = "77"
    rbot.pipeline.arbiter.responses.append(verdict())
    m = rbot.ch.add()
    assert await rbot.reaction_summoner.handle(payload(m, user=77, bot_user=True))


async def test_lost_race_hands_cooldown_back(rbot):
    m = rbot.ch.add()
    real_claim = reaction_summon.claim

    async def lost(*a, **k):
        return False

    reaction_summon.claim = lost
    try:
        assert not await rbot.reaction_summoner.handle(payload(m, user=5))
    finally:
        reaction_summon.claim = real_claim
    other = rbot.ch.add()
    rbot.pipeline.arbiter.responses.append(verdict())
    assert await rbot.reaction_summoner.handle(payload(other, user=5))  # no cooldown left


async def test_dedupe_prune(db):
    now = time.time()
    assert await reaction_summon.claim(db, CHAN_A, 1, now - DEDUPE_TTL - 10)
    assert await reaction_summon.claim(db, CHAN_A, 2, now)
    assert not await reaction_summon.claim(db, CHAN_A, 2, now)
    await db.set_meta("ledger:x", "1")  # unrelated meta rows are untouched
    assert await reaction_summon.prune(db, now) == 1
    assert not await reaction_summon.already_claimed(db, CHAN_A, 1)
    assert await reaction_summon.already_claimed(db, CHAN_A, 2)
    assert await db.get_meta("ledger:x") == "1"


async def test_bot_dispatches_raw_reaction_add(rbot):
    rbot.pipeline.arbiter.responses.append(verdict())
    m = rbot.ch.add()
    await rbot.on_raw_reaction_add(payload(m))
    assert m.log[-1][1].startswith("⚖️ Kim wins")


async def test_reactor_without_read_history_sees_only_the_reacted_message(rbot):
    """Same rule as a mention (open question 10): no Read Message History → the summon runs
    on the reactor's own messages plus the reacted-on message only."""
    other = rbot.ch.add("an unrelated thing the reactor can't scroll back to", author=3)
    m = rbot.ch.add("pineapple on pizza is objectively wrong", author=2)
    now = time.time()
    await rbot.db.insert_messages(
        [
            msg(other.content, author=3, id=other.id, t=now - 5),
            msg(m.content, author=2, id=m.id, t=now - 4),
        ]
    )
    rbot.pipeline.arbiter.default = verdict()
    rbot.ch._perms = SimpleNamespace(
        administrator=False, view_channel=True, read_message_history=False
    )
    assert await rbot.reaction_summoner.handle(payload(m, user=5))
    seen = "\n".join(c["messages"][1]["content"] for c in rbot.pipeline.arbiter.calls)
    assert m.content in seen and other.content not in seen


async def test_answering_the_question_after_a_reaction_still_asks_for_a_ruling(rbot):
    """⚖️ has no text: the clarifying question must not lose that a ruling was asked for."""
    rbot.pipeline.arbiter.responses += [verdict("🤔 Which argument?", kind="clarify"), verdict()]
    m = rbot.ch.add("pineapple on pizza is objectively wrong", author=2)
    assert await rbot.reaction_summoner.handle(payload(m, user=5))
    asked = m.replies[0].id
    pending = rbot.pipeline.clarify.peek(CHAN_A, 5, asked)
    assert pending is not None
    reply = FakeMessage("the pizza one", author=5, reply_to=asked)
    await rbot.on_message(reply)
    assert reply.log[-1][1].startswith("⚖️ Kim wins")
    assert rbot.pipeline.selector.calls == []  # known to be a ruling: no extra check
