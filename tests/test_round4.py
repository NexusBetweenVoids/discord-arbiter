"""Round-4 live findings (sha-5473ca4): verdict-cache on follow-ups, deleted threads, recall
timestamps, summary window bounded to the latest conversation."""

from __future__ import annotations

import pytest

from arbiter.pipeline import ALREADY_RULED, rejudge_hint

from . import long_fixture as lf
from .conftest import CHAN_A, GUILD
from .fakes.llm import FakeLLM
from .test_pipeline import Rec, answer_reply, make, req, seed_dispute, verdict_reply
from .test_robustness import _sel

STRONGEST = "what was the single strongest point for the winner? one line"
LONG_ANSWER = "\n".join(f"line {i}: " + "x" * 200 for i in range(6))


async def _verdict_count(db) -> int:
    rows = await db._fetchall("SELECT COUNT(*) AS n FROM verdicts")  # noqa: SLF001
    return rows[0]["n"]


# ---------------------------------------------------------------- 1. follow-ups vs cache
@pytest.mark.parametrize(
    "text,expected",
    [
        (STRONGEST, False),
        ("why?", False),
        ("what did Dex concede?", False),
        ("are you sure? judge it again", True),
        ("reconsider, Dex had a point", True),
        ("so who is right now?", True),
    ],
)
def test_rejudge_hint(text, expected):
    assert rejudge_hint(text) is expected


async def test_follow_up_on_verdict_never_gets_cached_verdict_selector_path(db, clock):
    """Live g-rapid-C: the follow-up came back as the old verdict "(already ruled)"."""
    msgs = await lf.seed(db)
    gpu = [str(i + 1) for i, m in enumerate(msgs) if lf.tags()[m.id] == "gpu"]
    sel = FakeLLM([_sel(gpu), _sel(gpu)])  # selector picks the same set both times
    arb = FakeLLM(
        [
            verdict_reply(winner="Priya", ids=gpu[:2], text="⚖️ Priya wins — value."),
            answer_reply(LONG_ANSWER, kind="verdict"),  # model even labels it a verdict
        ]
    )
    p = make(db, clock, sel, arb)
    v = await p.run(req("who won the GPU argument?"), Rec())
    await db.set_verdict_message(v.verdict_id, 4242)
    r = await p.run(req(STRONGEST, reply_to_bot_message_id=4242), Rec())
    assert r.kind == "answer" and ALREADY_RULED.strip() not in r.text
    assert r.text.count("\n") <= 2 and len(r.text) <= 450  # answer limits
    assert await _verdict_count(db) == 1  # no new verdict row
    assert "Answer the summoner's question" in arb.calls[1]["messages"][0]["content"]
    assert "previous_verdict" in arb.calls[1]["messages"][1]["content"]


async def test_follow_up_never_cached_in_skip_path(db, clock):
    await seed_dispute(db)
    arb = FakeLLM([verdict_reply(), verdict_reply(text="⚖️ Kim wins — she cited a source.")])
    p = make(db, clock, arbiter=arb)
    v = await p.run(req(), Rec())
    await db.set_verdict_message(v.verdict_id, 4243)
    r = await p.run(req("why?", reply_to_bot_message_id=4243), Rec())
    assert r.kind == "answer" and r.text == "⚖️ Kim wins — she cited a source."
    assert await _verdict_count(db) == 1


async def test_rejudge_follow_up_rules_again_without_cache(db, clock):
    await seed_dispute(db)
    arb = FakeLLM(
        [verdict_reply(), verdict_reply(winner="Bob", text="⚖️ Bob wins — on reflection.")]
    )
    p = make(db, clock, arbiter=arb)
    v = await p.run(req(), Rec())
    await db.set_verdict_message(v.verdict_id, 4244)
    r = await p.run(req("are you sure? judge it again", reply_to_bot_message_id=4244), Rec())
    assert r.kind == "verdict" and r.text == "⚖️ Bob wins — on reflection."
    assert await _verdict_count(db) == 2


async def test_clarified_continuation_never_cached(db, clock):
    await seed_dispute(db)
    arb = FakeLLM([verdict_reply(), verdict_reply(text="⚖️ Kim wins — fresh look.")])
    p = make(db, clock, arbiter=arb)
    await p.run(req(), Rec())
    r = await p.run(req("x — clarification: the pizza thing", clarified=True), Rec())
    assert r.kind == "verdict" and ALREADY_RULED.strip() not in r.text


async def test_plain_reask_still_cached(db, clock):
    await seed_dispute(db)
    arb = FakeLLM([verdict_reply(), verdict_reply()])
    p = make(db, clock, arbiter=arb)
    await p.run(req(), Rec())
    r = await p.run(req(), Rec())
    assert r.kind == "cached" and ALREADY_RULED.strip() in r.text


async def test_appeal_is_never_the_cached_verdict(db, clock):
    await seed_dispute(db)
    arb = FakeLLM([verdict_reply(), verdict_reply(winner="Bob", text="⚖️ Bob wins — soggy.")])
    p = make(db, clock, arbiter=arb)
    await p.run(req(), Rec())
    r = await p.appeal(GUILD, CHAN_A, 2, "Bob", "pineapple makes pizza soggy", Rec())
    assert r.kind == "verdict" and ALREADY_RULED.strip() not in r.text and "Bob wins" in r.text


# ---------------------------------------------------------------- 3. recall cites date + time
from zoneinfo import ZoneInfo  # noqa: E402

from arbiter import prompts  # noqa: E402
from arbiter.pipeline import PipelineConfig  # noqa: E402

from .conftest import NOW, msg  # noqa: E402


def test_recall_rendering_has_full_timestamps_and_spells_out_today():
    from datetime import datetime

    tz = ZoneInfo("Europe/Amsterdam")
    today = datetime.fromtimestamp(NOW, tz).date()
    r = prompts.render_messages(
        [msg("old", t=NOW - 400 * 86400, id=1), msg("new", t=NOW - 600, id=2)],
        {},
        tz,
        with_dates=True,
        today=today,
    )
    assert r.lines[0].startswith("#1 Sun 2024-10-20 18:00 ")
    assert r.lines[1].startswith("#2 today 16:50 ")


def test_recall_prompt_demands_date_and_time():
    sys = prompts.arbiter_system("recall")
    assert "date AND time" in sys and "today at 14:02" in sys
    assert "Never give a date without a" in sys


async def test_recall_payload_has_now_timezone_and_timed_excerpts(db, clock):
    from .test_pipeline import Pipeline

    await lf.seed(db)
    sel = FakeLLM(['{"keywords":["garage"],"phrases":[],"authors":[]}'])
    arb = FakeLLM([answer_reply("Today at 15:40 Bobby first suggested his garage.")])
    p = Pipeline(
        db,
        PipelineConfig(tz=ZoneInfo("Europe/Amsterdam")),
        selector=sel,
        arbiter=arb,
        clock=clock,
    )
    r = await p.run(req("when did Bobby first suggest his garage today?", mode="recall"), Rec())
    user = arb.calls[0]["messages"][1]["content"]
    assert '"timezone": "Europe/Amsterdam"' in user and '"now": ' in user
    assert "today 16:" in user  # excerpts carry HH:MM, today spelled out
    assert r.kind == "answer"
