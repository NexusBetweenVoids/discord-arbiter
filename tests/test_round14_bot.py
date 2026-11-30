"""Round 14: Discord-layer behaviour that had no test — error paths of a summon, history
fetching against Discord errors, thread/member events, background-loop supervision, command
sync bookkeeping, and the entry point's exit codes."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import discord
import pytest

from arbiter import __main__ as entry
from arbiter import backup, maintenance
from arbiter import messages as msg
from arbiter.bot import META_COMMANDS_HASH, ArbiterBot, supervise
from arbiter.config import Settings
from arbiter.db import Database
from arbiter.ingest import ChannelGoneError

from .conftest import BOT_ID, CHAN_A, CHAN_B, GUILD, THREAD_A
from .conftest import msg as stored
from .test_bot import FakeChannel, FakeInteraction, FakeMessage, bot, seed, verdict  # noqa: F401


def http_error(cls=discord.HTTPException, status=500):
    return cls(SimpleNamespace(status=status, reason="x"), "boom")


# ======================================================================== summon error paths
async def test_crashing_pipeline_answers_one_line_and_refunds(bot, caplog):  # noqa: F811
    await seed(bot.db)

    async def boom(req, progress):
        raise RuntimeError("bug")

    bot.pipeline.run = boom
    caplog.set_level(logging.ERROR)
    m = FakeMessage(f"<@{BOT_ID}> who's right?")
    await bot.on_message(m)
    assert m.log[-1][1] == msg.INTERNAL_ERROR
    assert await bot.db.usage_today(GUILD) == 0  # a failure costs no quota …
    bot.pipeline.arbiter.responses.append(verdict())
    del bot.pipeline.run  # back to the real method
    again = FakeMessage(f"<@{BOT_ID}> who's right?")
    await bot.on_message(again)  # … and hands the cooldown back: retry works at once
    assert again.log[-1][1].startswith("⚖️ Kim wins")


async def test_discord_error_inside_pipeline_is_a_one_line_discord_error(bot):  # noqa: F811
    await seed(bot.db)

    async def boom(req, progress):
        raise http_error(status=503)

    bot.pipeline.run = boom
    m = FakeMessage(f"<@{BOT_ID}> who's right?")
    await bot.on_message(m)
    assert m.log[-1][1] == msg.DISCORD_ERROR


async def test_crashing_appeal_answers_one_line(bot):  # noqa: F811
    async def boom(*a, **k):
        raise RuntimeError("bug")

    bot.pipeline.appeal = boom
    it = FakeInteraction()
    await bot.run_interaction_appeal(it, "I was right", None)
    # Only the appellant sees the error line.
    assert f"send_message({msg.INTERNAL_ERROR!r}, ephemeral=True)" in it.timeline


# ======================================================================== history fetching
class HistoryChannel:
    def __init__(self, cid=CHAN_B, *, raises=None, msgs=()):
        self.id = cid
        self.raises = raises
        self.msgs = list(msgs)
        self.calls = []

    def history(self, **kw):
        self.calls.append(kw)
        raises, msgs = self.raises, self.msgs

        async def gen():
            for m in msgs:
                yield m
            if raises is not None:
                raise raises

        return gen()


async def drain(agen):
    return [m async for m in agen]


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (http_error(discord.NotFound, 404), ChannelGoneError),
        (http_error(discord.Forbidden, 403), PermissionError),
    ],
)
async def test_unresolvable_channel_maps_to_gone_or_no_access(bot, exc, expected):  # noqa: F811
    async def fetch(cid):
        raise exc

    bot.fetch_channel = fetch
    with pytest.raises(expected):
        await bot._resolve_channel(CHAN_B)
    with pytest.raises(expected):
        await bot._fetch_page(CHAN_B, None, 10)
    with pytest.raises(expected):
        await drain(bot._fetch_after(CHAN_B, 1))


async def test_fetch_after_maps_mid_stream_errors(bot, monkeypatch):  # noqa: F811
    gone = HistoryChannel(raises=http_error(discord.NotFound, 404), msgs=["a"])
    monkeypatch.setattr(ArbiterBot, "get_channel", lambda s, cid: gone)
    got = []
    with pytest.raises(ChannelGoneError):
        async for m in bot._fetch_after(CHAN_B, 5):
            got.append(m)
    assert got == ["a"]  # messages before the error were still handed out
    assert gone.calls[0]["oldest_first"] is True and gone.calls[0]["after"].id == 5

    hidden = HistoryChannel(raises=http_error(discord.Forbidden, 403))
    monkeypatch.setattr(ArbiterBot, "get_channel", lambda s, cid: hidden)
    with pytest.raises(PermissionError) as exc:
        await drain(bot._fetch_after(CHAN_B, 5))
    assert not isinstance(exc.value, ChannelGoneError)


async def test_fetch_page_maps_errors_and_passes_the_cursor(bot, monkeypatch):  # noqa: F811
    ch = HistoryChannel(msgs=["m1", "m2"])
    monkeypatch.setattr(ArbiterBot, "get_channel", lambda s, cid: ch)
    assert await bot._fetch_page(CHAN_B, 77, 2) == ["m1", "m2"]
    assert ch.calls[-1]["limit"] == 2 and ch.calls[-1]["before"].id == 77
    assert await bot._fetch_page(CHAN_B, None, 2) == ["m1", "m2"]
    assert ch.calls[-1]["before"] is None
    for exc in (http_error(discord.NotFound, 404), http_error(discord.Forbidden, 403)):
        ch.raises = exc
        with pytest.raises(PermissionError):
            await bot._fetch_page(CHAN_B, None, 2)


async def test_channel_without_history_yields_nothing(bot, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ArbiterBot, "get_channel", lambda s, cid: SimpleNamespace(id=cid))
    assert await bot._fetch_page(CHAN_B, None, 10) == []
    assert await drain(bot._fetch_after(CHAN_B, 1)) == []


async def test_unexpected_gap_fill_error_leaves_the_channel_unsynced(bot, monkeypatch):  # noqa: F811
    await bot.db.watch_channel(CHAN_B, GUILD)
    await bot.db.advance_high_water(CHAN_B, 1)
    ch = HistoryChannel(raises=RuntimeError("network"))
    monkeypatch.setattr(ArbiterBot, "get_channel", lambda s, cid: ch)
    assert await bot.sync_channel(CHAN_B) == 0
    # Not marked in sync: live messages must not move the high-water mark past the gap.
    assert CHAN_B not in bot.ingestor.synced
    assert (await bot.db.get_watched(CHAN_B)).gone is None  # still watched, retried later


async def test_archived_or_forum_channels_skip_gap_fill(bot):  # noqa: F811
    async def never(*a, **k):
        raise AssertionError("no fetch for archived threads / forums")

    bot._fetch_after = never
    assert await bot.sync_channel(THREAD_A, archived=True) == 0
    assert await bot.sync_channel(CHAN_B, kind="forum") == 0
    assert {THREAD_A, CHAN_B} <= bot.ingestor.synced


# ======================================================================== thread discovery
def thread(tid, *, archived=False, parent=CHAN_A, ts=None):
    return SimpleNamespace(
        id=tid,
        guild=SimpleNamespace(id=GUILD),
        parent_id=parent,
        archived=archived,
        name=f"t{tid}",
        archive_timestamp=ts,
    )


class Parent:
    def __init__(self, active=(), archived=(), private_error=None):
        self.id = CHAN_A
        self.threads = list(active)
        self._archived = list(archived)
        self.private_error = private_error
        self.listed = []

    def archived_threads(self, limit=None, private=False):
        items, err, listed = self._archived, self.private_error, self.listed

        async def gen():
            if private and err is not None:
                raise err
            for t in items:
                listed.append(t.id)
                yield t

        return gen()


async def test_discover_threads_stops_listing_at_the_last_sync(bot):  # noqa: F811
    now = datetime.now(UTC)
    await bot.db.set_threads_synced_at(CHAN_A, now.timestamp())
    old = now - timedelta(days=3)
    parent = Parent(
        archived=[
            thread(1, archived=True, ts=now),
            thread(2, archived=True, ts=old),  # older than last sync - 1 day: stop here
            thread(3, archived=True, ts=old),
        ],
        private_error=http_error(discord.Forbidden, 403),  # no private-thread access: fine
    )
    assert await bot.discover_threads(parent) == 2
    assert parent.listed == [1, 2]
    assert await bot.db.get_watched(3) is None
    assert (await bot.db.get_watched(1)).archived


async def test_discover_threads_refreshes_known_archive_flags(bot):  # noqa: F811
    await bot.db.watch_channel(THREAD_A, GUILD, kind="thread", parent_id=CHAN_A, archived=False)
    parent = Parent(active=[], archived=[thread(THREAD_A, archived=True)])
    assert await bot.discover_threads(parent) == 0
    assert (await bot.db.get_watched(THREAD_A)).archived


async def test_thread_discovery_failure_does_not_stop_startup_sync(bot, monkeypatch, caplog):  # noqa: F811
    async def broken(parent):
        raise RuntimeError("listing failed")

    bot.discover_threads = broken
    monkeypatch.setattr(ArbiterBot, "get_channel", lambda s, cid: SimpleNamespace(id=cid))
    synced = []

    async def sync(cid, **kw):
        synced.append(cid)
        return 0

    bot.sync_channel = sync
    caplog.set_level(logging.ERROR)
    await bot.startup_sync()
    assert synced == [CHAN_A]
    assert any("thread discovery failed" in r.getMessage() for r in caplog.records)


# ======================================================================== gateway events
async def test_thread_events(bot):  # noqa: F811
    t = thread(THREAD_A)
    await bot.on_thread_join(t)  # added to a private thread under a watched parent
    assert (await bot.db.get_watched(THREAD_A)).kind == "thread"
    other = thread(4242, parent=CHAN_B)  # parent not watched
    await bot.on_thread_create(other)
    assert await bot.db.get_watched(4242) is None

    payload = SimpleNamespace(thread_id=THREAD_A, data={}, thread=t)
    await bot.on_raw_thread_update(payload)  # not an archive change
    assert not (await bot.db.get_watched(THREAD_A)).archived


async def test_archive_state_changes(bot):  # noqa: F811
    spawned = []
    bot.spawn = lambda coro, name: (spawned.append(name), coro.close())
    t = thread(THREAD_A, archived=False)
    # Unknown thread unarchived under a watched parent: watched now.
    await bot.apply_thread_archive_state(THREAD_A, False, t)
    assert await bot.db.get_watched(THREAD_A) is not None
    # Unknown thread archived, or no thread object: ignored.
    await bot.apply_thread_archive_state(777, True, thread(777))
    await bot.apply_thread_archive_state(778, False, None)
    assert await bot.db.get_watched(777) is None and await bot.db.get_watched(778) is None
    spawned.clear()
    await bot.apply_thread_archive_state(THREAD_A, False)  # unchanged: nothing to do
    assert spawned == []
    await bot.apply_thread_archive_state(THREAD_A, True)
    assert (await bot.db.get_watched(THREAD_A)).archived and spawned == []
    await bot.apply_thread_archive_state(THREAD_A, False)  # reopened: catch up on it
    assert spawned == [f"unarchive-{THREAD_A}"]


async def test_member_rename_is_recorded_only_on_change(bot):  # noqa: F811
    writes = []
    orig = bot.db.upsert_member

    async def spy(*a):
        writes.append(a)
        await orig(*a)

    bot.db.upsert_member = spy
    g = SimpleNamespace(id=GUILD)
    before = SimpleNamespace(id=5, name="kim", display_name="Kim", guild=g)
    await bot.on_member_update(before, SimpleNamespace(**vars(before)))
    assert writes == []
    after = SimpleNamespace(id=5, name="kim", display_name="Kimberly", guild=g)
    await bot.on_member_update(before, after)
    assert writes == [(GUILD, 5, "kim", "Kimberly")]
    assert (await bot.db.get_members(GUILD, [5]))[5] == ("kim", "Kimberly")


async def test_raw_edit_and_delete_events_are_mirrored(bot):  # noqa: F811
    a, b, c = (stored(t, id=i) for t, i in (("one", 501), ("two", 502), ("three", 503)))
    await bot.db.insert_messages([a, b, c])
    await bot.on_raw_message_edit(SimpleNamespace(message_id=501, data={"content": "ONE"}))
    assert (await bot.db.get_message(CHAN_A, 501)).content == "ONE"
    await bot.on_raw_message_delete(SimpleNamespace(message_id=502))
    await bot.on_raw_bulk_message_delete(SimpleNamespace(message_ids={501, 503}))
    assert await bot.db.count_messages(CHAN_A) == 0


async def test_message_without_guild_or_before_login_is_ignored(bot, monkeypatch):  # noqa: F811
    dm = FakeMessage(f"<@{BOT_ID}> hi")
    dm.guild = None
    await bot.on_message(dm)
    assert dm.log == [] and await bot.db.count_messages(CHAN_A) == 0
    monkeypatch.setattr(ArbiterBot, "user", property(lambda s: None))
    m = FakeMessage(f"<@{BOT_ID}> hi")
    await bot.on_message(m)
    assert m.log == [] and await bot.db.count_messages(CHAN_A) == 0


def test_bot_role_ids(bot, monkeypatch):  # noqa: F811
    guilds = {
        1: SimpleNamespace(self_role=SimpleNamespace(id=55)),
        2: SimpleNamespace(self_role=None),
    }
    monkeypatch.setattr(ArbiterBot, "get_guild", lambda s, gid: guilds.get(gid))
    assert bot.bot_role_ids_for(1) == [55]
    assert bot.bot_role_ids_for(2) == []
    assert bot.bot_role_ids_for(3) == []


# ======================================================================== caches / supervision
async def test_count_cache_serves_fresh_hits_and_refreshes_after_ttl(bot, monkeypatch):  # noqa: F811
    t = [1000.0]
    monkeypatch.setattr("arbiter.bot.time.monotonic", lambda: t[0])
    assert await bot.cached_count(CHAN_A) == 0
    await bot.db.insert_messages([stored("x")])
    assert await bot.cached_count(CHAN_A, ttl=60) == 0  # cached
    t[0] += 61
    assert await bot.cached_count(CHAN_A, ttl=60) == 1


async def test_supervisor_resets_backoff_after_a_healthy_run():
    now = [0.0]
    sleeps = []
    durations = iter([1, 1, 1000, 1])  # the third run was healthy (>= healthy_after)

    async def body():
        now[0] += next(durations)
        raise RuntimeError("x")

    async def sleep(s):
        sleeps.append(s)
        if len(sleeps) == 4:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await supervise(
            body, "t", sleep=sleep, clock=lambda: now[0], base=1, cap=100, healthy_after=600
        )
    bases = [1, 2, 1, 2]  # crash #3 followed a healthy run: back to the base delay
    assert all(0.5 * b <= s <= b for s, b in zip(sleeps, bases, strict=True)), sleeps


async def test_supervisor_restarts_a_loop_that_returns(caplog):
    runs = []

    async def body():
        runs.append(1)

    async def sleep(s):
        if len(runs) >= 2:
            raise asyncio.CancelledError

    caplog.set_level(logging.ERROR)
    with pytest.raises(asyncio.CancelledError):
        await supervise(body, "quiet", sleep=sleep, base=0.01)
    assert len(runs) == 2
    assert any("returned unexpectedly" in r.getMessage() for r in caplog.records)


async def test_close_cancels_background_tasks_and_closes_clients(bot):  # noqa: F811
    closed = []
    started = asyncio.Event()

    async def forever():
        started.set()
        await asyncio.Event().wait()

    task = bot.spawn(forever(), "forever")
    await started.wait()

    async def aclose():
        closed.append("fallback")

    bot.fallback_llm = SimpleNamespace(aclose=aclose)
    await bot.close()
    assert task.cancelled() and not bot._tasks
    assert closed == ["fallback"]


async def test_cancelled_background_task_is_not_logged_as_failure(bot, caplog):  # noqa: F811
    caplog.set_level(logging.ERROR)
    t = bot.spawn(asyncio.Event().wait(), "waiter")
    await asyncio.sleep(0)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    await asyncio.sleep(0)
    assert t not in bot._tasks
    assert not [r for r in caplog.records if "failed" in r.getMessage()]


async def test_backup_loop_survives_failing_catchup_backup_and_maintenance(bot, monkeypatch):  # noqa: F811
    calls = []

    def stale(_dir):
        raise OSError("backup dir unreadable")

    async def fail_backup():
        calls.append("backup")
        raise RuntimeError("disk")

    async def fail_maintenance(db):
        calls.append("maintenance")
        raise RuntimeError("fts")

    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)
        if len(sleeps) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(backup, "needs_catchup", stale)
    monkeypatch.setattr(maintenance, "run_maintenance", fail_maintenance)
    monkeypatch.setattr("arbiter.bot.asyncio.sleep", fake_sleep)
    bot.backup_now = fail_backup
    with pytest.raises(asyncio.CancelledError):
        await bot._backup_loop()
    # catch-up failed (logged), then one nightly round: backup and maintenance both attempted
    assert calls == ["backup", "maintenance"]
    assert all(0 < s <= 86400 for s in sleeps)


# ======================================================================== command sync
async def test_command_sync_with_unreadable_state_and_dev_guild(bot, monkeypatch):  # noqa: F811
    await bot.db.set_meta(META_COMMANDS_HASH, "{not json")
    bot.settings = bot.settings.model_copy(update={"dev_guild_id": 4321})
    calls = []

    async def sync(*, guild=None):
        calls.append(guild.id if guild is not None else None)
        return [1, 2]

    bot.tree.sync = sync
    copied = []
    bot.tree.copy_global_to = lambda *, guild: copied.append(guild.id)
    assert await bot.sync_commands() is True
    assert calls == [4321] and copied == [4321]
    state = json.loads(await bot.db.get_meta(META_COMMANDS_HASH))
    assert state["hash"] == bot.commands_hash()


async def test_command_sync_still_succeeds_when_its_record_cannot_be_written(bot):  # noqa: F811
    async def sync(**kw):
        return []

    async def broken_set_meta(*a):
        raise RuntimeError("database is locked")

    bot.tree.sync = sync
    bot.db.set_meta = broken_set_meta
    assert await bot.sync_commands() is True


async def test_on_ready_resets_sync_state_and_wakes_work(bot, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ArbiterBot, "guilds", property(lambda s: []))
    bot.ingestor.synced.add(CHAN_A)
    woke, reasons, beats = [], [], []
    bot.importer.wake = lambda: woke.append(1)
    bot.request_sync = lambda reason: reasons.append(reason)
    bot.write_heartbeat = lambda: beats.append(1)
    await bot.on_ready()
    assert bot.ingestor.synced == set() and bot.ingestor.bot_user_id == BOT_ID
    assert woke == [1] and reasons == ["ready"] and beats == [1]


async def test_warm_up_touches_both_clients(bot):  # noqa: F811
    seen = []

    async def warm(name):
        seen.append(name)
        return True

    bot.arbiter_llm.warm_up = lambda: warm("arbiter")
    bot.selector_llm.warm_up = lambda: warm("selector")
    await bot.warm_up_llm()
    assert sorted(seen) == ["arbiter", "selector"]


def test_selector_breaker_shows_in_the_llm_status_line(bot):  # noqa: F811
    from arbiter.resilience import CircuitBreaker

    bot.selector_chat.breaker = CircuitBreaker(threshold=1, name="selector")
    assert "selector" not in bot.llm_status_line()
    bot.selector_chat.breaker.record_failure("HTTP 500")
    assert "· selector: ⚠️ provider failing" in bot.llm_status_line()


# ======================================================================== entry point
def env(monkeypatch, tmp_path, **extra):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "arbiter.sqlite3"))
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "backups"))
    for k, v in extra.items():
        monkeypatch.setenv(k, v)
    return Settings()  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (backup.BackupError("backup dir not writable"), entry.EXIT_STORAGE),
        (OSError("read-only file system"), entry.EXIT_STORAGE),
    ],
)
async def test_storage_problems_at_startup_exit_with_storage_code(tmp_path, monkeypatch, exc, code):
    s = env(monkeypatch, tmp_path)

    async def fail(*a, **k):
        raise exc

    monkeypatch.setattr(Database, "open", fail)
    assert await entry.run_bot(s) == code


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (discord.LoginFailure("bad token"), entry.EXIT_AUTH),
        (discord.PrivilegedIntentsRequired(None), entry.EXIT_INTENTS),
    ],
)
async def test_discord_refusals_exit_with_their_code_and_no_clean_mark(
    tmp_path, monkeypatch, exc, code
):
    s = env(monkeypatch, tmp_path)
    monkeypatch.setattr(entry, "install_signal_handlers", lambda loop, client: None)

    async def start(self, token, **kw):
        raise exc

    monkeypatch.setattr(ArbiterBot, "start", start)
    assert await entry.run_bot(s) == code
    db = await Database.open(s.db_path)
    try:
        # Not a clean exit: a crash loop of refused logins still trips the crash guard.
        assert await db.get_meta(entry.META_RUNNING) == "1"
    finally:
        await db.close()


async def test_crash_bookkeeping_failure_never_delays_startup():
    class Broken:
        async def get_meta(self, key):
            raise RuntimeError("database is locked")

    assert await entry.crash_backoff(Broken(), 1000.0) == 0.0


async def test_wait_unless_closed_times_out():
    fake = SimpleNamespace(is_closed=lambda: False)
    assert await entry.wait_unless_closed(fake, 0.02, step=0.01) is False


def test_main_returns_0_on_ctrl_c(monkeypatch):
    monkeypatch.setattr(entry, "harden_process", lambda: None)
    settings = SimpleNamespace(
        log_level="INFO", log_format="text", llm_model="m", llm_provider="openrouter"
    )
    monkeypatch.setattr(entry, "load_settings", lambda: settings)
    monkeypatch.setattr(entry.logs, "configure", lambda *a, **k: None)

    def interrupted(coro):
        coro.close()
        raise KeyboardInterrupt

    monkeypatch.setattr(entry.asyncio, "run", interrupted)
    assert entry.main() == 0


def test_main_exits_with_config_code_without_settings(monkeypatch):
    monkeypatch.setattr(entry, "harden_process", lambda: None)
    monkeypatch.setattr(entry, "load_settings", lambda: None)
    assert entry.main() == entry.EXIT_CONFIG
