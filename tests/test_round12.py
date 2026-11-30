"""Round 12: resilience — fault injection for every external dependency (LLM provider, Discord,
SQLite, filesystem) and the bounds that keep the bot alive and quiet when they misbehave."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
import stat
import threading
import time
from types import SimpleNamespace

import discord
import pytest

from arbiter import __main__ as entry
from arbiter import backup, messages
from arbiter.bot import ArbiterBot, supervise
from arbiter.config import Settings
from arbiter.db import Database, DatabaseCorrupt, classify_sqlite_error
from arbiter.limits import LimitConfig, Limiter
from arbiter.llm import DeadlineExceeded, LLMClient, LLMError, auto_deadline
from arbiter.lockfile import InstanceLock
from arbiter.pipeline import CLARIFY_MAX_PENDING, ClarifyRegistry, KeyedLocks
from arbiter.resilience import (
    CircuitBreaker,
    CircuitOpenError,
    ResilientChat,
    is_provider_failure,
    retry_after,
)

from .conftest import CHAN_A, GUILD, Clock
from .fakes.llm import FakeLLM
from .fakes.openai_server import FakeOpenAIServer
from .test_bot import FakeInteraction, FakeMessage, Perms, bot, cmd, seed, verdict  # noqa: F401

ADMIN = Perms(administrator=True, manage_guild=True, manage_channels=True)
OK_REPLY = '{"kind":"answer","winner":null,"ids":[]}\nAll good.'


# ======================================================================== LLM provider
@pytest.fixture
async def server():
    srv = FakeOpenAIServer()
    srv.url = await srv.start()
    yield srv
    await srv.stop()


def client(url, model="primary/model", **kw):
    kw.setdefault("timeout", 0.5)
    return LLMClient(base_url=url, api_key="k", model=model, **kw)


async def drain(gen):
    return "".join([c async for c in gen])


class Sleeps:
    def __init__(self):
        self.calls: list[float] = []

    async def __call__(self, s):
        self.calls.append(s)


# ---------------------------------------------------------------- F1 hard deadline
async def test_keepalive_only_stream_hits_the_hard_deadline(server):
    """A provider that only sends SSE keep-alive comments never trips the idle timeout:
    before round 12 the summon hung forever. Now the hard deadline ends it."""
    server.rules = [{"keepalive": True, "keepalive_interval": 0.05}]
    c = client(server.url, timeout=0.2, deadline=0.5)
    t0 = time.monotonic()
    with pytest.raises(LLMError) as exc:
        await asyncio.wait_for(drain(c.stream([{"role": "user", "content": "hi"}])), 5)
    assert exc.value.user_message == messages.LLM_TIMEOUT
    assert isinstance(exc.value.__cause__, DeadlineExceeded)
    assert time.monotonic() - t0 < 3
    await c.aclose()


async def test_keepalive_whitespace_complete_hits_the_hard_deadline(server):
    server.rules = [{"keepalive": True, "keepalive_interval": 0.05}]
    c = client(server.url, timeout=0.2, deadline=0.5)
    with pytest.raises(LLMError) as exc:
        await asyncio.wait_for(c.complete([{"role": "user", "content": "hi"}]), 5)
    assert exc.value.user_message == messages.LLM_TIMEOUT
    await c.aclose()


async def test_slow_but_steady_stream_within_deadline_is_not_cut(server):
    server.rules = [{"response": OK_REPLY, "chunk": 4, "chunk_delay": 0.02}]
    c = client(server.url, timeout=0.3, deadline=5.0)
    assert await drain(c.stream([{"role": "user", "content": "hi"}])) == OK_REPLY
    await c.aclose()


def test_auto_deadline_is_generous_and_scales_with_budget():
    assert auto_deadline(1200, reasoning_on=False) == 60
    assert auto_deadline(1200, reasoning_on=True) == 180
    assert auto_deadline(3200, reasoning_on=False) == 100  # retry with twice the budget
    c = LLMClient(base_url="http://127.0.0.1:9/v1", api_key="k", model="m")
    assert c.deadline_for(1200) == 60  # reasoning off by default
    assert c.deadline_for(1200, reasoning_off=True) == 60
    on = LLMClient(base_url="http://127.0.0.1:9/v1", api_key="k", model="m", reasoning=None)
    assert on.deadline_for(1200) == 180 and on.deadline_for(1200, reasoning_off=True) == 60
    fixed = LLMClient(base_url="http://127.0.0.1:9/v1", api_key="k", model="m", deadline=42)
    assert fixed.deadline_for(5000) == 42


# ---------------------------------------------------------------- F2 retries
async def test_5xx_is_retried_once_with_jitter_then_succeeds(server):
    server.rules = [{"status": 503, "once": True}, {"response": OK_REPLY}]
    sleeps = Sleeps()
    chat = ResilientChat(client(server.url), retries=1, sleep=sleeps)
    assert await drain(chat.stream([{"role": "user", "content": "hi"}])) == OK_REPLY
    assert len(server.requests) == 2 and len(sleeps.calls) == 1 and sleeps.calls[0] <= 0.5
    await chat.primary.aclose()


async def test_429_honours_retry_after(server):
    server.rules = [{"status": 429, "headers": {"Retry-After": "2"}, "once": True}, {}]
    sleeps = Sleeps()
    chat = ResilientChat(client(server.url), retries=1, sleep=sleeps)
    await chat.complete([{"role": "user", "content": "hi"}])
    assert 2 <= sleeps.calls[0] <= 2.25
    await chat.primary.aclose()


async def test_long_retry_after_fails_fast_instead_of_waiting(server):
    server.rules = [{"status": 429, "headers": {"Retry-After": "600"}}]
    sleeps = Sleeps()
    chat = ResilientChat(client(server.url), retries=1, sleep=sleeps)
    with pytest.raises(LLMError) as exc:
        await chat.complete([{"role": "user", "content": "hi"}])
    assert exc.value.user_message == messages.LLM_RATE_LIMITED
    assert sleeps.calls == [] and len(server.requests) == 1
    await chat.primary.aclose()


async def test_sdk_does_not_retry_on_top_of_us(server):
    """The SDK's own retries are off: one ResilientChat retry = exactly two HTTP requests."""
    server.rules = [{"status": 500}]
    chat = ResilientChat(client(server.url), retries=1, sleep=Sleeps())
    with pytest.raises(LLMError):
        await chat.complete([{"role": "user", "content": "hi"}])
    assert len(server.requests) == 2
    await chat.primary.aclose()


async def test_user_caused_400_is_not_retried_nor_sent_to_fallback(server):
    server.rules = [{"status": 400, "model": "primary"}, {"response": OK_REPLY}]
    primary, fb = client(server.url), client(server.url, model="fallback/model")
    chat = ResilientChat(primary, fallback=fb, retries=1, sleep=Sleeps())
    with pytest.raises(LLMError) as exc:
        await chat.complete([{"role": "user", "content": "hi"}])
    assert exc.value.user_message == messages.LLM_ERROR
    assert [r["model"] for r in server.requests] == ["primary/model"]
    assert chat.breaker.recent_failures == 0
    await primary.aclose()
    await fb.aclose()


async def test_garbage_body_is_a_one_line_provider_error(server):
    server.rules = [{"garbage": True}]
    c = client(server.url)
    with pytest.raises(LLMError) as exc:
        await c.complete([{"role": "user", "content": "hi"}])
    assert exc.value.user_message.startswith("⚠️")
    assert is_provider_failure(exc.value)
    await c.aclose()


async def test_connection_reset_mid_stream_is_not_retried_or_replayed(server):
    server.rules = [{"response": "x" * 200, "chunk": 10, "drop_after": 3}]
    primary, fb = client(server.url), client(server.url, model="fallback/model")
    chat = ResilientChat(primary, fallback=fb, retries=1, sleep=Sleeps())
    got = []
    with pytest.raises(LLMError):
        async for c in chat.stream([{"role": "user", "content": "hi"}]):
            got.append(c)
    assert got  # partial output was already shown: no transparent retry/fallback
    assert len(server.requests) == 1
    assert chat.breaker.recent_failures == 1
    await primary.aclose()
    await fb.aclose()


async def test_connection_refused_is_retried_and_maps_to_unreachable():
    sleeps = Sleeps()
    chat = ResilientChat(client("http://127.0.0.1:9/v1"), retries=1, sleep=sleeps)
    with pytest.raises(LLMError) as exc:
        await chat.complete([{"role": "user", "content": "hi"}])
    assert exc.value.user_message == messages.LLM_UNREACHABLE
    assert len(sleeps.calls) == 1
    await chat.primary.aclose()


def test_retry_after_parsing():
    def err(headers):
        cause = RuntimeError("429")
        cause.response = SimpleNamespace(headers=headers)  # type: ignore[attr-defined]
        return LLMError("x", cause=cause)

    assert retry_after(err({"retry-after-ms": "1500"})) == 1.5
    assert retry_after(err({"retry-after": "3"})) == 3
    assert retry_after(err({"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"}), now=1445412470) == 10
    assert retry_after(err({"retry-after": "soon"})) is None
    assert retry_after(err({})) is None


# ---------------------------------------------------------------- F3 fallback model
async def test_fallback_model_answers_when_primary_fails(server):
    server.rules = [{"status": 502, "model": "primary"}, {"response": OK_REPLY}]
    primary, fb = client(server.url), client(server.url, model="fallback/model")
    chat = ResilientChat(primary, fallback=fb, retries=1, sleep=Sleeps())
    assert await drain(chat.stream([{"role": "user", "content": "hi"}])) == OK_REPLY
    assert [r["model"] for r in server.requests] == [
        "primary/model",
        "primary/model",
        "fallback/model",
    ]
    assert chat.fallback_use.count == 1
    assert "fallback `fallback/model` used 1×" in chat.health_line()
    await primary.aclose()
    await fb.aclose()


async def test_fallback_after_primary_deadline(server):
    server.rules = [{"keepalive": True, "model": "primary"}, {"response": OK_REPLY}]
    primary = client(server.url, timeout=0.2, deadline=0.4)
    fb = client(server.url, model="fallback/model")
    chat = ResilientChat(primary, fallback=fb, retries=1, sleep=Sleeps())
    assert await chat.complete([{"role": "user", "content": "hi"}]) == OK_REPLY
    await primary.aclose()
    await fb.aclose()


def env(monkeypatch, tmp_path, **extra):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    for k, v in extra.items():
        monkeypatch.setenv(k, v)
    return Settings()  # type: ignore[call-arg]


async def test_fallback_is_off_by_default_and_wired_when_set(monkeypatch, tmp_path, db):
    b = ArbiterBot(env(monkeypatch, tmp_path), db)
    assert b.fallback_llm is None and b.arbiter_chat.fallback is None
    assert b.pipeline.arbiter is b.arbiter_chat and b.pipeline.selector is b.selector_chat
    assert b.selector_chat.fallback is None  # the selector falls back to the recent window
    await b.arbiter_llm.aclose()
    b2 = ArbiterBot(env(monkeypatch, tmp_path, LLM_FALLBACK_MODEL="other/model"), db)
    assert b2.fallback_llm is not None and b2.fallback_llm.model == "other/model"
    assert b2.fallback_llm.client._client is b2.arbiter_llm.client._client  # shared pool
    await b2.arbiter_llm.aclose()


def test_resilience_settings_validate(monkeypatch, tmp_path):
    s = env(monkeypatch, tmp_path, LLM_DEADLINE_SECONDS="", LLM_BREAKER_THRESHOLD="")
    assert s.llm_deadline_seconds == 0 and s.llm_breaker_threshold == 5
    assert s.selector_deadline == 30 and s.db_startup_check == "quick"
    s = env(monkeypatch, tmp_path, LLM_DEADLINE_SECONDS="20")
    assert s.selector_deadline == 20
    with pytest.raises(ValueError):
        env(monkeypatch, tmp_path, DB_STARTUP_CHECK="sometimes")
    with pytest.raises(ValueError):
        env(monkeypatch, tmp_path, LLM_BREAKER_COOLDOWN_SECONDS="0")


# ---------------------------------------------------------------- F4 circuit breaker
def provider_error():
    return LLMError(messages.LLM_TIMEOUT, cause=TimeoutError())


def test_breaker_opens_after_consecutive_failures_and_recovers():
    clock = Clock(0)
    b = CircuitBreaker(3, window=60, cooldown=30, clock=clock)
    for _ in range(2):
        assert b.allow()
        b.record_failure("timeout")
    b.record_success()  # not consecutive any more
    for _ in range(3):
        assert b.allow()
        b.record_failure("timeout")
    assert b.state == "open" and not b.allow() and b.retry_in() == 30
    clock.advance(30)
    assert b.state == "half-open"
    assert b.allow() and not b.allow()  # one probe at a time
    b.record_failure("timeout")  # probe failed: open again for a full cool-off
    assert b.state == "open"
    clock.advance(30)
    assert b.allow()
    b.record_success()
    assert b.state == "closed" and b.allow()


def test_breaker_failures_outside_the_window_dont_add_up():
    clock = Clock(0)
    b = CircuitBreaker(3, window=60, cooldown=30, clock=clock)
    for _ in range(5):
        b.record_failure()
        clock.advance(40)
    assert b.state == "closed"


async def test_open_circuit_fails_fast_without_calling_the_provider():
    inner = FakeLLM(responses=[provider_error() for _ in range(3)])
    chat = ResilientChat(inner, breaker=CircuitBreaker(3, clock=Clock(0)), retries=0)
    for _ in range(3):
        with pytest.raises(LLMError):
            await chat.complete([{"role": "user", "content": "x"}])
    with pytest.raises(CircuitOpenError) as exc:
        await drain(chat.stream([{"role": "user", "content": "x"}]))
    assert exc.value.user_message == messages.LLM_CIRCUIT_OPEN
    assert len(inner.calls) == 3
    assert "provider failing" in chat.health_line()


async def test_open_circuit_goes_straight_to_the_fallback():
    primary = FakeLLM(responses=[provider_error() for _ in range(2)])
    fb = FakeLLM(default=OK_REPLY, model="fb/model")
    chat = ResilientChat(primary, fallback=fb, breaker=CircuitBreaker(2, clock=Clock(0)), retries=0)
    for _ in range(3):
        assert await chat.complete([{"role": "user", "content": "x"}]) == OK_REPLY
    assert len(primary.calls) == 2 and len(fb.calls) == 3
    assert chat.fallback_use.count == 3


async def test_cancelled_probe_does_not_wedge_the_breaker():
    clock = Clock(0)
    b = CircuitBreaker(1, cooldown=10, clock=clock)
    b.record_failure()
    clock.advance(10)

    class Hang:
        model = "m"

        async def complete(self, *a, **kw):
            await asyncio.Event().wait()

    chat = ResilientChat(Hang(), breaker=b, retries=0)
    task = asyncio.create_task(chat.complete([]))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert b.allow()  # the next call may probe again


async def test_summons_fail_fast_with_one_line_while_provider_is_down(bot):  # noqa: F811
    await seed(bot.db)
    dead = FakeLLM(default=None)
    dead.responses = [provider_error() for _ in range(10)]
    bot.pipeline.arbiter = bot.arbiter_chat = ResilientChat(
        dead, breaker=CircuitBreaker(2, clock=Clock(0)), retries=0
    )
    replies = []
    for author in (2, 3, 4):
        m = FakeMessage(f"<@{bot.user.id}> who's right?", author=author)
        await bot.on_message(m)
        replies.append(m.log[-1][1])
    assert replies[:2] == [messages.LLM_TIMEOUT] * 2
    assert replies[2] == messages.LLM_CIRCUIT_OPEN
    assert len(dead.calls) == 2  # the third summon never reached the provider
    it = FakeInteraction(perms=ADMIN)
    it.guild.get_channel_or_thread = lambda i: None
    text = await bot.status_text(it.guild)
    assert "LLM: ⚠️ provider failing" in text


# ======================================================================== SQLite
class FlakyConn:
    """Delegates to the aiosqlite connection; ``fail(sql_prefix, exc, times)`` injects errors."""

    def __init__(self, conn):
        self._conn = conn
        self.rules: list[list] = []

    def fail(self, prefix, exc, times=1):
        self.rules.append([prefix, exc, times])

    def _check(self, sql):
        for r in self.rules:
            if r[2] > 0 and sql.lstrip().startswith(r[0]):
                r[2] -= 1
                raise r[1]

    def execute(self, sql, params=()):
        self._check(sql)
        return self._conn.execute(sql, params)

    async def executemany(self, sql, rows):
        self._check(sql)
        return await self._conn.executemany(sql, rows)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def full():
    return sqlite3.OperationalError("database or disk is full")


def locked():
    return sqlite3.OperationalError("database is locked")


async def test_failed_multi_statement_write_is_rolled_back(db):
    """unwatch_channel = two UPDATEs. Before round 12 a failure in the second left the first
    one pending in an open transaction, and the next unrelated write committed it."""
    await db.watch_channel(CHAN_A, GUILD)
    real = db.conn
    db.conn = flaky = FlakyConn(real)
    flaky.fail("UPDATE watched_channels SET active=0, unwatched_with_parent=1", full())
    with pytest.raises(sqlite3.OperationalError):
        await db.unwatch_channel(CHAN_A)
    assert not real.in_transaction
    await db.set_paused(GUILD, True)  # an unrelated write commits
    db.conn = real
    assert await db.is_watched(CHAN_A)  # the half-done unwatch never landed


async def test_locked_write_is_rolled_back_and_retried(db, monkeypatch):
    monkeypatch.setattr("arbiter.db.WRITE_BUSY_BACKOFF", 0)
    real = db.conn
    db.conn = flaky = FlakyConn(real)
    flaky.fail("INSERT INTO guild_settings", locked(), times=2)
    await db.set_paused(GUILD, True)
    db.conn = real
    assert (await db.get_guild_settings(GUILD))[0] is True
    assert db.write_problem is None


async def test_locked_write_gives_up_after_bounded_retries(db, monkeypatch):
    monkeypatch.setattr("arbiter.db.WRITE_BUSY_BACKOFF", 0)
    db.conn = flaky = FlakyConn(db.conn)
    flaky.fail("INSERT INTO guild_settings", locked(), times=10)
    with pytest.raises(sqlite3.OperationalError):
        await db.set_paused(GUILD, True)
    assert flaky.rules[0][2] == 7  # 1 try + 2 retries
    db.conn = flaky._conn


async def test_disk_full_is_logged_once_recorded_and_cleared(db, caplog):
    from .conftest import msg

    real = db.conn
    db.conn = flaky = FlakyConn(real)
    flaky.fail("INSERT OR IGNORE INTO messages", full(), times=3)
    caplog.set_level(logging.DEBUG, logger="arbiter.db")
    for _ in range(3):
        with pytest.raises(sqlite3.OperationalError):
            await db.insert_message(msg("hello"))
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and "FULL" in errors[0].getMessage()
    assert db.write_problem is not None and db.write_problem.kind == "full"
    assert db.write_problem.count == 3
    assert await db.insert_message(msg("hello again"))
    assert db.write_problem is None
    assert any("work again" in r.getMessage() for r in caplog.records)
    db.conn = real


def test_classify_sqlite_errors():
    assert classify_sqlite_error(full()) == "full"
    assert classify_sqlite_error(locked()) == "busy"
    assert classify_sqlite_error(sqlite3.OperationalError("attempt to write a readonly database"))
    assert classify_sqlite_error(sqlite3.DatabaseError("file is not a database")) == "corrupt"
    assert classify_sqlite_error(sqlite3.OperationalError("disk I/O error")) == "ioerr"


async def test_disk_full_shows_in_status_and_events_log_one_line(bot, caplog):  # noqa: F811
    bot.db.conn = flaky = FlakyConn(bot.db.conn)
    flaky.fail("INSERT OR IGNORE INTO messages", full(), times=5)
    caplog.set_level(logging.INFO)
    for _ in range(3):
        try:
            await bot.on_message(FakeMessage("just chatting", author=2))
        except sqlite3.OperationalError:
            await bot.on_error("on_message")
    event_lines = [r for r in caplog.records if "on_message failed" in r.getMessage()]
    assert len(event_lines) == 1 and not any(r.exc_info for r in event_lines)
    it = FakeInteraction(perms=ADMIN)
    text = await bot.status_text(it.guild)
    assert "⚠️ Storage: database full — 3 write(s) failed" in text
    bot.db.conn = flaky._conn


async def test_non_db_event_errors_keep_their_traceback(bot, caplog):  # noqa: F811
    caplog.set_level(logging.ERROR)
    try:
        raise ValueError("boom")
    except ValueError:
        await bot.on_error("on_message")
    assert caplog.records[-1].exc_info is not None


# ---------------------------------------------------------------- F6 corruption on startup
async def test_not_a_database_is_refused(tmp_path):
    p = tmp_path / "arbiter.sqlite3"
    p.write_bytes(b"this is not sqlite" * 400)
    with pytest.raises(DatabaseCorrupt):
        await Database.open(str(p))
    assert p.read_bytes() == b"this is not sqlite" * 400  # untouched


def corrupt_pages(path, start_page=3, pages=3):
    with open(path, "r+b") as f:
        page = 4096
        f.seek(page * start_page)
        f.write(os.urandom(page * pages))


async def test_damaged_pages_fail_the_quick_check(tmp_path):
    p = tmp_path / "arbiter.sqlite3"
    d = await Database.open(str(p))
    from .conftest import msg

    await d.insert_messages([msg("x" * 500) for _ in range(300)])
    await d.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    await d.close()
    corrupt_pages(p, start_page=4, pages=4)
    with pytest.raises(DatabaseCorrupt):
        await Database.open(str(p))
    # The check can be skipped explicitly (to inspect / salvage).
    try:
        d2 = await Database.open(str(p), startup_check="off")
    except DatabaseCorrupt:
        pass
    else:
        await d2.close()


async def test_corrupt_database_exits_6_with_restore_pointer(tmp_path, monkeypatch, caplog):
    p = tmp_path / "arbiter.sqlite3"
    p.write_bytes(b"garbage" * 1000)
    s = env(monkeypatch, tmp_path, DB_PATH=str(p))
    caplog.set_level(logging.ERROR)
    assert await entry.run_bot(s) == entry.EXIT_CORRUPT == 6
    text = caplog.records[-1].getMessage()
    assert "damaged" in text and "arbiter.admin restore" in text


# ======================================================================== Discord
async def test_command_sync_failure_does_not_crash_startup(bot, caplog):  # noqa: F811
    async def boom(**kw):
        raise discord.HTTPException(SimpleNamespace(status=500, reason="x"), "down")

    bot.tree.sync = boom
    caplog.set_level(logging.ERROR)
    assert await bot.sync_commands() is False
    assert "Slash command sync failed" in caplog.records[-1].getMessage()


async def test_command_sync_skipped_when_unchanged(bot):  # noqa: F811
    calls = []

    async def sync(**kw):
        calls.append(kw)
        return []

    bot.tree.sync = sync
    assert await bot.sync_commands() is True
    assert await bot.sync_commands() is False  # e.g. a restart loop: no second PUT
    assert len(calls) == 1
    raw = json.loads(await bot.db.get_meta("commands_synced"))
    raw["at"] -= 2 * 86400  # once a day anyway
    await bot.db.set_meta("commands_synced", json.dumps(raw))
    assert await bot.sync_commands() is True


async def test_reconnects_run_one_sync_at_a_time(bot):  # noqa: F811
    gate = asyncio.Event()
    runs = []

    async def fake_sync():
        runs.append(1)
        await gate.wait()

    bot.startup_sync = fake_sync
    bot.request_sync("ready")
    await asyncio.sleep(0)
    await bot.on_resumed()
    bot.request_sync("ready")
    await asyncio.sleep(0)
    assert len(runs) == 1  # no concurrent second pass
    gate.set()
    await bot._sync_task
    assert len(runs) == 2  # exactly one queued follow-up pass


async def test_resume_gap_fill_is_idempotent(bot):  # noqa: F811
    """A resume re-runs gap-fill; messages already stored are not duplicated."""
    from .conftest import fake_channel, fake_message

    await bot.db.advance_high_water(CHAN_A, 1)
    page = [fake_message(f"m{i}", id=100 + i, channel=fake_channel()) for i in range(3)]

    async def fetch_after(cid, after):
        for m in page:
            if m.id > after:
                yield m

    bot._fetch_after = fetch_after
    bot.get_channel = lambda cid: None
    assert await bot.sync_channel(CHAN_A) == 3
    await bot.db.advance_high_water(CHAN_A, 1)  # pretend the watermark lagged behind
    assert await bot.sync_channel(CHAN_A) == 0
    assert await bot.db.count_messages(CHAN_A) == 3


async def test_discord_errors_during_delivery_never_escape(bot):  # noqa: F811
    await seed(bot.db)
    bot.pipeline.arbiter.responses.append(verdict())
    m = FakeMessage(f"<@{bot.user.id}> who's right?", author=2)

    async def reset(content, **kw):
        raise ConnectionResetError("peer reset")

    m.reply = reset
    await bot.on_message(m)  # logged, cooldown handed back; no exception
    assert await bot.db.usage_today(GUILD) == 0


# ======================================================================== startup / loops
async def test_crash_loop_guard_backs_off_after_repeated_unclean_exits(db):
    now = 1_000_000.0
    assert await entry.crash_backoff(db, now) == 0  # first start
    assert await entry.crash_backoff(db, now + 10) == 0  # 1 unclean
    assert await entry.crash_backoff(db, now + 20) == 0  # 2 unclean
    assert await entry.crash_backoff(db, now + 30) == 30  # 3 unclean within 15 min
    assert await entry.crash_backoff(db, now + 40) == 60
    await entry.mark_clean_exit(db)
    assert await entry.crash_backoff(db, now + 50) == 0  # a clean stop clears the history
    for i in range(3):
        await entry.crash_backoff(db, now + 60 + i)
    assert await entry.crash_backoff(db, now + 5000) == 0  # old crashes age out


async def test_crash_loop_wait_is_interrupted_by_shutdown():
    state = {"closed": False}
    fake = SimpleNamespace(is_closed=lambda: state["closed"])

    async def close_soon():
        await asyncio.sleep(0.05)
        state["closed"] = True

    t = asyncio.create_task(close_soon())
    t0 = time.monotonic()
    assert await entry.wait_unless_closed(fake, 30, step=0.01) is True
    assert time.monotonic() - t0 < 1
    await t


async def test_supervised_loop_restarts_with_backoff_and_logs(caplog):
    runs = []
    sleeps: list[float] = []

    async def loop_body():
        runs.append(1)
        if len(runs) <= 3:
            raise RuntimeError("transient")
        await asyncio.Event().wait()

    async def sleep(s):
        sleeps.append(s)

    caplog.set_level(logging.ERROR)
    task = asyncio.create_task(supervise(loop_body, "test-loop", sleep=sleep, base=1, cap=10))
    for _ in range(50):
        await asyncio.sleep(0)
    assert len(runs) == 4
    assert all(0.5 * b <= s <= b for s, b in zip(sleeps, (1, 2, 4), strict=True))
    assert sum("crashed" in r.getMessage() for r in caplog.records) == 3
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_background_loops_are_supervised(bot):  # noqa: F811
    names = []
    bot.spawn_supervised = lambda factory, name: names.append(name)

    async def no_sync():
        return False

    bot.sync_commands = no_sync
    bot.spawn = lambda coro, name: coro.close()
    await bot.setup_hook()
    assert set(names) == {"heartbeat", "backup", "importer", "metrics"}


async def test_heartbeat_write_failure_logs_once(bot, caplog, tmp_path):  # noqa: F811
    bot.settings.heartbeat_path = str(tmp_path / "missing" / "dir" / "hb")
    (tmp_path / "missing").write_text("a file, so mkdir fails")
    caplog.set_level(logging.INFO)
    for _ in range(5):
        bot.write_heartbeat()
    assert sum("cannot write heartbeat" in r.getMessage() for r in caplog.records) == 1


# ======================================================================== memory bounds
async def test_per_channel_locks_are_dropped_after_use():
    locks = KeyedLocks()
    order = []

    async def use(key, tag):
        async with locks.hold(key):
            order.append(tag)
            await asyncio.sleep(0)

    await asyncio.gather(*(use(k % 3, k) for k in range(30)))
    assert len(locks) == 0 and len(order) == 30


async def test_keyed_lock_still_serialises():
    locks = KeyedLocks()
    inside = 0
    peak = 0

    async def use():
        nonlocal inside, peak
        async with locks.hold(1):
            inside += 1
            peak = max(peak, inside)
            await asyncio.sleep(0)
            inside -= 1

    await asyncio.gather(*(use() for _ in range(10)))
    assert peak == 1 and len(locks) == 0


async def test_pipeline_locks_do_not_grow_with_channels(bot):  # noqa: F811
    await seed(bot.db)
    bot.pipeline.arbiter.default = verdict()
    await bot.on_message(FakeMessage(f"<@{bot.user.id}> who's right?", author=2))
    assert len(bot.pipeline._verdict_locks) == 0


def test_clarify_registry_is_bounded():
    reg = ClarifyRegistry(Clock(0))
    for i in range(CLARIFY_MAX_PENDING + 50):
        reg.register(1, i, 10_000 + i, "q")
    assert len(reg) == CLARIFY_MAX_PENDING
    assert reg.peek(1, CLARIFY_MAX_PENDING + 49, 10_000 + CLARIFY_MAX_PENDING + 49) is not None


async def test_limiter_cooldown_maps_are_pruned(db):
    clock = Clock(1000)
    lim = Limiter(db, LimitConfig(True, 20, 5, 10_000), clock=clock)
    for u in range(5000):
        t = lim.claim_cooldown(GUILD, u, u)
        assert not isinstance(t, str)
    clock.advance(3600)
    lim.claim_cooldown(GUILD, 1, 99_999)
    assert len(lim._user_last) < 10 and len(lim._channel_last) < 10
    assert lim._inflight == {}


async def test_limiter_inflight_entries_are_removed(db):
    lim = Limiter(db, LimitConfig(True, 0, 0, 10_000), clock=Clock(1000))
    t = await lim.acquire(GUILD, CHAN_A, 1)
    await lim.finish(t, ok=False)
    assert GUILD not in lim._inflight


async def test_count_cache_is_bounded(bot, monkeypatch):  # noqa: F811
    monkeypatch.setattr("arbiter.bot.COUNT_CACHE_MAX", 10)
    for cid in range(50):
        await bot.cached_count(cid)
    assert len(bot._count_cache) <= 10


# ======================================================================== filesystem perms
def test_old_backups_are_made_private(tmp_path):
    bdir = tmp_path / "backups"
    bdir.mkdir(mode=0o755)
    os.chmod(bdir, 0o755)  # noqa: S103 - the pre-round-10 state under test
    old = bdir / "arbiter-20250101T000000Z.sqlite3"
    old.write_bytes(b"x")
    os.chmod(old, 0o644)
    other = bdir / "notes.txt"
    other.write_text("keep")
    os.chmod(other, 0o644)
    copy = tmp_path / "nas"
    (copy / "arbiter").mkdir(parents=True)
    c = copy / "arbiter" / "arbiter-20250101T000000Z.sqlite3"
    c.write_bytes(b"x")
    os.chmod(c, 0o644)
    link = bdir / "link.sqlite3"
    link.symlink_to(other)
    changed = backup.tighten_permissions(bdir, copy, "arbiter")
    assert stat.S_IMODE(bdir.stat().st_mode) == 0o700
    assert stat.S_IMODE(old.stat().st_mode) == 0o600
    assert stat.S_IMODE(c.stat().st_mode) == 0o600
    assert stat.S_IMODE(other.stat().st_mode) == 0o644  # not a backup, and not via the link
    assert set(changed) == {bdir, old, c}
    assert backup.tighten_permissions(bdir, copy, "arbiter") == []  # idempotent
    assert backup.tighten_permissions(tmp_path / "nope") == []  # missing dir: no error


def test_lock_file_is_owner_only(tmp_path):
    p = tmp_path / "arbiter.lock"
    p.write_text("")
    os.chmod(p, 0o644)  # created by an older version
    with InstanceLock(p):
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
    fresh = tmp_path / "sub" / "arbiter.lock"
    with InstanceLock(fresh):
        assert stat.S_IMODE(fresh.stat().st_mode) == 0o600


async def test_crash_loop_wait_then_sigterm_exits_cleanly(tmp_path, monkeypatch):
    s = env(monkeypatch, tmp_path, DB_PATH=str(tmp_path / "arbiter.sqlite3"))

    async def long_wait(db, now):
        return 30.0

    def on_signal_soon(loop, client):  # stands in for SIGTERM arriving during the wait
        loop.call_later(0.05, lambda: loop.create_task(client.close()))

    monkeypatch.setattr(entry, "crash_backoff", long_wait)
    monkeypatch.setattr(entry, "install_signal_handlers", on_signal_soon)
    real_wait = entry.wait_unless_closed
    monkeypatch.setattr(entry, "wait_unless_closed", lambda b, s: real_wait(b, s, step=0.01))
    started = []
    monkeypatch.setattr(ArbiterBot, "start", lambda *a, **k: started.append(1))
    t0 = time.monotonic()
    assert await entry.run_bot(s) == 0
    assert time.monotonic() - t0 < 5 and started == []  # never logged in
    db = await Database.open(s.db_path)
    assert await db.get_meta(entry.META_RUNNING) == "0"
    await db.close()


# ======================================================================== review fixes (R1-R7)
async def test_r1_cancelled_write_never_half_commits(tmp_path):
    """A write cancelled after its first statement reached aiosqlite's worker thread: that
    statement still runs later. The rollback is always queued behind it, so the next
    unrelated commit can't persist half an unwatch (parent off, thread still on)."""
    for spins in range(1, 8):
        d = await Database.open(str(tmp_path / f"c{spins}.sqlite3"))
        await d.watch_channel(1, 10)
        await d.watch_channel(2, 10, parent_id=1, kind="thread")
        t = asyncio.create_task(d.unwatch_channel(1))
        for _ in range(spins):
            await asyncio.sleep(0)
        t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await t
        await asyncio.sleep(0.05)
        assert not d.conn.in_transaction
        await d.set_meta("x", "y")  # an unrelated write commits
        states = {(await d.get_watched(c)).active for c in (1, 2)}
        assert len(states) == 1, f"split unwatch after {spins} spins"
        await d.close()


async def test_r2_cancelled_retry_sleep_frees_the_probe():
    clock = Clock(0)
    b = CircuitBreaker(1, 60, 10, clock=clock)

    class P:
        model = "m"

        async def complete(self, *a, **k):
            cause = RuntimeError("5xx")
            cause.status_code = 503  # type: ignore[attr-defined]
            raise LLMError("err", cause=cause)

    async def slow_sleep(s):
        await asyncio.sleep(10)

    chat = ResilientChat(P(), breaker=b, retries=1, sleep=slow_sleep)
    b.record_failure("HTTP 503")  # the circuit is open
    clock.advance(20)
    task = asyncio.create_task(chat.complete([]))  # the probe; 503 -> retry sleep
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not b._probing and b.allow()  # the slot is free again


async def test_r2_cancelled_stream_probe_frees_the_slot():
    clock = Clock(0)
    b = CircuitBreaker(1, 60, 10, clock=clock)
    b.record_failure()
    clock.advance(10)

    class Hang:
        model = "m"

        async def stream(self, *a, **k):
            await asyncio.Event().wait()
            yield ""

    chat = ResilientChat(Hang(), breaker=b, retries=0)
    task = asyncio.create_task(drain(chat.stream([])))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert b.allow()


async def test_r3_clean_deploy_after_crashes_is_not_delayed(db):
    now = 1_000_000.0
    for i in range(4):
        await entry.crash_backoff(db, now + i)
    assert await entry.crash_backoff(db, now + 10) > 0
    await entry.mark_clean_exit(db)  # operator fixed it; clean SIGTERM deploy
    assert await entry.crash_backoff(db, now + 20) == 0
    # A start after an unclean exit with no recent crash history is not delayed either.
    assert await entry.crash_backoff(db, now + 30) == 0


async def test_r4_openrouter_params_only_for_openrouter_endpoints(monkeypatch, tmp_path, db):
    s = env(
        monkeypatch,
        tmp_path,
        LLM_REASONING="high",
        LLM_FALLBACK_MODEL="llama3",
        LLM_FALLBACK_BASE_URL="http://localhost:11434/v1",
        SELECTOR_BASE_URL="https://api.example.com/v1",
    )
    b = ArbiterBot(s, db)
    assert b.arbiter_llm._extra_body() == {
        "provider": {"data_collection": "deny"},
        "reasoning": {"effort": "high", "exclude": True},
        "usage": {"include": True},  # round 15: OpenRouter usage accounting (usage.cost)
    }
    for c in (b.fallback_llm, b.selector_llm):
        assert c._extra_body() is None  # no provider object, no reasoning
        assert c._extra_body(reasoning_off=True) is None
    assert b.fallback_llm.deadline_for(1200, reasoning_off=True) == 180  # can't turn it off
    for c in (b.arbiter_llm, b.selector_llm, b.fallback_llm):
        await c.aclose()
    # Explicit fallback reasoning is sent even to a non-OpenRouter endpoint.
    s2 = env(
        monkeypatch,
        tmp_path,
        LLM_FALLBACK_MODEL="m2",
        LLM_FALLBACK_BASE_URL="http://localhost:11434/v1",
        LLM_FALLBACK_REASONING="low",
    )
    b2 = ArbiterBot(s2, db)
    assert b2.fallback_llm._extra_body() == {"reasoning": {"effort": "low", "exclude": True}}
    # Another OpenRouter URL inherits the primary's parameters.
    s3 = env(
        monkeypatch,
        tmp_path,
        LLM_FALLBACK_MODEL="m3",
        LLM_FALLBACK_BASE_URL="https://openrouter.ai/api/v1/",
    )
    b3 = ArbiterBot(s3, db)
    assert b3.fallback_llm._extra_body()["provider"] == {"data_collection": "deny"}
    for c in (b2.arbiter_llm, b2.fallback_llm, b3.arbiter_llm, b3.fallback_llm):
        await c.aclose()


async def test_r5_command_hash_covers_app_id_and_build(bot, monkeypatch):  # noqa: F811
    calls = []

    async def sync(**kw):
        calls.append(1)
        return []

    bot.tree.sync = sync
    monkeypatch.setattr(type(bot), "application_id", 111, raising=False)
    assert await bot.sync_commands() is True
    assert await bot.sync_commands() is False
    monkeypatch.setattr(type(bot), "application_id", 222, raising=False)  # other app/token
    assert await bot.sync_commands() is True
    monkeypatch.setenv("ARBITER_VERSION", "9.9.9")  # another build
    assert await bot.sync_commands() is True
    assert await bot.sync_commands() is False
    bot.settings.force_command_sync = True
    assert await bot.sync_commands() is True
    assert len(calls) == 4


async def test_r6_stuck_copy_dir_does_not_block(monkeypatch, tmp_path, caplog):
    gate = threading.Event()
    monkeypatch.setattr(backup, "_tighten_files", lambda d: (gate.wait(5), [])[1])
    caplog.set_level(logging.INFO)
    t0 = time.monotonic()
    assert await backup.tighten_copy_dir(tmp_path, "arbiter", wait=0.1) is None
    assert time.monotonic() - t0 < 1
    assert "stuck mount" in caplog.text
    gate.set()


async def test_r6_copy_dir_logs_only_when_changed(tmp_path, caplog):
    d = tmp_path / "arbiter"
    d.mkdir()
    f = d / "arbiter-1.sqlite3"
    f.write_bytes(b"x")
    os.chmod(f, 0o644)
    caplog.set_level(logging.INFO)
    assert await backup.tighten_copy_dir(tmp_path, "arbiter") == [f]
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    caplog.clear()
    assert await backup.tighten_copy_dir(tmp_path, "arbiter") == []
    assert caplog.text == ""


async def test_r6_startup_does_not_touch_copy_dir_synchronously(tmp_path, monkeypatch):
    seen = []
    real = backup.tighten_permissions

    def spy(backup_dir, copy_dir=None, instance="arbiter"):
        seen.append(copy_dir)
        return real(backup_dir, copy_dir, instance)

    monkeypatch.setattr(backup, "tighten_permissions", spy)
    p = tmp_path / "arbiter.sqlite3"
    p.write_bytes(b"garbage" * 1000)  # exits right after the synchronous part
    (tmp_path / "nas").mkdir()
    s = env(monkeypatch, tmp_path, DB_PATH=str(p), BACKUP_COPY_DIR=str(tmp_path / "nas"))
    assert await entry.run_bot(s) == entry.EXIT_CORRUPT
    assert seen == [None]


async def test_r7_concurrent_announcers_post_the_import_notice_once(bot):  # noqa: F811
    from .test_bot import FakeChannel

    ch = FakeChannel(CHAN_A)
    bot.get_channel = lambda cid: ch if cid == CHAN_A else None
    await bot.db.upsert_import_job(
        CHAN_A, GUILD, CHAN_A, stop_before=None, notice_channel_id=CHAN_A
    )
    await bot.db.finish_import(CHAN_A)
    # e.g. the importer's completion hook racing a RESUME's announce_pending_imports
    await asyncio.gather(
        bot._announce_import(CHAN_A),
        bot.announce_pending_imports(),
        bot._announce_import(CHAN_A),
    )
    assert len(ch.sent) == 1
    assert await bot.db.clear_import_notice(CHAN_A) is False
