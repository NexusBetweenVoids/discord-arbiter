"""The optional question caps (QUESTION_*, off by default since 2026-12): with the values used
until then, a question must never send the arbiter thousands of messages. The default, a
question with the whole window, is covered by tests/test_question_first.py.

Regression for the owner report (2026-11-30): "@Arbiter what's the capital of France?" in a
busy channel was answered with the most recent ~10k tokens (≈1,000+ short messages) of chat,
or with every message the selector named in a range like "1-3000". A standalone question now
gets a small tone slice, a question about the conversation a bounded recent slice, and the
selector paths are capped as well.
"""

from __future__ import annotations

import json

import pytest

from arbiter import telemetry
from arbiter.llm import LLMError
from arbiter.pipeline import Pipeline, PipelineConfig, SummonRequest
from arbiter.window import question_scope

from .conftest import CHAN_A, GUILD, NOW, msg
from .fakes.llm import FakeLLM

# The caps from before 2026-12; setting them must bring the old behaviour back.
CAPS = {"question_max_msgs": 100, "question_max_tokens": 8000, "question_tone_msgs": 10}
BUSY = 3000  # short messages in the last 24 h: a busy friend server


class Rec:
    def __init__(self) -> None:
        self.statuses: list[str] = []

    async def status(self, text: str) -> None:
        self.statuses.append(text)

    async def partial(self, text: str) -> None:
        pass


async def seed_busy(db, n: int = BUSY) -> None:
    await db.watch_channel(CHAN_A, GUILD)
    names = {1: "Kim", 2: "Bob", 3: "Lee"}
    span = 20 * 3600
    await db.insert_messages(
        [
            msg(
                f"lol {i}",
                author=1 + i % 3,
                name=names[1 + i % 3],
                t=NOW - span + i * span / n,
                id=100_000 + i,
            )
            for i in range(n)
        ]
    )


def answer(text: str = "Paris.") -> str:
    return json.dumps({"kind": "answer", "winner": None}) + "\n" + text


def selector(intent: str = "question", ids: tuple[str, ...] = ()) -> str:
    return json.dumps({"intent": intent, "topic": "t", "confidence": 0.9, "message_ids": list(ids)})


def sent_messages(arb: FakeLLM) -> list[str]:
    """Chat lines (``#<id> …``) in the arbiter call's data block."""
    user = arb.calls[-1]["messages"][1]["content"]
    body = user.split("\n", 1)[1].rsplit("\n", 2)[0]
    payload = json.loads(body[: body.rindex("}") + 1])
    return [ln for ln in payload["messages"] if ln.startswith("#")]


def make(db, clock, sel: FakeLLM, arb: FakeLLM, **cfg) -> Pipeline:
    return Pipeline(db, PipelineConfig(**{**CAPS, **cfg}), selector=sel, arbiter=arb, clock=clock)


def req(text: str, **kw) -> SummonRequest:
    return SummonRequest(
        guild_id=GUILD, channel_id=CHAN_A, user_id=2, user_name="Bob", text=text, **kw
    )


async def run(p: Pipeline, r: SummonRequest) -> tuple[telemetry.SummonEvent, Rec]:
    rec = Rec()
    with telemetry.summon("question", GUILD, CHAN_A) as ev:
        await p.run(r, rec)
    return ev, rec


# ---------------------------------------------------------------- the reported case
async def test_standalone_question_in_a_busy_channel_sends_only_a_tone_slice(db, clock):
    """Before: the selector ran over the whole 24 h window, named no messages (correct for a
    general question) and the pipeline fell back to the newest 10k tokens: ~1,000 messages."""
    await seed_busy(db)
    sel = FakeLLM([selector("question", ())])
    arb = FakeLLM([answer()])
    ev, rec = await run(make(db, clock, sel, arb), req("what's the capital of France?"))
    sent = sent_messages(arb)
    assert len(sent) <= 20
    assert sel.calls == []  # deterministic: no selector call for a standalone question
    assert ev.scope == "general" and ev.context_msgs == len(sent)
    assert "scope=general" in ev.line() and f"context_msgs={len(sent)}" in ev.line()
    assert not any(str(BUSY) in s or "1,000" in s for s in rec.statuses)


async def test_conversation_question_gets_a_bounded_recent_slice(db, clock):
    """Before: the selector named a range ("1-3000") and the arbiter got all 3,000."""
    await seed_busy(db)
    sel = FakeLLM([selector("question", ("1-3000",))])
    arb = FakeLLM([answer("Kim said lol.")])
    ev, _ = await run(make(db, clock, sel, arb), req("what did Kim say earlier?"))
    sent = sent_messages(arb)
    assert 0 < len(sent) <= 100
    assert ev.scope == "capped" and ev.context_msgs == len(sent)
    # the newest messages, not a random subset
    assert sent[-1].endswith(f"lol {BUSY - 1}")


async def test_question_caps_are_configurable(db, clock):
    await seed_busy(db)
    arb = FakeLLM([answer("Kim said lol.")])
    p = make(db, clock, FakeLLM(), arb, question_max_msgs=30)
    ev, _ = await run(p, req("what did Kim say earlier?"))
    assert len(sent_messages(arb)) == 30 and ev.context_msgs == 30
    arb2 = FakeLLM([answer()])
    p2 = make(db, clock, FakeLLM(), arb2, question_tone_msgs=3)
    await run(p2, req("what's the capital of France?"))
    assert len(sent_messages(arb2)) == 3
    # 0 = that cap is off
    arb3 = FakeLLM([answer()])
    p3 = make(db, clock, FakeLLM(), arb3, question_tone_msgs=0, question_max_msgs=0)
    await run(p3, req("what's the capital of France?"))
    assert 100 < len(sent_messages(arb3)) < BUSY  # QUESTION_MAX_TOKENS still applies


async def test_selector_question_with_a_huge_range_is_capped(db, clock):
    """The words ask for a ruling, but the selector decides it's a question and names
    everything; the arbiter still gets at most QUESTION_MAX_MSGS."""
    await seed_busy(db)
    sel = FakeLLM([selector("question", ("1-3000",))])
    arb = FakeLLM([answer("Yes.")])
    ev, _ = await run(make(db, clock, sel, arb), req("who's right?"))
    sent = sent_messages(arb)
    assert 0 < len(sent) <= 100
    assert ev.scope == "selector-question" and ev.path == "selector"


async def test_selector_question_without_ids_is_capped(db, clock):
    await seed_busy(db)
    sel = FakeLLM([selector("question", ())])
    arb = FakeLLM([answer("Yes.")])
    ev, _ = await run(make(db, clock, sel, arb), req("who's right?"))
    assert 0 < len(sent_messages(arb)) <= 100 and ev.scope == "selector-question"


async def test_selector_failure_falls_back_to_the_window_ceiling(db, clock):
    """A ruling whose selector call failed: the arbiter finds the dispute itself in the whole
    window, never more than MAX_CONTEXT_TOKENS (a slice could miss the dispute)."""
    await seed_busy(db)
    sel = FakeLLM([LLMError("down"), LLMError("down")])
    arb = FakeLLM([answer("⚖️ Nobody wins.")])
    p = make(db, clock, sel, arb, max_context_tokens=4000)
    ev, _ = await run(p, req("who's right?"))
    assert 100 < len(sent_messages(arb)) <= 4000 // 7 and ev.scope == "fallback"


async def test_verdict_keeps_the_selection_under_the_token_ceiling(db, clock):
    await seed_busy(db)
    sel = FakeLLM([selector("verdict", ("1-3000",))])
    arb = FakeLLM([answer("⚖️ Kim wins.")])
    p = make(db, clock, sel, arb, max_context_tokens=4000)
    ev, _ = await run(p, req("who's right?"))
    sent = sent_messages(arb)
    assert sum(len(s) // 4 + 1 for s in sent) <= 4000 * 2  # rendered lines carry names/times
    assert ev.scope == "window" and ev.context_msgs == len(sent)


async def test_small_channel_question_behaves_as_before(db, clock):
    """A quiet channel: a conversation question still sees every recent message."""
    await seed_busy(db, 40)
    arb = FakeLLM([answer("Kim said lol.")])
    ev, _ = await run(make(db, clock, FakeLLM(), arb), req("what did Kim say?"))
    assert len(sent_messages(arb)) == 40 and ev.scope == "window"


# ---------------------------------------------------------------- the classifier
@pytest.mark.parametrize(
    "text",
    [
        "what's the capital of France?",
        "how many moons does Jupiter have?",
        "Explain quantum tunnelling in one sentence",
        "can you convert 30 C to Fahrenheit?",
        "Why is the sky blue?",
    ],
)
def test_standalone_questions_are_general(text):
    assert question_scope(text, people=[["Kim", "kim_99"], ["Bob"]]) == "general"


@pytest.mark.parametrize(
    "text",
    [
        "what did Kim say earlier?",
        "what does this mean?",
        "what's he talking about?",
        "what were we discussing above?",
        "is that a real thing?",
        "what did kim mean?",
        "how old is <@123>?",
        "what was the link?",
        "who posted the video?",
        "who brought up the movie first?",
        "can you explain the joke?",
        "what's the plan for tonight?",
        "what time is the meeting tomorrow?",
        "what was my score?",
        "did you see the clip?",
        "what was the answer to the quiz?",
        "when is the raid?",
        "where are you from?",
    ],
)
def test_questions_about_the_chat_are_chat(text):
    assert question_scope(text, people=[["Kim", "kim_99"], ["Bob"]]) == "chat"


def test_one_person_under_two_names_is_not_a_dispute():
    assert question_scope("what did kim_99 say?", people=[["Kim", "kim_99"]]) == "chat"


def test_replying_to_a_message_makes_it_a_chat_question():
    assert question_scope("what's the capital of France?", replying=True) == "chat"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "who's right?",
        "who won the argument?",
        "settle this",
        "Kim or Bob?",
        "is vim better than emacs?",
        "so?",
        "why?",
        "thoughts?",
        "when did someone first mention pizza?",
        "did anyone ever say pineapple?",
        "judge it again",
        "what did I miss?",
        "what's going on?",
        "what happened here?",
        "what do you think about the chat?",
        "is that true?",
        "thoughts on what he said?",
    ],
)
def test_verdicts_and_vague_summons_keep_the_normal_path(text):
    assert question_scope(text, people=[["Kim", "kim_99"], ["Bob"]]) is None


# ---------------------------------------------------------------- the owner's concrete case
async def test_weather_question_after_a_large_backfill(db, clock):
    """Guild joined today with a large backfilled history: imported messages keep their real
    timestamps, so the last 24 h of the backfill (here ~1,400 messages) is the candidate
    window. Before: "Reading 1400 messages…", a selector call over all of them and ~1,000
    of them sent to the arbiter. Backfill older than the window must play no part at all."""
    await db.watch_channel(CHAN_A, GUILD)
    old = [  # weeks of imported history
        msg(f"old {i}", author=1 + i % 3, t=NOW - 30 * 86400 + i * 600, id=500_000 + i)
        for i in range(4000)
    ]
    recent = [  # the backfilled last day
        msg(f"hey {i}", author=1 + i % 3, t=NOW - 23 * 3600 + i * 59, id=600_000 + i)
        for i in range(1400)
    ]
    await db.insert_messages(old + recent)
    sel = FakeLLM([selector("summary", ("1-1400",))])  # a misclassifying selector, unused
    arb = FakeLLM([answer("Sunny, 18 °C.")])
    ev, rec = await run(
        make(db, clock, sel, arb), req("what's the weather like in Amsterdam today?")
    )
    sent = sent_messages(arb)
    assert sel.calls == [] and len(sent) <= 10
    assert ev.kind == "question" and ev.scope == "general" and ev.path == "skip"
    assert ev.window_msgs == len(sent) and rec.statuses[0] == f"🔍 Reading {len(sent)} messages…"
    assert not any("old " in s for s in sent)


async def test_chat_question_is_answered_not_ruled(db, clock):
    """A chat question must not turn into a verdict, even when the arbiter returns one."""
    await seed_busy(db)
    arb = FakeLLM([json.dumps({"kind": "verdict", "winner": "Kim"}) + "\n⚖️ Kim wins."])
    # The chat-blind check says the request asks for no ruling: answered instead.
    arb.responses.append(answer("Kim said lol."))
    p = make(db, clock, FakeLLM(['{"ruling": false}']), arb)
    r = await p.run(req("what did Kim say earlier?"), Rec())
    assert r.kind == "answer" and r.verdict_id is None and r.text == "Kim said lol."
    assert "Answer the summoner's question" in arb.calls[-1]["messages"][0]["content"]


def test_cap_tokens_keeps_the_pinned_dispute_first():
    from arbiter.pipeline import cap_tokens

    dispute = [msg("x" * 400, author=1, t=NOW - 900 + i, id=900 + i) for i in range(3)]
    later = [msg("y" * 400, author=2, t=NOW - 100 + i, id=950 + i) for i in range(10)]
    out = cap_tokens(dispute + later, 500, keep_first={m.id for m in dispute})
    assert [m.id for m in out[:3]] == [900, 901, 902] and len(out) == 4
    assert out[-1].id == 959  # then the newest reply that fits
    assert cap_tokens(later, 10_000) == later
