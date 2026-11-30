"""Strict channel isolation (SPEC §2.3): explicit no-leak tests.

Messages with the same secret word live in channel A, channel B, a thread under A and a
channel in another guild. Every content-returning path must only see its own channel.
"""

from __future__ import annotations

import pytest

from arbiter.pipeline import Pipeline, PipelineConfig, RecallPlan, SummonRequest

from .conftest import CHAN_A, CHAN_B, CHAN_OTHER_GUILD, GUILD, GUILD2, NOW, THREAD_A, msg
from .fakes.llm import FakeLLM

SECRET = {
    CHAN_A: "alpha-secret pineapple",
    CHAN_B: "bravo-secret pineapple",
    THREAD_A: "thread-secret pineapple",
    CHAN_OTHER_GUILD: "otherguild-secret pineapple",
}


@pytest.fixture
async def seeded(db):
    ids = {}
    for ch, text in SECRET.items():
        g = GUILD2 if ch == CHAN_OTHER_GUILD else GUILD
        await db.watch_channel(ch, g, parent_id=CHAN_A if ch == THREAD_A else None)
        ms = [
            msg(f"{text} {i}", channel=ch, guild=g, t=NOW - 300 + i, author=i % 3 + 1)
            for i in range(5)
        ]
        await db.insert_messages(ms)
        ids[ch] = [m.id for m in ms]
    return ids


def _only(texts, channel):
    others = [s.split()[0] for c, s in SECRET.items() if c != channel]
    joined = " ".join(texts)
    assert SECRET[channel].split()[0] in joined
    for o in others:
        assert o not in joined, f"leak of {o} into channel {channel}"


@pytest.mark.parametrize("channel", [CHAN_A, CHAN_B, THREAD_A, CHAN_OTHER_GUILD])
async def test_db_queries_are_channel_scoped(db, seeded, channel):
    w = await db.get_window(channel, NOW - 86400)
    _only([m.content for m in w], channel)
    fts = await db.search_fts(channel, '"pineapple"')
    _only([m.content for m in fts], channel)
    around = await db.get_context_around(channel, seeded[channel][2], before=10, after=10)
    _only([m.content for m in around], channel)
    buckets = await db.busiest_buckets(channel)
    rng = await db.get_range(channel, buckets[0][0], buckets[0][0] + 3600)
    _only([m.content for m in rng], channel)
    all_ids = [i for ids in seeded.values() for i in ids]
    by_ids = await db.get_messages_by_ids(channel, all_ids)
    _only([m.content for m in by_ids], channel)
    assert {m.id for m in by_ids} == set(seeded[channel])


async def test_context_around_foreign_anchor_returns_nothing(db, seeded):
    assert await db.get_context_around(CHAN_A, seeded[CHAN_B][0]) == []
    assert await db.get_message(CHAN_A, seeded[CHAN_B][0]) is None


async def test_selector_cannot_pull_other_channel_ids(db, seeded, clock):
    """Even if the selector returns real ids from another channel, they are dropped."""
    foreign = [str(i) for i in seeded[CHAN_B]] + ["1", "2"]
    sel = FakeLLM(
        [
            '{{"intent":"verdict","confidence":0.9,"message_ids":{}}}'.format(
                str(foreign).replace("'", '"')
            )
        ]
    )
    arb = FakeLLM(['{"kind":"verdict","winner":"user1","ids":[1]}\n⚖️ user1 wins — reason.'])
    p = Pipeline(
        db,
        PipelineConfig(selector_skip_messages=0, selector_skip_tokens=0),
        selector=sel,
        arbiter=arb,
        clock=clock,
    )
    r = await p.run(SummonRequest(GUILD, CHAN_A, 1, "user1", "who wins?"), _NoProgress())
    assert r.kind == "verdict"
    assert set(r.selected_ids) <= set(seeded[CHAN_A])
    sent = "\n".join(arb.prompts + sel.prompts)
    for other in ("bravo-secret", "thread-secret", "otherguild-secret"):
        assert other not in sent


@pytest.mark.parametrize("channel", [CHAN_A, THREAD_A])
async def test_pipeline_prompts_only_contain_own_channel(db, seeded, clock, channel):
    arb = FakeLLM(['{"kind":"answer","winner":null,"ids":[]}\nok'])
    p = Pipeline(db, PipelineConfig(), selector=FakeLLM(), arbiter=arb, clock=clock)
    await p.run(SummonRequest(GUILD, channel, 1, "user1", "tl;dr?"), _NoProgress())
    _only(arb.prompts[1:], channel)


async def test_recall_search_is_channel_scoped(db, seeded, clock):
    p = Pipeline(db, PipelineConfig(), selector=FakeLLM(), arbiter=FakeLLM(), clock=clock)
    found = await p.recall_search(CHAN_B, GUILD, RecallPlan(keywords=["pineapple"]))
    _only([m.content for m in found], CHAN_B)
    bursts = await p.recall_search(THREAD_A, GUILD, RecallPlan())
    _only([m.content for m in bursts], THREAD_A)


async def test_aliases_are_guild_scoped(db):
    from arbiter.aliases import AliasStore

    store = AliasStore(db)
    assert await store.set_manual(GUILD, 1, "Al") is None
    assert await store.injectable(GUILD2, [1]) == {}
    assert await store.injectable(GUILD, [1]) == {1: ["Al"]}


class _NoProgress:
    async def status(self, text):
        pass

    async def partial(self, text):
        pass
