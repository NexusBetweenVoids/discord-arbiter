"""Long-conversation findings (live run of sha-8da6d02): truncated/empty answers, selector
failures, multi-topic summaries, recall routing, one-line clarify questions."""

from __future__ import annotations

import json

import pytest

from arbiter.pipeline import (
    ARBITER_MAX_TOKENS,
    RETRY_BUDGET_FACTOR,
    trim_to_sentence,
)

from . import long_fixture as lf
from .conftest import CHAN_A
from .fakes.llm import FakeLLM, Resp
from .test_pipeline import Rec, answer_reply, make, req, seed_dispute, verdict_reply


# ---------------------------------------------------------------- 1. truncated / empty answers
def test_trim_to_sentence_on_the_recorded_fragment():
    cut = lf.reply("truncated_strongest_point")  # ended "…the multiplayer and indie exceptions"
    assert not cut.rstrip().endswith((".", "!", "?"))
    out = trim_to_sentence(cut)
    assert out.endswith((".", '."', ".”", "?", "!")) or out.endswith("…")
    assert cut.startswith(out.rstrip("…"))


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Sol wins. Priya conceded at 15:43 that wait", "Sol wins."),
        ('He said "fine." and then', 'He said "fine."'),
        ("3.5% gap for ~20% more money and", "3.5% gap for ~20% more money and…"),
        ("Bobby made the first suggestion, at", "Bobby made the first suggestion, at…"),
        ("", ""),
    ],
)
def test_trim_to_sentence(text, expected):
    assert trim_to_sentence(text) == expected


async def test_truncated_reply_is_retried_with_reasoning_off_and_more_budget(db, clock):
    await seed_dispute(db)
    cut = verdict_reply(text=lf.reply("truncated_strongest_point"))
    arb = FakeLLM([Resp(cut, "length", reasoning_tokens=900), verdict_reply()])
    r = await make(db, clock, arbiter=arb).run(req(), Rec())
    assert r.kind == "verdict" and r.text == "⚖️ Kim wins — better argument."
    first, second = arb.calls
    assert first["max_tokens"] >= ARBITER_MAX_TOKENS and first["reasoning_off"] is False
    assert second["reasoning_off"] is True
    assert second["max_tokens"] == first["max_tokens"] * RETRY_BUDGET_FACTOR


async def test_still_truncated_after_retry_is_trimmed_to_last_sentence(db, clock):
    await seed_dispute(db)
    text = (
        "⚖️ Sol wins. Priya conceded the core case at 15:43, which leaves Sol's position "
        "standing with only the"
    )
    arb = FakeLLM([Resp(verdict_reply(text=text), "length")] * 2)
    r = await make(db, clock, arbiter=arb).run(req(), Rec())
    assert r.kind == "verdict" and r.text == "⚖️ Sol wins."


async def test_empty_reply_from_reasoning_budget_is_retried(db, clock):
    """Live: '⚠️ I couldn't come up with an answer' and no verdict row."""
    await seed_dispute(db)
    arb = FakeLLM([Resp("", "length", reasoning_tokens=1200), verdict_reply()])
    r = await make(db, clock, arbiter=arb).run(req(), Rec())
    assert r.kind == "verdict" and await db.last_verdict(CHAN_A) is not None


async def test_header_only_reply_is_retried_then_errors_cleanly(db, clock):
    await seed_dispute(db)
    header_only = json.dumps({"kind": "verdict", "winner": "Kim", "ids": [1]})
    arb = FakeLLM([Resp(header_only, "length"), Resp(header_only, "length")])
    r = await make(db, clock, arbiter=arb).run(req(), Rec())
    assert r.kind == "error" and len(arb.calls) == 2
    assert await db.last_verdict(CHAN_A) is None


async def test_complete_reply_is_not_retried(db, clock):
    await seed_dispute(db)
    arb = FakeLLM([answer_reply("It's 42.")])
    r = await make(db, clock, arbiter=arb).run(req("what is it?"), Rec())
    assert r.text == "It's 42." and len(arb.calls) == 1
