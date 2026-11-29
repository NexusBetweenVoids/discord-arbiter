"""Round 8 (performance): FTS join order, row-value context queries, schema v5, selector id
ranges, cache-stable windows, trailing header fields, progress editor, startup gap-fill."""

from __future__ import annotations

import random

import pytest

from arbiter.db import _MSG_COLS, MIGRATIONS, _row_to_message

from .conftest import CHAN_A, CHAN_B, GUILD, NOW, msg


# ---------------------------------------------------------------- FTS (#1)
async def _old_search_fts(
    db, channel_id, match, *, start=None, end=None, author_ids=None, limit=20
):
    """The pre-round-8 query (rowid IN subquery), kept here as the reference semantics."""
    inner = "SELECT id FROM messages WHERE channel_id=? AND is_summon=0"
    params: list = [channel_id]
    if start is not None:
        inner += " AND created_at>=?"
        params.append(start)
    if end is not None:
        inner += " AND created_at<?"
        params.append(end)
    if author_ids:
        inner += f" AND author_id IN ({','.join('?' * len(author_ids))})"
        params.extend(author_ids)
    sql = (
        f"SELECT {_MSG_COLS} FROM ("  # noqa: S608
        "SELECT rowid AS rid, bm25(messages_fts) AS score FROM messages_fts "
        f"WHERE messages_fts MATCH ? AND rowid IN ({inner}) ORDER BY score LIMIT ?"
        ") hits JOIN messages m ON m.id = hits.rid AND m.channel_id = ? "
        "ORDER BY hits.score, m.created_at DESC"
    )
    async with db.conn.execute(sql, [match, *params, limit, channel_id]) as cur:
        return [_row_to_message(r) for r in await cur.fetchall()]


async def _seed_fts(db):
    rnd = random.Random(8)  # noqa: S311 - deterministic test data
    words = "pizza pineapple anchovies gpu lan elden ring newt lich paladin crest heron".split()
    msgs = []
    for i in range(600):
        channel = CHAN_A if i % 3 else CHAN_B
        text = " ".join(rnd.choice(words) for _ in range(rnd.randint(2, 12)))
        msgs.append(
            msg(
                text,
                id=50_000 + i,
                channel=channel,
                author=1 + i % 4,
                t=NOW - 86400 * 30 + i * 3600,
                is_summon=i % 17 == 0,
            )
        )
    # A message in the other channel that would rank first everywhere.
    msgs.append(msg("heron heron heron heron", id=49_999, channel=CHAN_B, t=NOW - 10))
    await db.insert_messages(msgs)


async def test_fts_rewrite_matches_reference_and_isolates_channels(db):
    await _seed_fts(db)
    cases = [
        {},
        {"start": NOW - 86400 * 20},
        {"end": NOW - 86400 * 10},
        {"start": NOW - 86400 * 25, "end": NOW - 86400 * 5},
        {"author_ids": [2, 3]},
        {"author_ids": [1], "end": NOW - 86400 * 7, "limit": 5},
    ]
    for match in ['"heron"', '"pi"*', '"lich"* OR "newt"*', '"elden ring"', '"zzz"*']:
        for kw in cases:
            for channel in (CHAN_A, CHAN_B):
                new = await db.search_fts(channel, match, **kw)
                old = await _old_search_fts(db, channel, match, **kw)
                assert [m.id for m in new] == [m.id for m in old], (match, kw, channel)
                assert all(m.channel_id == channel and not m.is_summon for m in new)
    hits_a = await db.search_fts(CHAN_A, '"heron"', limit=50)
    assert 49_999 not in {m.id for m in hits_a}  # top-ranked hit lives in the other channel


async def test_fts_is_driven_by_the_fts_index(db):
    await _seed_fts(db)
    captured: list[str] = []
    real = db._fetchall

    async def spy(sql, params=()):
        captured.append(sql)
        return await real(sql, params)

    db._fetchall = spy
    await db.search_fts(CHAN_A, '"heron"', end=NOW, author_ids=[1])
    db._fetchall = real
    async with db.conn.execute(
        "EXPLAIN QUERY PLAN " + captured[0], ['"heron"', CHAN_A, 0, 1, 10, CHAN_A]
    ) as cur:
        plan = [r[3] for r in await cur.fetchall()]
    assert not any("LIST SUBQUERY" in p for p in plan), plan
    assert plan.index(next(p for p in plan if "messages_fts" in p)) < plan.index(
        next(p for p in plan if "SEARCH x" in p)
    ), plan


# ---------------------------------------------------------------- context around (#2)
async def test_context_around_with_identical_timestamps(db):
    t = NOW - 1000
    same = [msg(f"m{i}", id=70_000 + i, t=t) for i in range(7)]
    await db.insert_messages(
        [msg("before", id=60_000, t=t - 5), *same, msg("after", id=80_000, t=t + 5)]
    )
    ctx = await db.get_context_around(CHAN_A, 70_003, before=3, after=3)
    assert [m.id for m in ctx] == [70_000, 70_001, 70_002, 70_003, 70_004, 70_005, 70_006]
    ctx = await db.get_context_around(CHAN_A, 70_000, before=2, after=1)
    assert [m.id for m in ctx] == [60_000, 70_000, 70_001]
    ctx = await db.get_context_around(CHAN_A, 70_006, before=1, after=2)
    assert [m.id for m in ctx] == [70_005, 70_006, 80_000]


async def test_context_queries_seek_the_index(db):
    sql = (
        f"SELECT {_MSG_COLS} FROM messages m WHERE m.channel_id=? AND m.is_summon=0 AND "  # noqa: S608
        "(m.created_at, m.id) < (?, ?) ORDER BY m.created_at DESC, m.id DESC LIMIT ?"
    )
    async with db.conn.execute("EXPLAIN QUERY PLAN " + sql, (1, 1.0, 1, 3)) as cur:
        plan = " ".join(r[3] for r in await cur.fetchall())
    assert "(created_at,rowid)<(?,?)" in plan.replace(" ", ""), plan


# ---------------------------------------------------------------- schema v5 (#14)
async def test_v5_drops_unused_index_but_keeps_guild_index(db):
    assert len(MIGRATIONS) == 5
    async with db.conn.execute("PRAGMA index_list(messages)") as cur:
        names = {r[1] for r in await cur.fetchall()}
    assert "ix_messages_channel_id" not in names
    assert {"ix_messages_channel_created", "ix_messages_channel_author"} <= names
    assert "ix_messages_guild_author" in names  # /arbiter status per-guild COUNT
    async with db.conn.execute(
        "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM messages WHERE guild_id=?", (GUILD,)
    ) as cur:
        plan = " ".join(r[3] for r in await cur.fetchall())
    assert "ix_messages_guild_author" in plan
    await db.insert_messages([msg("a"), msg("b", channel=CHAN_B)])
    assert await db.newest_message_id(CHAN_A) is not None
    assert await db.count_guild_messages(GUILD) == 2


# ---------------------------------------------------------------- LLM client (#4 #5 #6)
async def test_keepalive_and_warm_up_spend_no_tokens():
    from arbiter.llm import KEEPALIVE_EXPIRY_SECONDS, LLMClient

    from .fakes.openai_server import FakeOpenAIServer

    srv = FakeOpenAIServer()
    url = await srv.start()
    c = LLMClient(base_url=url, api_key="k", model="m")
    pool = c._http._transport._pool
    assert pool._keepalive_expiry == KEEPALIVE_EXPIRY_SECONDS == 300
    assert await c.warm_up() is True
    assert srv.requests == []  # no chat completion -> no tokens
    assert len(pool.connections) == 1
    await c.complete([{"role": "user", "content": "hi"}])
    assert len(pool.connections) == 1  # the warmed connection was reused
    await c.aclose()
    await srv.stop()


async def test_warm_up_never_raises():
    from arbiter.llm import LLMClient

    c = LLMClient(base_url="http://127.0.0.1:9/v1", api_key="k", model="m")
    assert await c.warm_up() is False
    await c.aclose()


async def test_selector_client_fails_fast_and_shares_the_pool(monkeypatch, tmp_path, db):
    from arbiter.bot import ArbiterBot
    from arbiter.config import Settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    monkeypatch.setenv("SELECTOR_MODEL", "other/model")
    b = ArbiterBot(Settings(), db)  # type: ignore[call-arg]
    sel, arb = b.selector_llm, b.arbiter_llm
    assert sel.timeout == 10 and sel.client.max_retries == 0 and sel.model == "other/model"
    assert arb.timeout == 30 and arb.client.max_retries == 1
    assert sel.client._client is arb.client._client  # one connection pool
    await sel.aclose()  # not the owner: must not close the shared pool
    assert not arb.client._client.is_closed
    await arb.aclose()
    assert arb.client._client.is_closed

    monkeypatch.setenv("SELECTOR_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("SELECTOR_API_KEY", "y")
    b2 = ArbiterBot(Settings(), db)  # type: ignore[call-arg]
    assert b2.selector_llm.client._client is not b2.arbiter_llm.client._client
    await b2.selector_llm.aclose()
    await b2.arbiter_llm.aclose()


def test_cached_tokens_are_read_from_usage():
    from types import SimpleNamespace

    from arbiter.llm import CallInfo, _fill_usage

    info = CallInfo()
    _fill_usage(
        info,
        SimpleNamespace(
            prompt_tokens=30000,
            completion_tokens=50,
            completion_tokens_details=None,
            prompt_tokens_details=SimpleNamespace(cached_tokens=28000),
        ),
    )
    assert info.cached_tokens == 28000
    info2 = CallInfo()
    _fill_usage(info2, SimpleNamespace(prompt_tokens_details={"cached_tokens": 7}))
    assert info2.cached_tokens == 7


async def test_recall_planner_llm_error_falls_back_to_keywords(db):
    from arbiter.pipeline import Pipeline, PipelineConfig, SummonRequest

    from .conftest import Clock
    from .fakes.llm import FakeLLM, timeout_error

    await db.insert_messages([msg("the pineapple argument was settled", t=NOW - 86400 * 9)])
    sel = FakeLLM([timeout_error()])
    arb = FakeLLM(['{"kind":"answer"}\nFound it.'])
    p = Pipeline(db, PipelineConfig(), selector=sel, arbiter=arb, clock=Clock())
    r = await p.run(SummonRequest(GUILD, CHAN_A, 1, "Bob", "pineapple argument", "recall"), _Rec())
    assert r.text == "Found it." and len(arb.calls) == 1


class _Rec:
    def __init__(self):
        self.statuses: list[str] = []
        self.partials: list[str] = []

    async def status(self, text):
        self.statuses.append(text)

    async def partial(self, text):
        self.partials.append(text)


# ---------------------------------------------------------------- progress editor (#3)
class _SlowProgress:
    """A ProgressEditor whose sends take ``delay`` s; records (text, start, end) order."""

    @staticmethod
    def make(delay=0.05, fail_on=()):
        import asyncio

        from arbiter.bot import ProgressEditor

        class P(ProgressEditor):
            def __init__(self):
                super().__init__()
                self.sent: list[str] = []
                self.in_flight = 0
                self.max_in_flight = 0

            async def _send(self, text):
                self.in_flight += 1
                self.max_in_flight = max(self.max_in_flight, self.in_flight)
                try:
                    await asyncio.sleep(delay)
                    if text in fail_on:
                        raise RuntimeError("discord said no")
                    self.sent.append(text)
                finally:
                    self.in_flight -= 1
                return type("M", (), {"id": 1})()

            async def final(self, text):
                await self._close()
                await self._send(text)
                return 1

        return P()


async def test_progress_does_not_block_and_coalesces():
    import asyncio
    import time

    p = _SlowProgress.make(delay=0.05)
    t = time.perf_counter()
    await p.status("🔍 Reading 3 messages…")
    for i in range(10):
        await p.partial(f"part {i}")
    assert time.perf_counter() - t < 0.02  # nothing awaited Discord
    await asyncio.sleep(0.12)
    await p.final("answer")
    assert p.sent == ["part 9", "answer"]  # superseded texts were never sent
    assert p.max_in_flight == 1  # never two edits at once


async def test_final_wins_and_nothing_is_edited_after_it():
    import asyncio

    p = _SlowProgress.make(delay=0.05)
    await p.status("🔍 Reading…")
    await asyncio.sleep(0)  # the status edit is now in flight
    await p.partial("half an ans ▌")
    await p.final("answer")  # waits for the in-flight edit, drops the pending partial
    await p.partial("late partial ▌")
    await p.status("late status")
    await asyncio.sleep(0.15)
    assert p.sent == ["🔍 Reading…", "answer"]
    assert p.max_in_flight == 1


async def test_failed_progress_edit_is_not_fatal():
    import asyncio

    p = _SlowProgress.make(delay=0.01, fail_on=("🔍 Reading…",))
    await p.status("🔍 Reading…")
    await asyncio.sleep(0.03)
    await p.partial("more ▌")
    assert await p.final("answer") == 1
    assert p.sent[-1] == "answer" and "🔍 Reading…" not in p.sent


class _BrokenTyping:
    async def __aenter__(self):
        import discord

        raise discord.HTTPException(type("R", (), {"status": 500, "reason": "x"})(), "boom")

    async def __aexit__(self, *a):
        return False


class _HangingTyping:
    async def __aenter__(self):
        import asyncio

        await asyncio.Event().wait()

    async def __aexit__(self, *a):
        return False


async def test_typing_failure_or_hang_never_affects_the_summon(bot_factory):
    import json

    from .test_bot import FakeChannel, FakeMessage, seed

    for typing_cls in (_BrokenTyping, _HangingTyping):
        bot = await bot_factory()
        await seed(bot.db)
        bot.pipeline.arbiter.responses.append(
            json.dumps({"kind": "verdict", "winner": "Kim"}) + "\n⚖️ Kim wins — better argument."
        )
        ch = FakeChannel()
        ch.typing = typing_cls
        m = FakeMessage("<@999999> who's right?", channel=ch)
        await bot.on_message(m)
        assert m.log[-1][1].startswith("⚖️ Kim wins"), typing_cls
        assert not [t for t in __import__("asyncio").all_tasks() if t.get_name() == "typing"]


@pytest.fixture
async def bot_factory(db, monkeypatch, tmp_path):
    from types import SimpleNamespace

    from arbiter.bot import ArbiterBot
    from arbiter.config import Settings

    from .conftest import BOT_ID
    from .fakes.llm import FakeLLM

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "arbiter.sqlite3"))
    monkeypatch.setattr(ArbiterBot, "user", property(lambda s: SimpleNamespace(id=BOT_ID)))
    bots = []

    async def make():
        b = ArbiterBot(Settings(), db)  # type: ignore[call-arg]
        b.ingestor.bot_user_id = BOT_ID
        b.pipeline.arbiter = FakeLLM()
        b.pipeline.selector = FakeLLM()
        await db.watch_channel(CHAN_A, GUILD)
        b.ingestor.synced.add(CHAN_A)
        bots.append(b)
        return b

    yield make
    for b in bots:
        for t in list(b._tasks):
            t.cancel()
        await b.selector_llm.aclose()
        await b.arbiter_llm.aclose()
