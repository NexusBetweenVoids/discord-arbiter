"""Final review of the question-first change (e099412): small follow-ups."""

from __future__ import annotations

import pytest

from arbiter import messages, periods
from arbiter.llm import LLMError
from arbiter.pipeline import keyword_intent
from arbiter.trailer import split_control, visible_partial

from .conftest import CHAN_A, NOW, msg
from .fakes.llm import FakeLLM, Resp
from .test_pipeline import Rec, answer_reply, make, req, seed_dispute, verdict_reply
from .test_question_first import plan, seed_history
from .test_question_first_review import ANSWER, LATE_VERDICT, TZ, D

# ---------------------------------------------------------------- 1. malformed control objects
SIGNALS = [
    '{"kind":"need_history","search":"campsite"}',
    '{"query":{"q":"campsite"},"kind":"need_history"}',
    '{"Kind":"need_history","Winner":null}',
    '{"KIND":"NEED_HISTORY"}',
    "{“kind”: “need_history”, “winner”: null}",
    '{\\"kind\\":\\"need_history\\",\\"winner\\":null}',
    "{kind: need_history, search: campsite}",
    '{"kind":"need_history","search":"campsite",}',
    '{"kind":"need_history","search":"camp',
]


@pytest.mark.parametrize("signal", SIGNALS)
@pytest.mark.parametrize("chunk", [1, 10_000])
async def test_any_need_history_object_is_a_signal(db, clock, signal, chunk):
    await seed_history(db)
    arb = FakeLLM([f"I can't see that.\n{signal}", answer_reply("Heron Point.")], chunk=chunk)
    p = make(db, clock, FakeLLM([plan("campsite")]), arb)
    r = await p.run(req("which campsite did Ines pick?"), Rec())
    assert r.text == "Heron Point."


@pytest.mark.parametrize("signal", SIGNALS)
def test_they_are_never_shown_without_a_search_either(signal):
    kinds, text, _ = split_control(f"Hm. {signal}")
    assert kinds == ["need_history"] and text.strip() == "Hm."


@pytest.mark.parametrize("signal", [s for s in SIGNALS if "query" not in s])
def test_nor_while_they_are_typed(signal):
    for end in range(1, len(signal)):
        assert visible_partial(f"Hm. {signal[:end]}") == "Hm.", signal[:end]


@pytest.mark.parametrize(
    "text",
    [
        'Here: {"kind": "summary", "title": "Trip"} ok',
        'Here: {"Kind": "Fruit", "Name": "apple"} ok',
        "Here: {“name”: “Kim”} ok",
        'Here: {\\"name\\": \\"Kim\\"} ok',
        "Here: {kind: verdict, x: 1} ok",
        'Here: {"note": "kind: need_history"} ok',
        'Here: {"needs": "need_history"} ok',
    ],
)
def test_ordinary_json_is_left_alone(text):
    assert split_control(text) == ([], text, None)
    assert visible_partial(text) == text


# ---------------------------------------------------------------- 2. the late-header retry
@pytest.mark.parametrize(
    "second",
    ["", ANSWER, Resp(f"{ANSWER}\nDex is", "length"), LLMError("⚠️ down")],
    ids=["empty", "header only", "truncated", "error"],
)
async def test_a_failed_retry_keeps_the_first_readable_reply(db, clock, second):
    await seed_dispute(db)
    first = f"Here is my ruling:\n{LATE_VERDICT}\n⚖️ Dex wins on the facts."
    arb = FakeLLM([first, second])
    r = await make(db, clock, arbiter=arb).run(req("who's right?"), Rec())
    assert (r.kind, r.text) == ("answer", "Here is my ruling:\nDex wins on the facts.")
    assert len(arb.calls) == 2 and await db.last_verdict(CHAN_A) is None


async def test_a_good_retry_still_wins(db, clock):
    await seed_dispute(db)
    arb = FakeLLM([f"Here is my ruling:\n{LATE_VERDICT}\n⚖️ Dex wins.", verdict_reply()])
    r = await make(db, clock, arbiter=arb).run(req("who's right?"), Rec())
    assert r.kind == "verdict"


# ---------------------------------------------------------------- 3. asking for a summary
@pytest.mark.parametrize(
    ("text", "kind", "since"),
    [
        ("what's today's summary?", "summary", "today"),
        ("what's yesterday's recap?", "summary", "yesterday"),
        ("do the recap please", "summary", None),
        ("how about the tldr?", "tldr", None),
        ("does anyone have the tldr?", "tldr", None),
        ("what's your summary of the last 3 days?", "summary", "the last 3 days"),
        ("where's the summary of this week?", "summary", "this week"),
    ],
)
def test_genuine_summary_requests(text, kind, since):
    assert keyword_intent(text) == kind
    p = periods.from_text(text, NOW, TZ)
    assert (p.label if p else None) == since


@pytest.mark.parametrize(
    "text",
    [
        "did Kim read the summary?",
        "did anyone read the recap?",
        "what's Kim's summary about?",
        "does Kim like the recap?",
        "who has the tldr Kim wrote?",
        "how long is the summary?",
    ],
)
def test_questions_about_a_summary_stay_questions(text):
    assert keyword_intent(text) is None


# ---------------------------------------------------------------- 4. catch-ups and their time
@pytest.mark.parametrize(
    ("text", "days"),
    [
        ("what did I miss this past week?", 7),
        ("what did I miss these last 3 days?", 3),
        ("catch me up on the last 3 days", 3),
    ],
)
async def test_more_catch_up_periods(db, clock, text, days):
    await db.insert_messages(
        [msg("in", t=NOW - days * D + 60, id=1), msg("out", t=NOW - days * D - 60, id=2)]
    )
    r = await make(db, clock, arbiter=FakeLLM([answer_reply("ok")])).run(req(text), Rec())
    assert r.selected_ids == [1] and r.text == "ok"


@pytest.mark.parametrize("kind", ["summary", "tldr"])
async def test_a_summary_the_model_chose_states_its_span(db, clock, kind):
    await seed_dispute(db)
    text = "what happened here in the last 3 days?"
    assert keyword_intent(text) is None
    r = await make(db, clock, arbiter=FakeLLM([answer_reply("Pizza.", kind=kind)])).run(
        req(text), Rec()
    )
    body, note = r.text.split("\n")
    assert body == "Pizza." and note == messages.summary_span(
        "Mon 24 Nov 15:51", "Mon 24 Nov 15:55"
    )


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("what happened here in the last 3 days?", "answer"),
        ("what's going on?", "summary"),
        ("what's happening tonight?", "summary"),
        ("what happened in the last race?", "summary"),
    ],
)
async def test_no_span_without_a_past_time_or_a_summary(db, clock, text, kind):
    await seed_dispute(db)
    r = await make(db, clock, arbiter=FakeLLM([answer_reply("Pizza.", kind=kind)])).run(
        req(text), Rec()
    )
    assert r.text == "Pizza."
