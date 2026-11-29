"""Ingestion: record conversion, thread auto-watch, edits/deletes, import (resume, rate limits),
gap-fill and import completion notices."""

from __future__ import annotations

from types import SimpleNamespace

from arbiter.db import StoredMessage
from arbiter.ingest import (
    HistoryImporter,
    ImportConfig,
    Ingestor,
    content_from_edit_payload,
    explicit_mention,
    gap_fill,
    import_backoff,
    render_content,
    root_import_finished,
    strip_bot_mentions,
    to_record,
)
from arbiter.pipeline import import_notice

from .conftest import (
    BOT_ID,
    CHAN_A,
    CHAN_B,
    GUILD,
    NOW,
    THREAD_A,
    fake_author,
    fake_channel,
    fake_message,
    fake_thread,
)


def test_render_placeholders():
    att = [
        SimpleNamespace(filename="cat.PNG", content_type=None),
        SimpleNamespace(filename="notes.pdf", content_type="application/pdf"),
    ]
    assert render_content("look", att) == "look [image] [attachment]"
    assert render_content("", [], [object()]) == "[sticker]"
    assert render_content("", [], [], [object()]) == "[embed]"
    assert render_content("text", [], [], [object()]) == "text"  # link previews ignored


def test_to_record_skips_bots_and_self_but_allows_trusted():
    bot_msg = fake_message("hi", author=fake_author(5, bot=True))
    assert to_record(bot_msg, bot_user_id=BOT_ID) is None
    assert to_record(bot_msg, bot_user_id=BOT_ID, trusted_bot_ids=[5]) is not None
    own = fake_message("verdict", author=fake_author(BOT_ID, bot=True))
    assert to_record(own, bot_user_id=BOT_ID, trusted_bot_ids=[BOT_ID]) is None
    system = fake_message("pinned a message", mtype=6)
    assert to_record(system, bot_user_id=BOT_ID) is None


def test_to_record_fields_and_summon_flag():
    m = fake_message(f"<@{BOT_ID}> who's right?", author=fake_author(3, "Kim"), reply_to=77)
    r = to_record(m, bot_user_id=BOT_ID)
    assert r.author_name == "Kim" and r.reply_to_id == 77 and r.is_summon
    assert r.created_at == NOW
    assert not to_record(fake_message("plain"), bot_user_id=BOT_ID).is_summon


def test_explicit_mention_rules():
    assert explicit_mention(f"hey <@{BOT_ID}>", BOT_ID)
    assert explicit_mention(f"hey <@!{BOT_ID}>", BOT_ID)
    assert explicit_mention("hey <@&42>", BOT_ID, [42])
    assert not explicit_mention("hey @Arbiter", BOT_ID)
    assert not explicit_mention("<@123>", BOT_ID)
    assert strip_bot_mentions(f"<@{BOT_ID}>  who  wins", BOT_ID) == "who wins"


def test_edit_payload():
    assert content_from_edit_payload({"embeds": []}) is None
    assert content_from_edit_payload({"content": "new", "attachments": []}) == "new"


async def test_on_message_only_for_watched(db):
    ing = Ingestor(db, bot_user_id=BOT_ID)
    m = fake_message("hello", channel=fake_channel(CHAN_B))
    assert await ing.on_message(m) is None
    await db.watch_channel(CHAN_B, GUILD)
    assert await ing.on_message(fake_message("hello", channel=fake_channel(CHAN_B)))
    assert await db.count_messages(CHAN_B) == 1


async def test_thread_auto_watch_and_isolation(db):
    ing = Ingestor(db, bot_user_id=BOT_ID)
    await db.watch_channel(CHAN_A, GUILD)
    rec = await ing.on_message(fake_message("in thread", channel=fake_thread()))
    assert rec is not None and rec.channel_id == THREAD_A
    w = await db.get_watched(THREAD_A)
    assert w.active and w.parent_id == CHAN_A and w.kind == "thread"
    assert await db.count_messages(CHAN_A) == 0  # not merged into the parent
    # thread under an unwatched parent is ignored
    other = fake_thread(tid=55, parent=CHAN_B)
    assert await ing.on_message(fake_message("x", channel=other)) is None


async def test_edits_and_deletes_are_mirrored(db):
    ing = Ingestor(db, bot_user_id=BOT_ID)
    await db.watch_channel(CHAN_A, GUILD)
    rec = await ing.on_message(fake_message("original"))
    assert await ing.on_raw_edit(rec.id, {"content": "edited"})
    assert (await db.get_message(CHAN_A, rec.id)).content == "edited"
    assert not await ing.on_raw_edit(rec.id, {"embeds": [{}]})  # embed-only update ignored
    assert await ing.on_raw_delete([rec.id]) == 1
    assert await db.get_message(CHAN_A, rec.id) is None


async def test_heuristic_alias_learning_on_reply(db):
    ing = Ingestor(db, bot_user_id=BOT_ID)
    await db.watch_channel(CHAN_A, GUILD)
    alice = fake_author(1, "Alice")
    first = await ing.on_message(fake_message("pineapple is great", author=alice))
    await ing.on_message(
        fake_message("Al, you're wrong", author=fake_author(2, "Bob"), reply_to=first.id)
    )
    rows = await db.list_aliases(GUILD, ["candidate"])
    assert [(r["alias"], r["user_id"]) for r in rows] == [("Al", 1)]


async def test_heuristic_alias_learning_without_reply(db):
    ing = Ingestor(db, bot_user_id=BOT_ID)
    await db.watch_channel(CHAN_A, GUILD)
    alice, bob = fake_author(1, "Alice"), fake_author(2, "Bob")
    await ing.on_message(fake_message("pineapple is great", author=alice))
    await ing.on_message(fake_message("Al, pineapple is a crime", author=bob))
    rows = await db.list_aliases(GUILD, ["candidate"])
    assert [(r["alias"], r["user_id"]) for r in rows] == [("Al", 1)]


async def test_no_alias_from_single_author_conversation(db):
    ing = Ingestor(db, bot_user_id=BOT_ID)
    await db.watch_channel(CHAN_A, GUILD)
    me = fake_author(1, "Testbot")
    first = await ing.on_message(fake_message("Alice: Python is best", author=me))
    await ing.on_message(fake_message("Al, you're wrong", author=me, reply_to=first.id))
    await ing.on_message(fake_message("Al, you're wrong", author=me))
    assert await db.list_aliases(GUILD, ["candidate"]) == []


# ---------------------------------------------------------------- history import
class FakeHistory:
    """Channel history newest-first with optional rate-limit failures."""

    def __init__(self, n: int, channel=CHAN_A, fail_every: int = 0):
        # fail_every: raise a generic HTTP-ish error every N calls (discord.py handles 429s
        # itself; anything that does reach us is an error the importer must isolate).
        self.msgs = [
            fake_message(f"m{i}", id=1000 + i, channel=fake_channel(channel), t=NOW - (n - i) * 60)
            for i in range(n)
        ]
        self.calls: list[int | None] = []
        self.fail_every = fail_every
        self._n = 0

    async def fetch_page(self, channel_id, before_id, limit):
        self._n += 1
        if self.fail_every and self._n % self.fail_every == 0:
            raise RuntimeError("503 Service Unavailable")
        self.calls.append(before_id)
        older = [m for m in self.msgs if before_id is None or m.id < before_id]
        return list(reversed(older))[:limit]


async def _no_sleep(_s):
    return None


async def test_import_newest_first_with_checkpoints_and_resume(db):
    await db.watch_channel(CHAN_A, GUILD)
    await db.upsert_import_job(CHAN_A, GUILD, CHAN_A, stop_before=None, notice_channel_id=None)
    hist = FakeHistory(250)
    ing = Ingestor(db, bot_user_id=BOT_ID)
    imp = HistoryImporter(
        db, ing, hist.fetch_page, cfg=ImportConfig(page_size=100, pages_per_turn=1), sleep=_no_sleep
    )
    assert await imp.run_once() == 1
    # first page is the newest 100 messages -> recent context usable immediately
    newest = await db.get_window(CHAN_A, 0)
    assert newest[0].id == 1249 and len(newest) == 100
    job = await db.get_import_job(CHAN_A)
    assert job.before_id == 1150 and job.imported == 100

    # "restart": a fresh importer resumes from the checkpoint
    imp2 = HistoryImporter(
        db,
        ing,
        hist.fetch_page,
        cfg=ImportConfig(page_size=100, pages_per_turn=10),
        sleep=_no_sleep,
    )
    assert await imp2.run_once() == 0
    assert hist.calls[1] == 1150  # resumed, didn't restart from the top
    assert await db.count_messages(CHAN_A) == 250
    job = await db.get_import_job(CHAN_A)
    assert job.status == "done" and job.imported == 250


async def test_import_paces_requests(db):
    await db.watch_channel(CHAN_A, GUILD)
    await db.upsert_import_job(CHAN_A, GUILD, CHAN_A, stop_before=None, notice_channel_id=None)
    slept: list[float] = []

    async def sleep(s):
        slept.append(s)

    imp = HistoryImporter(
        db,
        Ingestor(db, bot_user_id=BOT_ID),
        FakeHistory(300).fetch_page,
        cfg=ImportConfig(page_size=100, pages_per_turn=10, page_delay=0.3),
        sleep=sleep,
    )
    await imp.run_once()
    assert await db.count_messages(CHAN_A) == 300
    assert slept == [0.3, 0.3, 0.3]  # paced between pages


async def test_import_error_is_isolated_and_backed_off(db, clock):
    for ch in (CHAN_A, CHAN_B):
        await db.watch_channel(ch, GUILD)
        await db.upsert_import_job(ch, GUILD, ch, stop_before=None, notice_channel_id=None)
    good = FakeHistory(150, CHAN_B)
    good.msgs = [
        fake_message(f"b{i}", id=5000 + i, channel=fake_channel(CHAN_B), t=NOW - i)
        for i in range(150)
    ]
    calls = {"a": 0}

    async def fetch(cid, before, limit):
        if cid == CHAN_A:
            calls["a"] += 1
            raise RuntimeError("boom")
        return await good.fetch_page(cid, before, limit)

    cfg = ImportConfig(page_size=100, pages_per_turn=5, base_backoff=30)
    imp = HistoryImporter(
        db, Ingestor(db, bot_user_id=BOT_ID), fetch, cfg=cfg, sleep=_no_sleep, clock=clock
    )
    await imp.run_once()
    assert await db.count_messages(CHAN_B) == 150  # the healthy channel still imported
    job = await db.get_import_job(CHAN_A)
    assert job.failures == 1 and job.next_attempt_at == clock() + 30
    assert imp.next_attempt_at == clock() + 30
    await imp.run_once()  # still backing off: not retried
    assert calls["a"] == 1
    clock.advance(31)
    await imp.run_once()
    job = await db.get_import_job(CHAN_A)
    assert calls["a"] == 2 and job.failures == 2 and job.next_attempt_at == clock() + 60
    assert import_backoff(20, cfg) == cfg.max_backoff


async def test_import_without_access_is_skipped_and_root_completes(db):
    await db.watch_channel(CHAN_A, GUILD)
    await db.watch_channel(THREAD_A, GUILD, kind="thread", parent_id=CHAN_A)
    await db.upsert_import_job(CHAN_A, GUILD, CHAN_A, stop_before=None, notice_channel_id=7)
    await db.upsert_import_job(THREAD_A, GUILD, CHAN_A, stop_before=None, notice_channel_id=7)
    hist = FakeHistory(30)

    async def fetch(cid, before, limit):
        if cid == THREAD_A:
            raise PermissionError(cid)
        return await hist.fetch_page(cid, before, limit)

    done_jobs = []

    async def on_finished(job):
        done_jobs.append(job.channel_id)

    imp = HistoryImporter(
        db, Ingestor(db, bot_user_id=BOT_ID), fetch, sleep=_no_sleep, on_finished=on_finished
    )
    await imp.run_once()
    assert (await db.get_import_job(THREAD_A)).status == "skipped"  # persisted
    done, total, _ = await root_import_finished(db, CHAN_A)
    assert done and total == 30
    # A re-/watch retries a skipped job
    job = await db.upsert_import_job(
        THREAD_A, GUILD, CHAN_A, stop_before=None, notice_channel_id=None
    )
    assert job.status == "pending"


async def test_import_counts_only_stored_messages(db):
    await db.watch_channel(CHAN_A, GUILD)
    await db.upsert_import_job(CHAN_A, GUILD, CHAN_A, stop_before=None, notice_channel_id=None)
    hist = FakeHistory(10)
    for m in hist.msgs[:4]:
        m.author = fake_author(77, bot=True)  # bot messages aren't stored
    imp = HistoryImporter(db, Ingestor(db, bot_user_id=BOT_ID), hist.fetch_page, sleep=_no_sleep)
    await imp.run_once()
    assert (await db.get_import_job(CHAN_A)).imported == 6


async def test_wake_during_pass_is_not_lost(db):
    import asyncio

    imp = HistoryImporter(db, Ingestor(db, bot_user_id=BOT_ID), FakeHistory(0).fetch_page)
    passes = {"n": 0}

    async def run_once_that_gets_woken():
        passes["n"] += 1
        if passes["n"] == 1:
            imp.wake()  # e.g. a /watch arriving mid-pass
        await asyncio.sleep(0)
        return 0

    imp.run_once = run_once_that_gets_woken  # type: ignore[method-assign]
    imp.cfg.idle_wait = 30
    task = asyncio.create_task(imp.run_forever())
    await asyncio.sleep(0.05)
    # the wake during pass 1 triggered pass 2 instead of being cleared afterwards
    assert passes["n"] == 2
    task.cancel()


async def test_import_stop_before_for_partial_imports(db):
    await db.watch_channel(CHAN_A, GUILD)
    await db.upsert_import_job(
        CHAN_A, GUILD, CHAN_A, stop_before=NOW - 120 * 60, notice_channel_id=None
    )
    hist = FakeHistory(500)
    imp = HistoryImporter(
        db,
        Ingestor(db, bot_user_id=BOT_ID),
        hist.fetch_page,
        cfg=ImportConfig(page_size=50, pages_per_turn=20),
        sleep=_no_sleep,
    )
    await imp.run_once()
    assert (await db.get_import_job(CHAN_A)).status == "done"
    assert await db.count_messages(CHAN_A) < 200


async def test_import_skips_unwatched_and_round_robins(db):
    for ch in (CHAN_A, CHAN_B):
        await db.watch_channel(ch, GUILD)
        await db.upsert_import_job(ch, GUILD, CHAN_A, stop_before=None, notice_channel_id=None)
    hists = {CHAN_A: FakeHistory(300, CHAN_A), CHAN_B: FakeHistory(300, CHAN_B)}
    hists[CHAN_B].msgs = [
        fake_message(f"b{i}", id=5000 + i, channel=fake_channel(CHAN_B), t=NOW - i)
        for i in range(300)
    ]

    async def fetch(cid, before, limit):
        return await hists[cid].fetch_page(cid, before, limit)

    finished = []

    async def on_finished(job):
        finished.append(job.channel_id)

    imp = HistoryImporter(
        db,
        Ingestor(db, bot_user_id=BOT_ID),
        fetch,
        cfg=ImportConfig(page_size=100, pages_per_turn=1),
        sleep=_no_sleep,
        on_finished=on_finished,
    )
    await imp.run_once()
    assert await db.count_messages(CHAN_A) == 100 and await db.count_messages(CHAN_B) == 100
    await db.unwatch_channel(CHAN_B)
    while await imp.run_once():
        pass
    assert await db.count_messages(CHAN_B) == 100  # paused while unwatched
    assert finished == [CHAN_A]


async def test_import_notice_when_root_done(db):
    await db.upsert_import_job(CHAN_A, GUILD, CHAN_A, stop_before=None, notice_channel_id=None)
    await db.upsert_import_job(THREAD_A, GUILD, CHAN_A, stop_before=None, notice_channel_id=None)
    await db.checkpoint_import(CHAN_A, 1, 411_000, 1_456_000_000)  # 2016
    await db.checkpoint_import(THREAD_A, 1, 1_200, 1_600_000_000)
    await db.finish_import(CHAN_A)
    done, *_ = await root_import_finished(db, CHAN_A)
    assert not done
    await db.finish_import(THREAD_A)
    done, total, oldest = await root_import_finished(db, CHAN_A)
    from zoneinfo import ZoneInfo

    assert done and import_notice(total, oldest, ZoneInfo("UTC")) == (
        "📥 Imported 412k messages back to 2016."
    )


async def test_gap_fill_fetches_after_high_water(db):
    await db.watch_channel(CHAN_A, GUILD)
    ing = Ingestor(db, bot_user_id=BOT_ID)
    await ing.store_many([fake_message("old", id=100)])
    await db.advance_high_water(CHAN_A, 100)
    seen_after = []

    async def fetch_after(cid, after):
        seen_after.append(after)
        for i in range(101, 351):
            yield fake_message(f"new {i}", id=i)

    assert await gap_fill(db, ing, CHAN_A, fetch_after) == 250
    assert seen_after == [100]
    assert await db.count_messages(CHAN_A) == 251
    assert await db.get_high_water(CHAN_A) == 350


async def test_gap_fill_race_live_message_before_gap_fill(db):
    """A live message stored before the startup gap-fill must not hide the offline gap."""
    await db.watch_channel(CHAN_A, GUILD)
    ing = Ingestor(db, bot_user_id=BOT_ID)
    await ing.store_many([fake_message("before shutdown", id=100)])
    await db.advance_high_water(CHAN_A, 100)
    # restart: new session, channel not yet in sync; a live message arrives first
    ing.synced.clear()
    await ing.on_message(fake_message("live after restart", id=500))
    assert await db.get_high_water(CHAN_A) == 100  # not advanced by unsynced live traffic

    async def fetch_after(cid, after):
        for i in range(after + 1, 501):  # messages sent while offline (+ the live one)
            if i % 100 == 0 or i == 500:
                yield fake_message(f"missed {i}", id=i)

    await gap_fill(db, ing, CHAN_A, fetch_after)
    assert {m.content for m in await db.get_window(CHAN_A, 0)} >= {
        "missed 200",
        "missed 300",
        "missed 400",
    }
    ing.synced.add(CHAN_A)
    await ing.on_message(fake_message("now in sync", id=600))
    assert await db.get_high_water(CHAN_A) == 600


async def test_first_import_page_sets_high_water(db):
    await db.watch_channel(CHAN_A, GUILD)
    await db.upsert_import_job(CHAN_A, GUILD, CHAN_A, stop_before=None, notice_channel_id=None)
    hist = FakeHistory(150)
    imp = HistoryImporter(
        db,
        Ingestor(db, bot_user_id=BOT_ID),
        hist.fetch_page,
        cfg=ImportConfig(page_size=100, pages_per_turn=1),
        sleep=_no_sleep,
    )
    await imp.run_once()
    assert await db.get_high_water(CHAN_A) == 1149
    await imp.run_once()  # older pages don't move it
    assert await db.get_high_water(CHAN_A) == 1149


async def test_gap_fill_noop_without_messages(db):
    async def fetch_after(cid, after):  # pragma: no cover - must not be called
        raise AssertionError
        yield

    # no high-water mark yet (nothing imported): the import job owns this channel
    assert await gap_fill(db, Ingestor(db, bot_user_id=BOT_ID), CHAN_A, fetch_after) == 0


def test_storedmessage_is_hashable():
    assert hash(StoredMessage(1, 2, 3, 4, "n", "c", 0.0))
