"""Round 9 correctness sweep: regression tests, one block per bug (see the PR description)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from arbiter.ingest import Ingestor
from arbiter.limits import LimitConfig, Limiter

from .conftest import BOT_ID, CHAN_A, CHAN_B, GUILD, THREAD_A, fake_message, msg
from .fakes.llm import FakeLLM
from .test_bot import FakeChannel, FakeMessage, _empty, _msg, bot  # noqa: F401 - fixture
from .test_pipeline import Rec, make, req, seed_dispute, verdict_reply


async def _settle(b):
    for _ in range(5):
        await asyncio.gather(*list(b._tasks), return_exceptions=True)  # noqa: SLF001
        await asyncio.sleep(0)


class GatedLLM(FakeLLM):
    """FakeLLM whose streams wait for ``gate`` before producing anything."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.gate = asyncio.Event()
        self.started = asyncio.Event()

    async def stream(self, messages, **kw):
        self.started.set()
        await self.gate.wait()
        async for chunk in super().stream(messages, **kw):
            yield chunk


# ---------------------------------------------------------------- 1. re-watch revives threads
async def test_rewatch_reactivates_the_parents_threads(bot):  # noqa: F811
    from .conftest import fake_thread

    await bot.db.watch_channel(THREAD_A, GUILD, kind="thread", parent_id=CHAN_A)
    gone = THREAD_A + 1
    await bot.db.watch_channel(gone, GUILD, kind="thread", parent_id=CHAN_A)
    await bot.db.mark_gone(gone, "deleted")
    await bot.db.unwatch_channel(CHAN_A)
    assert not await bot.db.is_watched(THREAD_A)
    bot._fetch_after = lambda cid, after: _empty()  # noqa: SLF001
    assert await bot.watch(FakeChannel(CHAN_A), 1, notice_channel_id=CHAN_A)
    await _settle(bot)
    assert await bot.db.is_watched(THREAD_A)
    assert await bot.ingestor.channel_is_recorded(fake_thread(THREAD_A, CHAN_A))
    stored = await bot.ingestor.on_message(fake_message("back again", channel=fake_thread()))
    assert stored is not None and await bot.db.get_message(THREAD_A, stored.id) is not None
    assert not await bot.db.is_watched(gone)  # a deleted thread stays gone


async def test_thread_unwatched_on_its_own_stays_unwatched(bot):  # noqa: F811
    await bot.db.watch_channel(THREAD_A, GUILD, kind="thread", parent_id=CHAN_A)
    await bot.db.unwatch_channel(THREAD_A)  # parent still watched
    assert not await bot.watch(FakeChannel(CHAN_A), 1, notice_channel_id=CHAN_A)
    await _settle(bot)
    assert not await bot.db.is_watched(THREAD_A)


# ---------------------------------------------------------------- 2. one import notice
class EnumChannel(FakeChannel):
    """A channel whose archived-thread listing blocks until ``gate`` is set."""

    def __init__(self, cid, threads):
        super().__init__(cid)
        self.gate = asyncio.Event()
        self._threads = threads
        self.threads: list = []

    async def archived_threads(self, limit=None, private=False):
        await self.gate.wait()
        if not private:
            for t in self._threads:
                yield t


def _thread_obj(tid, parent):
    return SimpleNamespace(
        id=tid, parent_id=parent, archived=True, name=f"t{tid}", guild=SimpleNamespace(id=GUILD)
    )


async def _until(cond, tries=200):
    for _ in range(tries):
        if await cond():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition never became true")


@pytest.mark.parametrize("with_thread", [True, False])
async def test_import_notice_waits_for_thread_enumeration(bot, monkeypatch, with_thread):  # noqa: F811
    target = EnumChannel(CHAN_B, [_thread_obj(THREAD_A, CHAN_B)] if with_thread else [])
    monkeypatch.setattr(bot, "get_channel", lambda cid: target if cid == CHAN_B else None)
    pages = {CHAN_B: [_msg(5002, CHAN_B), _msg(5001, CHAN_B)], THREAD_A: [_msg(6001, THREAD_A)]}

    async def fetch_page(cid, before, limit):
        return [] if before else pages.get(cid, [])

    bot.importer.fetch_page = fetch_page
    await bot.db.watch_channel(CHAN_B, GUILD)
    enq = asyncio.create_task(bot._enqueue_imports(target, CHAN_B))  # noqa: SLF001

    async def root_job():
        return await bot.db.get_import_job(CHAN_B) is not None

    await _until(root_job)
    await bot.importer.run_once()  # the root channel finishes while threads are listed
    assert target.sent == []  # announced too early (and without the threads) before the fix
    target.gate.set()
    await enq
    await bot.importer.run_once()
    await bot.importer.run_once()
    expected = 3 if with_thread else 2
    assert target.sent == [f"📥 Imported {expected} messages back to 2025."]


# ---------------------------------------------------------------- 3. deletes vs. fetched pages
async def test_message_deleted_while_its_page_was_in_flight_is_not_stored(db):
    ing = Ingestor(db, bot_user_id=BOT_ID)
    page = [fake_message("delete me", id=4242), fake_message("keep", id=4243)]
    # The delete event arrives after the history page was fetched but before it is stored.
    await ing.on_raw_delete([4242])
    await ing.store_many(page)
    assert not await db.message_exists(4242)
    assert await db.message_exists(4243)


# ---------------------------------------------------------------- 4. malformed trailer ids
@pytest.mark.parametrize("ids", [3, 2.5, True, "1-2", {"a": 1}])
async def test_non_list_trailer_ids_do_not_crash_the_verdict(db, clock, ids):
    await seed_dispute(db)
    reply = json.dumps({"kind": "verdict", "winner": "Kim"}) + "\n⚖️ Kim wins — better."
    reply += "\n" + json.dumps({"ids": ids})
    p = make(db, clock, arbiter=FakeLLM([reply]))
    r = await p.run(req(), Rec())
    assert r.kind == "verdict" and r.text == "⚖️ Kim wins — better."
    assert r.selected_ids  # always based on at least the window


async def test_string_range_trailer_ids_are_expanded(db, clock):
    await seed_dispute(db)
    reply = json.dumps({"kind": "verdict", "winner": "Kim"}) + "\n⚖️ Kim wins — better."
    reply += "\n" + json.dumps({"ids": "1-3"})
    p = make(db, clock, arbiter=FakeLLM([reply]))
    r = await p.run(req(), Rec())
    assert sorted(r.selected_ids) == [101, 102, 103]


# ---------------------------------------------------------------- 5. appeal slot on cancellation
async def test_cancelled_appeal_releases_the_appeal(db, clock):
    arb = GatedLLM([verdict_reply(), verdict_reply(winner="Bob")])
    arb.gate.set()
    p = make(db, clock, arbiter=arb)
    await seed_dispute(db)
    assert (await p.run(req(), Rec())).kind == "verdict"
    arb.gate.clear()
    arb.started.clear()
    task = asyncio.create_task(p.appeal(GUILD, CHAN_A, 2, "Bob", "soggy", Rec()))
    await arb.started.wait()
    task.cancel()  # e.g. SIGTERM shutdown mid-appeal
    with pytest.raises(asyncio.CancelledError):
        await task
    last = await db.last_verdict(CHAN_A)
    assert await db.record_appeal(last.id, 2)  # the party can still appeal later


async def test_appeal_releases_on_unexpected_error(db, clock):
    arb = FakeLLM([verdict_reply(), RuntimeError("boom")])
    p = make(db, clock, arbiter=arb)
    await seed_dispute(db)
    await p.run(req(), Rec())
    with pytest.raises(RuntimeError):
        await p.appeal(GUILD, CHAN_A, 2, "Bob", "x", Rec())
    last = await db.last_verdict(CHAN_A)
    assert await db.record_appeal(last.id, 2)


# ---------------------------------------------------------------- 6. concurrent appeals
async def test_concurrent_appeals_give_one_final_ruling(db, clock):
    arb = GatedLLM(
        [
            verdict_reply(),
            verdict_reply(winner="Bob", text="⚖️ Final ruling: Bob wins."),
            verdict_reply(winner="Kim", text="⚖️ Final ruling: Kim wins."),
        ]
    )
    arb.gate.set()
    p = make(db, clock, arbiter=arb)
    await seed_dispute(db)
    await p.run(req(), Rec())
    arb.gate.clear()
    a = asyncio.create_task(p.appeal(GUILD, CHAN_A, 2, "Bob", "soggy", Rec()))
    b = asyncio.create_task(p.appeal(GUILD, CHAN_A, 1, "Kim", "tasty", Rec()))
    await asyncio.sleep(0.05)
    arb.gate.set()
    ra, rb = await asyncio.gather(a, b)
    kinds = sorted([ra.kind, rb.kind])
    assert kinds == ["info", "verdict"], (ra, rb)
    rows = await db.recent_verdicts(CHAN_A, 0)
    assert sum(1 for v in rows if v.kind == "appeal") == 1


async def test_appeal_targets_the_newest_verdict_not_an_older_appeal(db, clock):
    from arbiter.db import VerdictRecord

    arb = FakeLLM(
        [
            verdict_reply(),
            verdict_reply(winner="Bob", ids=(1, 2, 4)),
            verdict_reply(winner="Kim", text="⚖️ Final ruling: Kim wins."),
        ]
    )
    p = make(db, clock, arbiter=arb)
    await seed_dispute(db)
    v1 = await p.run(req(), Rec())
    clock.advance(1)
    await db.insert_messages([msg("soggy crust though", author=2, name="Bob", t=clock(), id=150)])
    clock.advance(1)
    v2 = await p.run(req(), Rec())
    assert v2.kind == "verdict"
    # An appeal of v1 that was being judged while v2 was made is written after v2.
    await db.insert_verdict(
        VerdictRecord(
            id=0,
            guild_id=GUILD,
            channel_id=CHAN_A,
            kind="appeal",
            message_ids=[101, 102],
            question="q",
            answer="⚖️ Final ruling: Bob wins.",
            winner="Bob",
            parties=[1, 2],
            snapshot=[],
            created_at=clock() + 1,
            appeal_of=v1.verdict_id,
            final=True,
        )
    )
    r = await p.appeal(GUILD, CHAN_A, 1, "Kim", "crust is fine", Rec())
    assert r.kind == "verdict", r.text  # v2 has not been appealed yet


# ---------------------------------------------------------------- 7. concurrent verdict summons
async def test_concurrent_summons_do_not_re_roll_the_verdict(db, clock):
    arb = GatedLLM(
        [
            verdict_reply(winner="Kim", text="⚖️ Kim wins — first."),
            verdict_reply(winner="Bob", text="⚖️ Bob wins — second."),
        ]
    )
    p = make(db, clock, arbiter=arb)
    await seed_dispute(db)
    a = asyncio.create_task(p.run(req(), Rec()))
    b = asyncio.create_task(p.run(req(), Rec()))
    await asyncio.sleep(0.05)
    arb.gate.set()
    ra, rb = await asyncio.gather(a, b)
    rows = [v for v in await db.recent_verdicts(CHAN_A, 0) if v.kind == "verdict"]
    assert len(rows) == 1, [v.answer for v in rows]
    assert sorted([ra.kind, rb.kind]) == ["cached", "verdict"]
    cached = ra if ra.kind == "cached" else rb
    assert cached.text.endswith("(already ruled)") and rows[0].answer in cached.text


# ---------------------------------------------------------------- 8. delivery failures
class BrokenReplyMessage(FakeMessage):
    async def reply(self, content, **kw):
        raise OSError("connection reset by peer")  # aiohttp network error, not HTTPException


async def test_network_error_on_delivery_releases_the_ticket(bot):  # noqa: F811
    from .test_bot import seed, verdict

    await seed(bot.db)
    bot.pipeline.arbiter.responses.append(verdict())
    m = BrokenReplyMessage(f"<@{BOT_ID}> who's right?")
    await bot.on_message(m)  # must not raise out of the event handler
    assert bot.limiter._inflight[GUILD] == 0  # noqa: SLF001
    assert await bot.db.usage_today(GUILD) == 0
    assert (GUILD, 2) not in bot.limiter._user_last  # noqa: SLF001 - cooldown handed back


# ---------------------------------------------------------------- 9. limiter on DB errors
async def test_limiter_db_error_does_not_leak_cooldown_or_inflight(db, monkeypatch):
    lim = Limiter(db, LimitConfig())

    async def busy(*a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(db, "get_guild_settings", busy)
    with pytest.raises(RuntimeError):
        await lim.acquire(GUILD, CHAN_A, 2)
    assert lim._inflight[GUILD] == 0  # noqa: SLF001
    assert lim._user_last == {} and lim._channel_last == {}  # noqa: SLF001


# ---------------------------------------------------------------- 10. CLI set-cap validation
@pytest.mark.parametrize("bad", ["0", "-5", "abc"])
def test_admin_set_cap_rejects_invalid_values(tmp_path, bad, capsys):
    from arbiter import admin

    path = str(tmp_path / "a.sqlite3")
    assert admin.main(["--db", path, "set-cap", str(GUILD), bad]) == 2
    assert "positive" in capsys.readouterr().out


# ---------------------------------------------------------------- 11. TRUSTED_BOT_IDS validation
def test_trusted_bot_ids_validated_at_startup(monkeypatch, tmp_path):
    from pydantic import ValidationError

    from arbiter.config import Settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    monkeypatch.setenv("TRUSTED_BOT_IDS", "123, abc")
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]
    monkeypatch.setenv("TRUSTED_BOT_IDS", " 123 , 456 ,")
    assert Settings().trusted_bot_id_set == {123, 456}  # type: ignore[call-arg]
    monkeypatch.setenv("TRUSTED_BOT_IDS", "1,\t2")
    assert Settings().trusted_bot_id_set == {1, 2}  # type: ignore[call-arg]


# ---------------------------------------------------------------- review of PR #19
async def test_thread_optout_survives_parent_rewatch(bot):  # noqa: F811
    await bot.db.watch_channel(THREAD_A, GUILD, kind="thread", parent_id=CHAN_A)
    await bot.db.unwatch_channel(THREAD_A)  # mods opt this thread out
    await bot.db.unwatch_channel(CHAN_A)  # later the whole channel
    bot._fetch_after = lambda cid, after: _empty()  # noqa: SLF001
    assert await bot.watch(FakeChannel(CHAN_A), 1, notice_channel_id=CHAN_A)
    await _settle(bot)
    assert not await bot.db.is_watched(THREAD_A), "opted-out thread revived"


async def test_rewatching_an_opted_out_thread_itself_still_works(bot):  # noqa: F811
    await bot.db.watch_channel(THREAD_A, GUILD, kind="thread", parent_id=CHAN_A)
    await bot.db.unwatch_channel(THREAD_A)
    assert await bot.db.watch_channel(THREAD_A, GUILD, kind="thread", parent_id=CHAN_A)
    await bot.db.unwatch_channel(CHAN_A)
    await bot.db.reactivate_threads(CHAN_A)
    assert await bot.db.is_watched(THREAD_A)  # opted back in, then went down with the parent


async def test_import_notice_posted_when_job_creation_fails(bot, monkeypatch):  # noqa: F811
    target = EnumChannel(CHAN_B, [])
    monkeypatch.setattr(bot, "get_channel", lambda cid: target if cid == CHAN_B else None)

    async def fetch_page(cid, before, limit):
        return [] if before else [_msg(5002, CHAN_B), _msg(5001, CHAN_B)]

    bot.importer.fetch_page = fetch_page
    await bot.db.watch_channel(CHAN_B, GUILD)

    async def boom(*a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(bot.db, "set_threads_synced_at", boom)
    enq = asyncio.create_task(bot._enqueue_imports(target, CHAN_B))  # noqa: SLF001

    async def root_job():
        return await bot.db.get_import_job(CHAN_B) is not None

    await _until(root_job)
    await bot.importer.run_once()  # root finishes during enumeration -> suppressed
    target.gate.set()
    await asyncio.gather(enq, return_exceptions=True)
    await bot.importer.run_once()
    assert target.sent == ["📥 Imported 2 messages back to 2025."]


async def test_unannounced_finished_import_is_announced_at_startup(bot, monkeypatch):  # noqa: F811
    target = FakeChannel(CHAN_B)
    monkeypatch.setattr(bot, "get_channel", lambda cid: target if cid == CHAN_B else None)
    await bot.db.watch_channel(CHAN_B, GUILD)
    # Restart while threads were being listed: the root finished, its notice was suppressed.
    await bot.db.upsert_import_job(
        CHAN_B, GUILD, CHAN_B, stop_before=None, notice_channel_id=CHAN_B
    )
    await bot.db.checkpoint_import(CHAN_B, 5001, 2, 1_764_000_000.0)
    await bot.db.finish_import(CHAN_B)
    bot._fetch_after = lambda cid, after: _empty()  # noqa: SLF001
    await bot.startup_sync()
    assert target.sent == ["📥 Imported 2 messages back to 2025."]
    await bot.startup_sync()  # announced once only
    assert len(target.sent) == 1


async def test_enqueue_cancelled_does_not_announce(bot, monkeypatch):  # noqa: F811
    target = EnumChannel(CHAN_B, [])
    monkeypatch.setattr(bot, "get_channel", lambda cid: target if cid == CHAN_B else None)

    async def fetch_page(cid, before, limit):
        return [] if before else [_msg(5001, CHAN_B)]

    bot.importer.fetch_page = fetch_page
    await bot.db.watch_channel(CHAN_B, GUILD)
    enq = asyncio.create_task(bot._enqueue_imports(target, CHAN_B))  # noqa: SLF001

    async def root_job():
        return await bot.db.get_import_job(CHAN_B) is not None

    await _until(root_job)
    await bot.importer.run_once()
    enq.cancel()  # shutdown mid-enumeration
    await asyncio.gather(enq, return_exceptions=True)
    assert target.sent == []
    assert CHAN_B in await bot.db.pending_notice_roots()  # left for the startup check


async def test_v6_migration_keeps_legacy_inactive_threads_unwatched(tmp_path, monkeypatch):
    from arbiter import db as dbmod
    from arbiter.db import MIGRATIONS, Database

    path = str(tmp_path / "arbiter.sqlite3")
    monkeypatch.setattr(dbmod, "MIGRATIONS", MIGRATIONS[:5])
    d = await Database.open(path)
    try:
        await d.conn.executemany(
            "INSERT INTO watched_channels(channel_id, guild_id, parent_id, kind, active, "
            "watched_at) VALUES (?, ?, ?, ?, ?, 0)",
            [(CHAN_A, GUILD, None, "channel", 1), (THREAD_A, GUILD, CHAN_A, "thread", 0)],
        )
        await d.conn.commit()
    finally:
        await d.close()
    monkeypatch.setattr(dbmod, "MIGRATIONS", MIGRATIONS)
    d = await Database.open(path)
    try:
        assert await d.schema_version() == len(MIGRATIONS)
        await d.reactivate_threads(CHAN_A)  # reason unknown for legacy rows: never revived
        assert not await d.is_watched(THREAD_A)
    finally:
        await d.close()
