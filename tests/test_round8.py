"""Round 8 (performance): FTS join order, row-value context queries, schema v5, selector id
ranges, cache-stable windows, trailing header fields, progress editor, startup gap-fill."""

from __future__ import annotations

import random

import pytest

from arbiter.db import MIGRATIONS, MSG_COLS, row_to_message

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
        f"SELECT {MSG_COLS} FROM ("  # noqa: S608
        "SELECT rowid AS rid, bm25(messages_fts) AS score FROM messages_fts "
        f"WHERE messages_fts MATCH ? AND rowid IN ({inner}) ORDER BY score LIMIT ?"
        ") hits JOIN messages m ON m.id = hits.rid AND m.channel_id = ? "
        "ORDER BY hits.score, m.created_at DESC"
    )
    async with db.conn.execute(sql, [match, *params, limit, channel_id]) as cur:
        return [row_to_message(r) for r in await cur.fetchall()]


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
        f"SELECT {MSG_COLS} FROM messages m WHERE m.channel_id=? AND m.is_summon=0 AND "  # noqa: S608
        "(m.created_at, m.id) < (?, ?) ORDER BY m.created_at DESC, m.id DESC LIMIT ?"
    )
    async with db.conn.execute("EXPLAIN QUERY PLAN " + sql, (1, 1.0, 1, 3)) as cur:
        plan = " ".join(r[3] for r in await cur.fetchall())
    # The index is entered at the anchor (a created_at bound), not walked from one end.
    # Newer SQLite prints the row value; older versions use the created_at part of it.
    compact = plan.replace(" ", "")
    assert "ix_messages_channel_created" in plan, plan
    assert "(created_at,rowid)<(?,?)" in compact or "created_at<?" in compact, plan


# ---------------------------------------------------------------- schema v5 (#14)
async def test_v5_drops_unused_index_but_keeps_guild_index(db):
    assert len(MIGRATIONS) >= 5  # v6+ add columns, the index changes stay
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
    # Round 12: no SDK retries; arbiter.resilience retries once (jittered, Retry-After).
    assert arb.timeout == 30 and arb.client.max_retries == 0 and b.arbiter_chat.retries == 1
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


async def test_progress_edits_are_spaced_but_final_is_not_delayed():
    import asyncio
    import time

    p = _SlowProgress.make(delay=0.0)
    p.min_interval = 0.3
    stamps: list[tuple[str, float]] = []
    real = p._send

    async def send(text):
        stamps.append((text, time.monotonic()))
        return await real(text)

    p._send = send
    await p.status("s1")
    await asyncio.sleep(0.01)
    await p.partial("p1")
    await asyncio.sleep(0.05)
    await p.partial("p2")  # replaces p1 while waiting for the slot
    await asyncio.sleep(0.4)
    assert [t for t, _ in stamps] == ["s1", "p2"]
    assert stamps[1][1] - stamps[0][1] >= 0.29
    await p.partial("p3")  # waits for its slot …
    t = time.monotonic()
    await p.final("answer")  # … but the final doesn't
    assert time.monotonic() - t < 0.1
    assert [t for t, _ in stamps] == ["s1", "p2", "answer"]


# ---------------------------------------------------------------- selector id ranges (#9)
def test_validate_ids_expands_clamps_and_caps_ranges():
    from arbiter import pipeline as P

    s2i = {str(i): 1000 + i for i in range(1, 11)}
    assert P.validate_ids(["2-4"], s2i) == [1002, 1003, 1004]
    assert P.validate_ids(["#4-#2", "3", "9–99"], s2i) == [1002, 1003, 1004, 1009, 1010]
    assert P.validate_ids(["0-2", "x-y", "5..6"], s2i) == [1001, 1002, 1005, 1006]
    assert P.validate_ids(["1-1"], s2i) == [1001]
    # sparse candidate set (a selection keeps the window's numbering): gaps are skipped
    sparse = {"3": 3, "7": 7, "8": 8}
    assert P.validate_ids(["1-999999"], sparse) == [3, 7, 8]
    big = {str(i): i for i in range(1, 8001)}
    assert len(P.validate_ids(["1-8000"], big)) == P.MAX_SELECTED_IDS
    assert len(P.validate_ids([str(i) for i in range(1, 8001)], big)) == P.MAX_SELECTED_IDS


def test_selector_output_accepts_ranges():
    from arbiter.pipeline import parse_selector_output

    out = parse_selector_output('{"intent":"verdict","message_ids":["1-3","#7", 9, "#10-#12"]}')
    assert out.message_ids == ["1-3", "7", "9", "10-#12"]


async def test_selector_ranges_select_the_messages(db):
    import json

    from arbiter.pipeline import Pipeline, PipelineConfig, SummonRequest

    from .conftest import Clock
    from .fakes.llm import FakeLLM

    await db.watch_channel(CHAN_A, GUILD)
    msgs = [msg(f"line {i}", id=300 + i, t=NOW - 3000 + i, author=1 + i % 2) for i in range(150)]
    await db.insert_messages(msgs)
    sel = FakeLLM(
        [json.dumps({"intent": "verdict", "confidence": 0.9, "message_ids": ["3-5", "140-999"]})]
    )
    arb = FakeLLM(['{"kind":"verdict","winner":"A"}\n⚖️ A wins — reasons.\n{"ids":["3"]}'])
    p = Pipeline(db, PipelineConfig(), selector=sel, arbiter=arb, clock=Clock())
    r = await p.run(SummonRequest(GUILD, CHAN_A, 1, "A", "who is right?"), _Rec())
    assert r.selected_ids == [302, 303, 304, *range(439, 450)]
    assert "range" in sel.calls[0]["messages"][0]["content"]


# ---------------------------------------------------------------- trailer (#11)
def test_split_trailer_new_style_and_robustness():
    from arbiter.pipeline import parse_header, split_trailer, visible_partial

    t, b = split_trailer('⚖️ Kim wins — better argument.\n{"ids":[1,2]}')
    assert t == {"ids": [1, 2]} and b == "⚖️ Kim wins — better argument."
    t, b = split_trailer('A\nB\n```json\n{"ids":[3],"aliases":{"new":[]}}\n```')
    assert t == {"ids": [3], "aliases": {"new": []}} and b == "A\nB"
    t, b = split_trailer('A\n{\n  "ids": [3]\n}\n')
    assert t == {"ids": [3]} and b == "A"
    t, b = split_trailer('{"ids":[]}')  # empty reply, trailer only
    assert t == {"ids": []} and b == ""
    t, b = split_trailer('⚖️ Kim wins\n{"ids":[1,2')  # cut off by max_tokens
    assert t is None and b == "⚖️ Kim wins"
    for plain in ("⚖️ Kim wins.", "line one\nline two", "set {a, b} is fine\nok"):
        assert split_trailer(plain) == (None, plain)
    t, b = split_trailer('A\n{"kind":"x"}')  # not trailer keys: left alone
    assert t is None and b == 'A\n{"kind":"x"}'
    # streaming: a half-written trailer never shows up
    assert visible_partial('Kim wins because\n{"id') == "Kim wins because"
    assert visible_partial("Kim wins because\n`") == "Kim wins because"
    assert visible_partial("Kim wins be") == "Kim wins be"
    h, body = parse_header('{"kind":"verdict","winner":"Kim"}\n⚖️ Kim wins\n{"ids":[1]}')
    assert h == {"kind": "verdict", "winner": "Kim"} and split_trailer(body)[1] == "⚖️ Kim wins"


async def _skip_path_run(db, reply, *, chunk=7, monotonic=None):
    from arbiter.pipeline import Pipeline, PipelineConfig, SummonRequest

    from .conftest import Clock
    from .fakes.llm import FakeLLM

    await db.watch_channel(CHAN_A, GUILD)
    await db.insert_messages(
        [
            msg("pineapple on pizza is great", author=1, name="Kim", t=NOW - 500, id=101),
            msg("pineapple is a crime, Al", author=2, name="Bob", t=NOW - 400, id=102),
            msg("fruit is fine on savoury food", author=1, name="Kim", t=NOW - 300, id=103),
        ]
    )
    await db.upsert_member(GUILD, 1, "kim", "Kim")
    await db.upsert_member(GUILD, 2, "bob", "Bob")
    arb = FakeLLM([reply], chunk=chunk)
    kw = {"monotonic": monotonic} if monotonic else {}
    p = Pipeline(db, PipelineConfig(), selector=FakeLLM(), arbiter=arb, clock=Clock(), **kw)
    rec = _Rec()
    r = await p.run(SummonRequest(GUILD, CHAN_A, 2, "Bob", "who's right?"), rec)
    return r, rec, arb


@pytest.mark.parametrize(
    "reply",
    [
        # new format: ids + aliases on the trailing line
        (
            '{"kind":"verdict","winner":"Kim"}\n⚖️ Kim wins — fruit is fine.\n'
            '{"ids":[1,3],"aliases":{"new":[{"alias":"Al","user":"u2","message_id":"2"}]}}'
        ),
        # old format: everything in the header (models vary; still accepted)
        (
            '{"kind":"verdict","winner":"Kim","ids":[1,3],'
            '"aliases":{"new":[{"alias":"Al","user":"u2","message_id":"2"}]}}\n'
            "⚖️ Kim wins — fruit is fine."
        ),
    ],
    ids=["trailer", "old-header"],
)
async def test_header_and_trailer_formats_give_the_same_result(db, reply):
    r, _, _ = await _skip_path_run(db, reply)
    assert r.kind == "verdict" and r.text == "⚖️ Kim wins — fruit is fine."
    assert r.selected_ids == [101, 103]  # based_ids from the trailer / header ids
    v = await db.last_verdict(CHAN_A)
    assert v.winner == "Kim" and v.message_ids == [101, 103]
    rows = await db.list_aliases(GUILD)
    assert [(r["alias"], r["user_id"]) for r in rows] == [("Al", 1)]  # u2 = Kim, either way


async def test_trailer_never_reaches_partials_or_the_answer(db):
    reply = (
        '{"kind":"verdict","winner":"Kim"}\n⚖️ Kim wins — '
        + "because reasons " * 30
        + '\n{"ids":[1,2,3],"aliases":{"confirm":[],"reject":[],"new":[],"abuse":[]}}'
    )
    ticks = iter(i * 0.2 for i in range(100_000))
    r, rec, _ = await _skip_path_run(db, reply, chunk=3, monotonic=lambda: next(ticks))
    assert rec.partials, "expected streamed partials"
    assert all("{" not in s and '"ids"' not in s for s in rec.partials)
    assert "{" not in r.text and r.text.startswith("⚖️ Kim wins")
    assert rec.statuses == ["🔍 Reading 3 messages…"]  # no redundant "Deliberating…"


async def test_partials_start_about_a_second_after_the_first_body_token(db):
    # Each monotonic() call advances 0.1 s; a long header delays the body.
    clock = {"t": 0.0}

    def mono():
        clock["t"] += 0.1
        return clock["t"]

    header = '{"kind":"verdict","winner":"Kim"' + " " * 200 + "}"
    reply = header + "\n⚖️ Kim wins — " + "because reasons " * 30 + '\n{"ids":[1]}'
    r, rec, _arb = await _skip_path_run(db, reply, chunk=5, monotonic=mono)
    assert r.kind == "verdict"
    assert rec.partials
    # first partial: shortly after the body began, never with header text
    assert rec.partials[0].startswith("⚖️ Kim wins")
    assert len(rec.partials[0]) < 60


# ---------------------------------------------------------------- cache-stable window (#10)
def test_window_since_snaps_up():
    from arbiter.pipeline import WINDOW_STEP_SECONDS, window_since

    now = NOW + 100  # 100 s past a 30-minute boundary
    s = window_since(now, 24)
    assert s % WINDOW_STEP_SECONDS == 0
    assert now - 24 * 3600 <= s < now - 24 * 3600 + WINDOW_STEP_SECONDS
    assert window_since(now + 1500, 24) == s  # same step: same start, same short ids
    assert window_since(now + 1800, 24) == s + WINDOW_STEP_SECONDS


def test_stable_trim_is_a_suffix_within_budget_and_stable():
    from arbiter.pipeline import message_tokens, trim_to_budget, trim_to_budget_stable

    base = 1_764_000_000 - 1_764_000_000 % 300  # a 5-minute boundary
    msgs = [msg("x" * 200, id=10 + i, t=base - 3600 + i * 20) for i in range(300)]

    def stable(n_new):
        newest_first = list(reversed(msgs[: 200 + n_new]))
        return trim_to_budget_stable(newest_first, 4000), trim_to_budget(newest_first, 4000)

    first, exact = stable(0)
    assert sum(message_tokens(m) for m in first) <= 4000
    assert [m.id for m in exact[-len(first) :]] == [m.id for m in first]  # suffix of exact
    assert first[0].created_at % 300 == 0 or first == exact
    # a few new messages later the window still starts at the same message
    for n in (1, 3, 5):
        again, _ = stable(n)
        assert again[0].id == first[0].id, n


async def test_short_ids_stay_stable_between_summons(db):
    """Two summons a few minutes apart: the selector prompt shares its whole message prefix."""
    import json

    from arbiter.pipeline import Pipeline, PipelineConfig, SummonRequest

    from .conftest import Clock
    from .fakes.llm import FakeLLM

    await db.watch_channel(CHAN_A, GUILD)
    clock = Clock()
    await db.insert_messages(
        [msg("y" * 300, id=1000 + i, t=NOW - 5000 + i * 20, author=1 + i % 3) for i in range(240)]
    )
    sel_reply = json.dumps({"intent": "question", "confidence": 0.9, "message_ids": ["1"]})
    sel = FakeLLM(default=sel_reply)
    arb = FakeLLM(default='{"kind":"answer","winner":null}\nok')
    p = Pipeline(
        db, PipelineConfig(max_context_tokens=12000), selector=sel, arbiter=arb, clock=clock
    )
    await p.run(SummonRequest(GUILD, CHAN_A, 1, "A", "what?"), _Rec())
    await db.insert_messages(
        [msg("z" * 300, id=2000 + i, t=NOW + 10 + i, author=2) for i in range(3)]
    )
    clock.advance(120)
    await p.run(SummonRequest(GUILD, CHAN_A, 2, "B", "and now?"), _Rec())
    a, b = (c["messages"][1]["content"] for c in sel.calls)
    lines_a = json.loads(a.split("\n")[1])["candidates"]
    lines_b = json.loads(b.split("\n")[1])["candidates"]
    assert lines_b[: len(lines_a)] == lines_a  # same ids, same lines: only new ones appended
    prefix = 0
    while prefix < min(len(a), len(b)) and a[prefix] == b[prefix]:
        prefix += 1
    assert prefix > 0.9 * len(a) - 300, (prefix, len(a))
    assert a.index('"candidates"') < a.index('"summon"')  # stable content first
    arb_user = arb.calls[0]["messages"][1]["content"]
    assert arb_user.index('"messages"') < arb_user.index('"request"')


# ---------------------------------------------------------------- startup gap-fill (#12 #13)
async def test_gap_fill_skips_rest_call_when_gateway_says_nothing_new(db):
    from arbiter.ingest import Ingestor, gap_fill

    from .conftest import BOT_ID

    await db.watch_channel(CHAN_A, GUILD)
    await db.insert_message(msg("old", id=100))
    await db.advance_high_water(CHAN_A, 100)
    calls = []

    async def fetch_after(cid, after):
        calls.append(after)
        return
        yield

    ing = Ingestor(db, bot_user_id=BOT_ID)
    assert await gap_fill(db, ing, CHAN_A, fetch_after, last_message_id=100) == 0
    assert await gap_fill(db, ing, CHAN_A, fetch_after, last_message_id=90) == 0
    assert calls == []
    await gap_fill(db, ing, CHAN_A, fetch_after, last_message_id=101)
    await gap_fill(db, ing, CHAN_A, fetch_after)  # unknown: fetch to be safe
    assert calls == [100, 100]


def test_import_page_delay_is_small():
    from arbiter.ingest import ImportConfig

    assert ImportConfig().page_delay <= 0.05


async def test_startup_sync_is_concurrent_bounded_and_uses_last_message_id(
    bot_factory, monkeypatch
):
    import asyncio
    from types import SimpleNamespace

    from arbiter import bot as bot_mod

    b = await bot_factory()
    channels = list(range(5000, 5012))
    for cid in channels:
        await b.db.watch_channel(cid, GUILD)
        await b.db.insert_message(msg("old", id=cid * 10, channel=cid))
        await b.db.advance_high_water(cid, cid * 10)
    idle = set(channels[:4])  # gateway: newest message == high-water mark
    monkeypatch.setattr(
        b,
        "get_channel",
        lambda cid: SimpleNamespace(
            id=cid, last_message_id=cid * 10 if cid in idle else cid * 10 + 1
        ),
    )
    state = {"now": 0, "max": 0}
    fetched = []

    async def fetch_after(cid, after):
        state["now"] += 1
        state["max"] = max(state["max"], state["now"])
        fetched.append(cid)
        await asyncio.sleep(0.02)
        state["now"] -= 1
        return
        yield

    b._fetch_after = fetch_after
    await b.startup_sync()
    assert sorted(fetched) == sorted(set(channels) - idle)  # idle ones: no REST call
    assert 1 < state["max"] <= bot_mod.SYNC_CONCURRENCY
    assert set(channels) <= b.ingestor.synced


# ---------------------------------------------------------------- review fixes (trailer)
_LEAK = __import__("re").compile(r'\{\s*"(?:ids|aliases)"')


def _trailer_variants():
    t = '{"ids":[1,2],"aliases":{"new":[{"alias":"Al","user":"u1","message_id":"2"}]}}'
    pretty = '{\n  "ids": [1, 2],\n  "aliases": {"new": []}\n}'
    bodies = ["⚖️ A wins.", "⚖️ A wins — line one.\nline two.", "Look:\n```\ncode {x}\n```"]
    for b in bodies:
        yield b, f"{b}\n{t}"  # own line at the end
        yield b, f"{b} {t}"  # end of a line, no newline before it
        yield b, f"{b}\n{t}\nThat is final."  # text after the trailer
        yield b, f"{t}\n{b}"  # trailer first
        yield b, f"{b}\n```json\n{t}\n```"  # fenced
        yield b, f"{b}\n{pretty}"  # pretty-printed
        yield b, f"{b}\n```\n{pretty}\n```\n"  # fenced + pretty


def test_trailer_never_leaks_into_final_or_partials():
    from arbiter.output import ANSWER, filter_output
    from arbiter.pipeline import split_trailer, visible_partial

    for _, full in _trailer_variants():
        for cut in range(1, len(full) + 1):  # every streaming prefix, incl. truncation
            prefix = full[:cut]
            shown = visible_partial(prefix)
            assert not _LEAK.search(shown), (full, cut, shown)
            final = split_trailer(prefix)[1]
            assert not _LEAK.search(final), (full, cut, final)
            assert not _LEAK.search(filter_output(final, ANSWER, final=True))
        trailer, _body = split_trailer(full)
        assert trailer is not None and trailer["ids"] == [1, 2], full


def test_trailer_mid_line_and_mid_body_keep_their_ids():
    from arbiter.pipeline import split_trailer

    assert split_trailer('A wins. {"ids":[1,2]}') == ({"ids": [1, 2]}, "A wins.")
    t, b = split_trailer('A wins.\n{"ids":[1,2]}\nThat is final.')
    assert t == {"ids": [1, 2]} and b == "A wins.\nThat is final."


def test_closing_code_fence_is_kept():
    from arbiter.pipeline import split_trailer

    body = "Look:\n```\ncode\n```"
    assert split_trailer(body + '\n{"ids":[1]}') == ({"ids": [1]}, body)
    assert split_trailer(body + '\n```json\n{"ids":[1]}\n```') == ({"ids": [1]}, body)
    assert split_trailer(body + "\n```\n" + '{"ids":[1]}') == ({"ids": [1]}, body)


def test_partials_hide_a_pretty_or_fenced_trailer_while_it_arrives():
    from arbiter.pipeline import visible_partial

    assert visible_partial("A wins.\n{\n") == "A wins."
    assert visible_partial('A wins.\n{\n  "id') == "A wins."
    assert visible_partial("A wins.\n```json\n") == "A wins."
    assert visible_partial('A wins.\n```json\n{"ids": [1') == "A wins."
    assert visible_partial('A wins. {"al') == "A wins."
    assert visible_partial("A wins. {it's fine}") == "A wins. {it's fine}"


async def test_truncated_trailer_keeps_body_without_retry(db):
    from .fakes.llm import Resp

    body = "⚖️ Kim wins — fruit is fine. Bob conceded at 14:02"
    reply = Resp('{"kind":"verdict","winner":"Kim"}\n' + body + '\n{"ids":[1,', "length")
    r, _, arb = await _skip_path_run(db, reply)
    assert len(arb.calls) == 1  # no double-budget retry
    assert r.kind == "verdict" and r.text == body  # complete body, not trimmed
    assert r.selected_ids == [101, 102, 103]  # ids lost: whole window is the basis


async def test_ids_trailer_only_requested_on_the_skip_path(db):
    import json

    from arbiter.pipeline import Pipeline, PipelineConfig, SummonRequest

    from .conftest import Clock
    from .fakes.llm import FakeLLM

    _, _, arb = await _skip_path_run(db, '{"kind":"answer","winner":null}\nok')
    assert '{"ids":[<short ids>]}' in arb.calls[0]["messages"][0]["content"]
    await db.insert_messages([msg(f"f{i}", id=900 + i, t=NOW - 200 + i) for i in range(150)])
    sel = FakeLLM([json.dumps({"intent": "verdict", "confidence": 0.9, "message_ids": ["1-3"]})])
    arb2 = FakeLLM(['{"kind":"verdict","winner":"Kim"}\n⚖️ Kim wins — reasons.'])
    p = Pipeline(db, PipelineConfig(), selector=sel, arbiter=arb2, clock=Clock())
    r = await p.run(SummonRequest(GUILD, CHAN_A, 2, "Bob", "who's right?"), _Rec())
    assert r.kind == "verdict" and r.selected_ids == [101, 102, 103]
    assert '"ids"' not in arb2.calls[0]["messages"][0]["content"]


async def test_editor_close_propagates_outer_cancellation():
    import asyncio

    p = _SlowProgress.make(delay=0.3)
    await p.status("🔍 Reading…")
    await asyncio.sleep(0.01)  # in flight
    final = asyncio.create_task(p.final("answer"))
    await asyncio.sleep(0.05)  # final is waiting for the in-flight edit
    final.cancel()
    with pytest.raises(asyncio.CancelledError):
        await final
    assert final.cancelled()
    await asyncio.sleep(0.3)
    assert p.sent == ["🔍 Reading…"]  # the cancelled final never edited
