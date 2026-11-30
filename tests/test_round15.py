"""Round 15: observability — the per-summon log line, rolling metrics + daily rollups,
LOG_FORMAT=json, repeat suppression, OpenRouter usage accounting and /arbiter status."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from arbiter import commands, logs, telemetry
from arbiter.config import Settings
from arbiter.db import Database
from arbiter.limits import Refusal
from arbiter.llm import LLMClient, LLMError
from arbiter.resilience import ResilientChat
from arbiter.telemetry import Metrics, SummonEvent, percentile, utc_day

from .conftest import CHAN_A, CHAN_B, GUILD, Clock
from .fakes.llm import FakeLLM, timeout_error
from .fakes.openai_server import FakeOpenAIServer
from .test_bot import BOT_ID, FakeChannel, FakeInteraction, FakeMessage, Perms, bot, seed, verdict  # noqa: F401

SECRETS = ("pineapple", "Kim", "Bob", "User2", "who's right")
FIELDS = {
    "kind",
    "path",
    "guild",
    "channel",
    "window_msgs",
    "window_tokens",
    "selector_ms",
    "ttft_ms",
    "total_ms",
    "prompt_tokens",
    "completion_tokens",
    "cached_tokens",
    "cost",
    "model",
    "fallback",
    "outcome",
}


def summon_records(caplog):
    return [r for r in caplog.records if r.name == "arbiter.telemetry"]


# ======================================================================== the summon line
async def test_one_summon_line_with_all_fields_and_no_content(bot, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    await seed(bot.db)
    bot.pipeline.arbiter.responses.append(verdict())
    await bot.on_message(FakeMessage(f"<@{BOT_ID}> who's right?"))
    recs = summon_records(caplog)
    assert len(recs) == 1 and recs[0].levelno == logging.INFO
    line = recs[0].getMessage()
    assert line.startswith("summon kind=verdict path=skip ")
    f = recs[0].fields
    assert set(f) >= FIELDS
    assert (f["guild"], f["channel"], f["outcome"]) == (GUILD, CHAN_A, "ok")
    assert f["window_msgs"] == 2 and f["window_tokens"] > 0 and f["total_ms"] >= 0
    for key in FIELDS - {"cost", "selector_ms", "ttft_ms", "model"}:
        assert f"{key}=" in line
    # no message content, names or the request at any level of our loggers (third-party
    # loggers are pinned to INFO by arbiter.logs.apply_level, see round 10)
    for r in (r for r in caplog.records if r.name.startswith("arbiter")):
        text = r.getMessage() + json.dumps(getattr(r, "fields", {}), default=str)
        assert not any(s in text for s in SECRETS), text
    snap = bot.metrics.snapshot(GUILD)
    assert snap.summons == 1 and snap.by_kind["verdict"] == 1 and snap.by_outcome["ok"] == 1


async def test_summon_line_reports_llm_error_kind(bot, caplog):  # noqa: F811
    caplog.set_level(logging.INFO)
    await seed(bot.db)
    bot.pipeline.arbiter.responses.append(timeout_error())
    await bot.on_message(FakeMessage(f"<@{BOT_ID}> who's right?"))
    (rec,) = summon_records(caplog)
    assert rec.fields["outcome"] == "error:llm_error"
    err = LLMError("x", cause=TimeoutError())
    bot.pipeline.arbiter.responses.append(err)
    await bot.on_message(FakeMessage(f"<@{BOT_ID}> again?", author=3))
    assert summon_records(caplog)[-1].fields["outcome"] == "error:llm_timeout"
    assert bot.metrics.snapshot(GUILD).errors == {"llm_error": 1, "llm_timeout": 1}


async def test_refusals_get_a_summon_line(bot, caplog):  # noqa: F811
    caplog.set_level(logging.INFO)
    await bot.on_message(FakeMessage(f"<@{BOT_ID}> hi", channel=FakeChannel(CHAN_B)))
    assert summon_records(caplog)[-1].fields["outcome"] == "refused:not_watched"
    await seed(bot.db)
    bot.pipeline.arbiter.responses.append(verdict())
    await bot.on_message(FakeMessage(f"<@{BOT_ID}> who's right?"))
    await bot.on_message(FakeMessage(f"<@{BOT_ID}> and now?"))  # same user: cooldown
    assert summon_records(caplog)[-1].fields["outcome"] == "refused:cooldown"
    # slash command: cooldown via the gate
    it = FakeInteraction()
    from .test_bot import cmd

    await cmd(bot, "tldr").callback(it, None)
    last = summon_records(caplog)[-1].fields
    assert last["kind"] == "tldr" and last["outcome"] == "refused:cooldown"
    assert bot.metrics.snapshot(GUILD).by_outcome["refused"] == 3


def test_refusal_is_a_plain_string_with_a_reason():
    r = Refusal("⏳ wait", "daily_cap")
    assert r == "⏳ wait" and isinstance(r, str) and r.reason == "daily_cap"


async def test_slash_summon_kind_and_selector_path(bot, caplog):  # noqa: F811
    caplog.set_level(logging.INFO)
    await seed(bot.db)
    bot.pipeline.arbiter.responses.append(verdict("📝 gist", "answer"))
    it = FakeInteraction()
    from .test_bot import cmd

    await cmd(bot, "tldr").callback(it, None)
    f = summon_records(caplog)[-1].fields
    assert (f["kind"], f["path"], f["outcome"]) == ("tldr", "skip", "ok")


# ======================================================================== LLM client hooks
@pytest.fixture
async def server():
    srv = FakeOpenAIServer()
    srv.url = await srv.start()
    yield srv
    await srv.stop()


USAGE = {
    "prompt_tokens": 1000,
    "completion_tokens": 50,
    "total_tokens": 1050,
    "cost": 0.00125,
    "prompt_tokens_details": {"cached_tokens": 600},
}


async def test_llm_usage_cost_ttft_and_model_land_in_the_event(server):
    server.rules = [{"response": "hello there", "usage": USAGE}]
    c = LLMClient(base_url=server.url, api_key="k", model="m/primary", timeout=2)
    with telemetry.summon("question", GUILD, CHAN_A) as ev:
        await c.complete([{"role": "user", "content": "x"}])
        text = "".join([x async for x in c.stream([{"role": "user", "content": "x"}])])
    assert text == "hello there"
    assert (ev.prompt_tokens, ev.completion_tokens, ev.cached_tokens) == (2000, 100, 1200)
    assert ev.cost == pytest.approx(0.0025) and ev.llm_calls == 2
    assert ev.model == "m/primary" and ev.ttft_ms is not None
    # outside a summon nothing is attributed (and nothing breaks)
    await c.complete([{"role": "user", "content": "x"}])
    assert telemetry.active() is None
    await c.aclose()


async def test_usage_accounting_only_requested_from_openrouter(server, monkeypatch, tmp_path):
    for k, v in {"DISCORD_TOKEN": "x", "LLM_API_KEY": "x"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.chdir(tmp_path)
    s = Settings(  # type: ignore[call-arg]
        llm_fallback_model="local", llm_fallback_base_url="http://localhost:11434/v1"
    )
    assert s.endpoint_params("https://openrouter.ai/api/v1")["usage_accounting"] is True
    assert s.endpoint_params("http://localhost:11434/v1")["usage_accounting"] is False
    # LLM_BASE_URL pointing elsewhere: "native" for provider prefs, but never usage accounting
    s2 = Settings(llm_base_url="https://api.example.com/v1")  # type: ignore[call-arg]
    assert s2.endpoint_params(s2.llm_base_url)["usage_accounting"] is False
    # the request body
    c = LLMClient(base_url=server.url, api_key="k", model="m", usage_accounting=True)
    plain = LLMClient(base_url=server.url, api_key="k", model="m", reasoning=None)
    await c.complete([{"role": "user", "content": "x"}])
    await plain.complete([{"role": "user", "content": "x"}])
    bodies = server.requests
    assert bodies[0]["usage"] == {"include": True} and "usage" not in bodies[1]
    await c.aclose()
    await plain.aclose()


async def test_fallback_answer_is_flagged():
    primary = FakeLLM([LLMError("x", cause=TimeoutError())], model="p")
    fb = FakeLLM(["ok"], model="fb")
    chat = ResilientChat(primary, fallback=fb, retries=0)
    with telemetry.summon("question", GUILD, CHAN_A) as ev:
        assert await chat.complete([{"role": "user", "content": "x"}]) == "ok"
    assert ev.fallback and ev.model == "fb"
    assert "fallback `fb`" in chat.status_line()


def test_error_kinds():
    class Status(Exception):
        status_code = 503

    assert LLMError("x", cause=Status()).kind == "llm_http_503"
    assert LLMError("x", cause=TimeoutError()).kind == "llm_timeout"
    assert LLMError("x", kind="llm_auth").kind == "llm_auth"


# ======================================================================== metrics math
def test_percentile_nearest_rank():
    assert percentile([], 50) is None
    assert percentile([5], 95) == 5
    vals = list(range(1, 101))  # 1..100
    assert percentile(vals, 50) == 50 and percentile(vals, 95) == 95
    assert percentile([30, 10, 20], 50) == 20 and percentile([30, 10, 20], 95) == 30


def ev(at, *, total=100, ttft=50, outcome="ok", kind="question", guild=GUILD, **kw):
    e = SummonEvent(kind=kind, guild_id=guild, channel_id=CHAN_A, total_ms=total, ttft_ms=ttft)
    e.outcome, e.at = outcome, at
    for k, v in kw.items():
        setattr(e, k, v)
    return e


def test_snapshot_latency_counts_and_cache_rate():
    m = Metrics()
    now = 1_764_000_000.0
    for i in range(1, 21):
        m.record(ev(now, total=i * 100, ttft=i * 10))
    m.record(ev(now, total=99_999, outcome="error:llm_timeout"))  # errors: no latency sample
    m.record(ev(now, kind="verdict", path="cached", total=5))
    m.record(ev(now, kind="verdict", path="skip", cost=0.5, prompt_tokens=10))
    m.record(ev(now, guild=GUILD + 1, total=1))  # another guild
    s = m.snapshot(GUILD, now)
    assert s.summons == 23 and s.by_outcome == {"ok": 22, "error": 1}
    assert s.errors == {"llm_timeout": 1}
    assert s.cache_hits == 1 and s.cache_eligible == 2
    # 22 ok samples: totals 5, 100, 100, 200 … 2000; ttfts 10 … 200 plus 50, 50
    assert s.p95_ms == 1900 and s.ttft_p50_ms == 90
    assert s.cost == 0.5 and s.prompt_tokens == 10
    assert m.snapshot(None, now).summons == 24


def test_memory_is_bounded_and_window_is_24h():
    m = Metrics(max_events=50)
    now = 1_764_000_000.0
    for i in range(500):
        m.record(ev(now + i))
    assert len(m) == 50
    m.record(ev(now + 500 + 86400 + 1))  # a day later: everything older falls out
    assert len(m) == 1 and m.snapshot(GUILD, now + 500 + 86400 + 1).summons == 1
    assert m.snapshot(GUILD, now + 3 * 86400).summons == 0


def test_rollups_split_at_midnight_utc():
    m = Metrics()
    midnight = 1_764_028_800.0  # 2025-11-25 00:00:00 UTC
    assert utc_day(midnight - 1) == "2025-11-24" and utc_day(midnight) == "2025-11-25"
    m.record(ev(midnight - 1, prompt_tokens=100, cost=0.01))
    m.record(ev(midnight + 1, prompt_tokens=7, outcome="refused:cooldown"))
    days = m.pending_for(GUILD)
    assert days["2025-11-24"]["prompt_tokens"] == 100 and days["2025-11-24"]["cost_usd"] == 0.01
    assert days["2025-11-25"] == {
        "summons": 1,
        "kind.question": 1,
        "outcome.refused": 1,
        "prompt_tokens": 7,
    }
    week = telemetry.sum_days(days, "2025-11-19")
    assert week["summons"] == 2 and week["prompt_tokens"] == 107
    assert telemetry.sum_days(days, "2025-11-25")["summons"] == 1


async def test_rollups_persist_across_restarts(tmp_path):
    path = str(tmp_path / "a.sqlite3")
    db = await Database.open(path)
    m = Metrics()
    midnight = 1_764_028_800.0
    m.record(ev(midnight - 1, completion_tokens=5))
    m.record(ev(midnight + 1, completion_tokens=6))
    assert await m.flush(db) > 0 and m.pending_for(GUILD) == {}
    m.record(ev(midnight + 2, completion_tokens=1))
    await m.flush(db)
    await db.close()
    db = await Database.open(path)  # a restart: nothing in memory
    rows = await db.daily_metrics(GUILD, "2025-11-24")
    assert rows["2025-11-24"]["completion_tokens"] == 5
    assert rows["2025-11-25"]["completion_tokens"] == 7 and rows["2025-11-25"]["summons"] == 2
    assert await db.daily_metrics(GUILD + 1, "2025-11-01") == {}
    await db.close()


async def test_failed_flush_keeps_the_deltas():
    m = Metrics()
    m.record(ev(1_764_000_000.0, prompt_tokens=3))

    class Broken:
        async def add_daily_metrics(self, deltas):
            raise OSError("disk full")

    with pytest.raises(OSError):
        await m.flush(Broken())
    assert m.pending_for(GUILD)["2025-11-24"]["prompt_tokens"] == 3


def test_finish_measures_total_time():
    clock = Clock(100.0)
    m = Metrics(monotonic=clock, clock=lambda: 1_764_000_000.0)
    with telemetry.summon("question", GUILD, CHAN_A, monotonic=clock) as e:
        clock.t += 2.5
        m.finish(e)
    assert e.total_ms == 2500 and e.at == 1_764_000_000.0


# ======================================================================== log format
def record(msg="hello %s", args=("x",), level=logging.WARNING, **extra):
    r = logging.LogRecord("arbiter.test", level, __file__, 1, msg, args, None)
    for k, v in extra.items():
        setattr(r, k, v)
    return r


def test_json_formatter_one_object_per_line():
    e = ev(1.0, prompt_tokens=12)
    r = record(e.line(), (), logging.INFO, fields=e.fields())
    out = logs.JsonFormatter().format(r)
    assert "\n" not in out
    obj = json.loads(out)
    assert {"ts", "level", "logger", "msg"} <= set(obj)
    assert obj["level"] == "INFO" and obj["logger"] == "arbiter.test"
    assert obj["event"] == "summon" and obj["prompt_tokens"] == 12 and obj["outcome"] == "ok"
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        r2 = record(exc_info=sys.exc_info())
    assert "Traceback" in json.loads(logs.JsonFormatter().format(r2))["exc"]


def test_log_format_setting(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    assert Settings().log_format == "text"  # type: ignore[call-arg]
    monkeypatch.setenv("LOG_FORMAT", " JSON ")
    assert Settings().log_format == "json"  # type: ignore[call-arg]
    monkeypatch.setenv("LOG_FORMAT", "xml")
    with pytest.raises(ValueError):
        Settings()  # type: ignore[call-arg]


def test_repeated_warnings_are_collapsed():
    clock = Clock(0.0)
    f = logs.RepeatFilter(window=60, clock=clock)
    assert f.filter(record())
    assert not f.filter(record()) and not f.filter(record())
    assert f.filter(record(args=("other",)))  # different args: its own line
    assert f.filter(record(level=logging.INFO))  # INFO is never collapsed
    clock.t = 61
    r = record()
    assert f.filter(r) and r.getMessage() == "hello x (2 similar suppressed)"


# ======================================================================== /arbiter status
async def test_status_is_compact_and_complete(bot):  # noqa: F811
    await seed(bot.db)
    bot.pipeline.arbiter.responses.append(verdict())
    await bot.on_message(FakeMessage(f"<@{BOT_ID}> who's right?"))
    for cid in range(500, 510):  # many watched channels
        await bot.db.watch_channel(cid, GUILD)
    it = FakeInteraction(perms=Perms(administrator=True, manage_guild=True))
    text = await bot.status_text(it.guild, viewer=None, here=CHAN_A)
    lines = text.splitlines()
    assert len(lines) <= 16, text
    assert lines[0].startswith("**Arbiter status** · ▶️ active · limits on · v")
    assert " · up " in lines[0]
    assert "Usage today: 1/200" in text
    assert "watching 11 channel(s) · here: watched" in text
    assert "Summons 24 h: 1 (verdict 1) · 1 ok" in text
    assert "Latency p50/p95: " in text and "Tokens today: 0 in / 0 out · 7 d: " in text
    assert "LLM: ✓ ok · no fallback" in text and "DB: ✓ writes ok" in text
    assert "Last backup: " in text and "…and 6 more channels" in text


async def test_status_survives_a_restart_via_rollups(bot):  # noqa: F811
    e = ev(telemetry.time.time(), prompt_tokens=1500, completion_tokens=40, cost=0.02)
    bot.metrics.record(e)
    await bot.flush_metrics()
    bot.metrics = Metrics()  # "restart": memory is empty
    text = await bot.status_text(SimpleNamespace(id=GUILD, get_channel_or_thread=lambda i: None))
    assert "Summons 24 h: none" in text
    assert "Tokens today: 1.5k in / 40 out · $0.02 · 7 d: 1.5k in / 40 out · $0.02" in text


async def test_status_hides_channels_the_admin_cannot_view(bot):  # noqa: F811
    hidden = SimpleNamespace(
        name="secret-mods", permissions_for=lambda m: SimpleNamespace(view_channel=False)
    )
    shown = SimpleNamespace(
        name="general", permissions_for=lambda m: SimpleNamespace(view_channel=True)
    )
    await bot.db.watch_channel(CHAN_B, GUILD)
    guild = SimpleNamespace(
        id=GUILD, get_channel_or_thread=lambda i: hidden if i == CHAN_B else shown
    )
    viewer = SimpleNamespace(id=5, guild_permissions=SimpleNamespace(administrator=False))
    text = await bot.status_text(guild, viewer=viewer, here=CHAN_B)
    assert "secret-mods" not in text and commands.HIDDEN_CHANNEL in text
    assert "#general" in text
    # unknown (uncached) channel: the stored name is only shown to administrators
    gone = SimpleNamespace(id=GUILD, get_channel_or_thread=lambda i: None)
    assert "🔒" in await bot.status_text(gone, viewer=viewer)
    admin = SimpleNamespace(id=6, guild_permissions=SimpleNamespace(administrator=True))
    assert "🔒" not in await bot.status_text(gone, viewer=admin)


async def test_status_command_passes_viewer_and_channel(bot):  # noqa: F811
    from .test_bot import cmd

    it = FakeInteraction(perms=Perms(administrator=True, manage_guild=True))
    await cmd(bot, "arbiter", "status").callback(it)
    assert "here: watched" in it.edits[-1]


def test_metrics_lines_render_errors_fallbacks_and_cost():
    m = Metrics()
    now = 1_764_000_000.0
    m.record(ev(now, total=800, ttft=300))
    m.record(ev(now, outcome="error:llm_http_503"))
    m.record(ev(now, outcome="refused:daily_cap"))
    m.record(ev(now, kind="verdict", fallback=True, total=4200, ttft=1500))
    lines = commands.metrics_lines(
        m.snapshot(GUILD, now),
        {"prompt_tokens": 120_000, "cached_tokens": 40_000, "completion_tokens": 8100},
        {"prompt_tokens": 2_500_000, "completion_tokens": 61_000, "cost_usd": 0.213},
    )
    assert lines[0] == (
        "Summons 24 h: 4 (question 3, verdict 1) · 2 ok · ⚠️ 1 failed (llm_http_503 1) · "
        "1 refused · 1 via fallback · verdict cache 0/1"
    )
    assert lines[1] == "Latency p50/p95: 800 ms / 4.2 s · first token 300 ms / 1.5 s"
    assert lines[2] == (
        "Tokens today: 120k in (33% cached) / 8.1k out · 7 d: 2.5M in / 61k out · $0.21"
    )


def test_formatters():
    assert commands.format_count(950) == "950" and commands.format_count(1234) == "1.2k"
    assert commands.format_count(34_567) == "35k" and commands.format_count(1.5e6) == "1.5M"
    assert commands.format_ms(None) == "—" and commands.format_ms(1500) == "1.5 s"
    assert commands.format_cost(0.0012) == "$0.0012" and commands.format_cost(0) == ""
    assert commands.format_duration(59) == "59 s" and commands.format_duration(3700) == "1 h 01 min"
    assert commands.format_duration(2 * 86400 + 7200) == "2 d 2 h"


# ======================================================================== review fixes (#25)
async def test_cancelled_flush_never_double_counts(tmp_path):
    """Shutdown cancels the metrics loop while its commit runs in aiosqlite's thread: the
    write must finish (shielded), not be retried by close()'s flush."""
    import asyncio
    import time as _t

    db = await Database.open(":memory:")
    m = Metrics()
    with telemetry.summon("question", GUILD, CHAN_A) as e:
        m.finish(e)
    orig = db.conn.commit

    def slow():
        _t.sleep(0.2)
        db.conn._conn.commit()

    db.conn.commit = lambda: db.conn._execute(slow)
    t = asyncio.create_task(m.flush(db))
    await asyncio.sleep(0.05)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    db.conn.commit = orig
    await m.flush(db)  # close(): waits for the write in progress, adds nothing twice
    rows = await db.daily_metrics(GUILD, "2000-01-01")
    assert [d["summons"] for d in rows.values()] == [1.0]
    await db.close()


async def test_failed_background_write_restores_deltas():
    import asyncio

    m = Metrics()
    m.record(ev(1_764_000_000.0, prompt_tokens=3))
    gate = asyncio.Event()

    class SlowBroken:
        async def add_daily_metrics(self, deltas):
            await gate.wait()
            raise OSError("disk full")

    t = asyncio.create_task(m.flush(SlowBroken()))
    await asyncio.sleep(0)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    gate.set()
    await asyncio.sleep(0.01)
    assert m.pending_for(GUILD)["2025-11-24"]["prompt_tokens"] == 3


def test_busy_guild_cannot_evict_another_guilds_events():
    m = Metrics(max_events=10, max_guilds=3)
    now = 1_764_000_000.0
    m.record(ev(now, guild=1))
    for i in range(100):
        m.record(ev(now + i, guild=2))
    assert m.snapshot(1, now + 100).summons == 1 and m.snapshot(2, now + 100).summons == 10
    for g in (3, 4):  # more guilds than remembered: the least recently active goes
        m.record(ev(now + 200, guild=g))
    assert m.snapshot(1, now + 200).summons == 0 and m.snapshot(2, now + 200).summons == 10
    assert len(m) == 12


def test_distinct_exceptions_under_one_message_are_not_collapsed():
    f = logs.RepeatFilter(clock=Clock(0.0))

    def exc_record(e):
        try:
            raise e
        except Exception:
            import sys

            return record("summon failed", (), logging.ERROR, exc_info=sys.exc_info())

    assert f.filter(exc_record(KeyError("a")))
    assert f.filter(exc_record(ZeroDivisionError("b")))
    assert not f.filter(exc_record(KeyError("a")))  # the same one again: collapsed


def test_suppressed_count_is_written_when_the_window_ends():
    import io

    clock = Clock(0.0)
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    f = logs.RepeatFilter(window=60, clock=clock, handler=h)
    h.addFilter(f)
    for _ in range(4):
        h.handle(record())
    assert buf.getvalue() == "WARNING hello x\n"
    clock.t = 61
    f.flush_expired()  # the message never recurs: the count still comes out
    assert buf.getvalue().splitlines()[-1] == "WARNING hello x (repeated 3× in the last 60 s)"
    f.flush_expired()
    assert len(buf.getvalue().splitlines()) == 2  # once
    # also on the next unrelated record
    for _ in range(3):
        h.handle(record(args=("y",)))
    clock.t = 200
    h.handle(record("other", ()))
    assert buf.getvalue().splitlines()[-2:] == [
        "WARNING hello y (repeated 2× in the last 60 s)",
        "WARNING other",
    ]


def test_json_formatter_never_fails():
    loop: dict = {}
    loop["self"] = loop
    r = record("m", (), logging.INFO, data=loop, fields={("a", 1): 1})
    obj = json.loads(logs.JsonFormatter().format(r))
    assert obj["msg"] == "m" and obj["format_error"] == "ValueError"
    bad = record("needs %d", ("not a number",))
    assert json.loads(logs.JsonFormatter().format(bad))["msg"] == "needs %d"


async def test_streams_closed_early_or_failing_are_counted(server):
    server.rules = [{"response": "a long answer streamed in chunks", "usage": USAGE}]
    c = LLMClient(base_url=server.url, api_key="k", model="m/primary", timeout=2)
    with telemetry.summon("verdict", GUILD, CHAN_A) as e:
        gen = c.stream([{"role": "user", "content": "x"}])
        assert await gen.__anext__()
        await gen.aclose()  # e.g. a cached verdict found from the header
    assert e.llm_calls == 1 and e.model == "m/primary" and e.ttft_ms is not None
    server.rules = [{"response": "x" * 400, "drop_after": 2}]
    with telemetry.summon("verdict", GUILD, CHAN_A) as e2, pytest.raises(LLMError):
        async for _ in c.stream([{"role": "user", "content": "x"}]):
            pass
    assert e2.llm_calls == 1
    await c.aclose()


async def test_shutdown_waits_briefly_for_summons_in_flight(bot):  # noqa: F811
    import asyncio

    done = []

    async def summon(delay):
        with bot._tracking_summon():
            await asyncio.sleep(delay)
            done.append(delay)

    quick = asyncio.create_task(summon(0.05))
    stuck = asyncio.create_task(summon(30))
    await asyncio.sleep(0)
    t0 = asyncio.get_running_loop().time()
    await bot.wait_for_summons(grace=0.3)
    assert done == [0.05] and asyncio.get_running_loop().time() - t0 < 1
    stuck.cancel()
    await asyncio.gather(quick, stuck, return_exceptions=True)
    assert not bot._summons
