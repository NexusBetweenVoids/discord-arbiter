"""Findings of the independent review of the question-first change (2026-12-27)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from arbiter import messages, periods, telemetry
from arbiter.config import Settings
from arbiter.db import VerdictRecord
from arbiter.llm import LLMError
from arbiter.output import strip_scales
from arbiter.pipeline import keyword_intent
from arbiter.window import ruling_request

from .conftest import CHAN_A, GUILD, NOW, msg
from .fakes.llm import FakeLLM
from .test_pipeline import Rec, answer_reply, make, req, seed_dispute, selector_reply, verdict_reply
from .test_question_first import NEED, NO, busy, plan, seed_history

ANSWER = '{"kind":"answer","winner":null}'
SIGNAL = '{"kind": "need_history", "winner": null}'
LATE_VERDICT = '{"kind":"verdict","winner":"Dex","losers":["Mia"]}'


class Live(Rec):
    """Collects streamed partials; with :func:`streaming` every chunk is shown."""

    def __init__(self) -> None:
        super().__init__()
        self.partials: list[str] = []

    async def partial(self, text: str) -> None:
        self.partials.append(text)


def streaming(p):
    ticks = iter(range(100_000))
    p.monotonic = lambda: float(next(ticks) * 5)
    return p


# ---------------------------------------------------------------- B1: control JSON anywhere
@pytest.mark.parametrize("chunk", [1, 7, 1000])
@pytest.mark.parametrize(
    "reply",
    [
        f"I can't find that in the chat.\n{SIGNAL}",
        f"{ANSWER}\n{SIGNAL}",
        f"{ANSWER}\nI can't find that in the chat.\n{SIGNAL}",
        f"Sure: {SIGNAL}",
        f"{ANSWER}\nHm.\n```json\n{SIGNAL}\n```",
        f'{ANSWER}\nHm. {{"winner":null,"kind":"need_history"}} Searching.',
        f"{ANSWER}\n" + json.dumps(json.loads(SIGNAL), indent=2),
        f"{ANSWER}\nHm. {{'kind': 'need_history'}}",
    ],
)
async def test_need_history_is_honoured_anywhere(db, clock, reply, chunk):
    await seed_history(db)
    arb = FakeLLM([reply, answer_reply("Heron Point.")], chunk=chunk)
    live = Live()
    p = streaming(make(db, clock, FakeLLM([plan("campsite")]), arb))
    r = await p.run(req("which campsite did Ines pick?"), live)
    assert r.text == "Heron Point." and messages.SEARCHING_HISTORY in live.statuses
    for text in live.partials:
        assert "need_history" not in text and "{" not in text and "```" not in text, text


@pytest.mark.parametrize("chunk", [1, 7, 1000])
@pytest.mark.parametrize(
    ("reply", "shown"),
    [
        (f"{ANSWER}\nAt 20:40.\n{LATE_VERDICT}\n⚖️ Dex wins.", "At 20:40."),
        (f"At 20:40.\n{LATE_VERDICT}\n⚖️ Dex wins.", "At 20:40."),
        (f"{ANSWER}\n{ANSWER}\nAt 20:40.", "At 20:40."),
        (f'{ANSWER}\nAt 20:40. {{"kind": "need_his', "At 20:40."),
    ],
)
async def test_late_headers_are_never_shown_or_stored(db, clock, reply, shown, chunk):
    await seed_dispute(db)
    live = Live()
    p = streaming(make(db, clock, FakeLLM(), FakeLLM([reply], chunk=chunk)))
    r = await p.run(req("what time does the film start?"), live)
    assert (r.kind, r.text) == ("answer", shown)
    assert await db.last_verdict(CHAN_A) is None
    assert not any("kind" in t or "Dex" in t or "{" in t for t in live.partials)


async def test_late_verdict_header_is_not_stored_for_a_ruling_request_either(db, clock):
    await seed_dispute(db)
    reply = f"{ANSWER}\nNothing to rule on.\n{LATE_VERDICT}\n⚖️ Dex wins."
    arb = FakeLLM([reply, reply])  # a ruling was asked for: one retry
    r = await make(db, clock, arbiter=arb).run(req("who's right?"), Rec())
    assert (r.kind, r.text) == ("answer", "Nothing to rule on.")
    assert await db.last_verdict(CHAN_A) is None


async def test_signal_after_the_search_keeps_the_text(db, clock):
    """No search left: the reply's own words are used, without the signal."""
    await seed_history(db)
    arb = FakeLLM([NEED, f"{ANSWER}\nI can't see that here.\n{SIGNAL}"])
    sel = FakeLLM([plan("x", about_chat=False)])
    r = await make(db, clock, sel, arb).run(req("which campsite?"), Rec())
    assert r.text == "I can't see that here." and len(arb.calls) == 2


@pytest.mark.parametrize(
    "wanted",
    [
        '{"name": "Kim", "age": 3}',
        '{"kind": "fruit", "name": "apple"}',
        '{"kind": "summary", "title": "Trip", "days": 3}',
        "{ key points } and { winner takes all",
    ],
)
async def test_json_a_user_asked_for_is_kept(db, clock, wanted):
    await seed_dispute(db)
    live = Live()
    p = streaming(make(db, clock, arbiter=FakeLLM([f"{ANSWER}\nHere: {wanted}"])))
    r = await p.run(req("give me an example JSON object"), live)
    assert r.text == f"Here: {wanted}"


# ---------------------------------------------------------------- B2: defaults both images read
def test_question_defaults_mean_the_same_to_the_previous_image(monkeypatch, tmp_path):
    """The previous image reads QUESTION_*=0 as "no messages" and rejects an empty value, so the
    defaults are plain large numbers: no cap for either image."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    s = Settings()  # type: ignore[call-arg]
    assert s.question_max_msgs > 5000 and s.question_tone_msgs > 5000  # the window's row limit
    assert s.question_max_tokens > 10 * s.max_context_tokens


# ---------------------------------------------------------------- S1: periods and catch-ups
TZ = ZoneInfo("UTC")
MIDNIGHT = datetime(2025, 11, 24, tzinfo=TZ).timestamp()  # NOW: Monday 24 Nov 2025, 16:00
H, D = 3600.0, 86400.0


@pytest.mark.parametrize(
    ("text", "since", "until"),
    [
        ("what did I miss in the last 3 days?", NOW - 3 * D, None),
        ("summarise last week's chat", NOW - 7 * D, None),
        ("tldr 24h", NOW - D, None),
        ("tldr 3 days", NOW - 3 * D, None),
        ("tldr for 2 hours please", NOW - 2 * H, None),
        ("tldr since monday", MIDNIGHT, None),
        ("tldr since friday", MIDNIGHT - 3 * D, None),
        ("tldr since this morning", MIDNIGHT, None),
        ("tldr since 14:30", MIDNIGHT + 14.5 * H, None),
        ("tldr this morning", MIDNIGHT, MIDNIGHT + 12 * H),
        ("recap of last night", MIDNIGHT - 6 * H, MIDNIGHT + 6 * H),
        ("tldr last weekend", MIDNIGHT - 2 * D, MIDNIGHT),
        ("summarise the weekend", MIDNIGHT - 2 * D, MIDNIGHT),
        ("summarise the conversation yesterday", MIDNIGHT - D, MIDNIGHT),
        ("summarise friday's discussion", MIDNIGHT - 3 * D, MIDNIGHT - 2 * D),
        ("what happened yesterday?", MIDNIGHT - D, MIDNIGHT),
    ],
)
def test_more_natural_periods(text, since, until):
    p = periods.from_text(text, NOW, TZ)
    assert p is not None and (p.since, p.until, p.clamped) == (since, until, False)


def test_fourteen_days_is_clamped():
    p = periods.from_text("tldr last fourteen days", NOW, TZ)
    assert p is not None and p.clamped


@pytest.mark.parametrize(
    "text",
    [
        "what did I miss in the last 3 days?",
        "what did i miss",
        "what have I missed today?",
        "did I miss anything?",
        "catch me up please",
        "can you fill me in?",
    ],
)
def test_catch_up_phrases_are_summaries(text):
    assert keyword_intent(text) == "summary"


@pytest.mark.parametrize(
    "text",
    [
        "what did I miss on question 4?",
        # "what happened ...?" is left to the model (second review)
        "what happened here today?",
        "what happened in the last 3 hours?",
        "what's been going on since yesterday?",
        "did I miss the raid?",
        "what did Kim miss?",
        "what happened to Nico's bike last week?",
        "what happened in 1969?",
        "when did it happen?",
        "how do I catch a cold up north?",
        "what's going on with the boiler?",
        "how many days are in the last 3 months?",
        "do you miss me?",
    ],
)
def test_ordinary_questions_are_not_catch_ups(text):
    assert keyword_intent(text) is None


async def test_catch_up_with_a_period_covers_it(db, clock):
    await db.insert_messages([msg("two days old", t=NOW - 2 * D, id=1), msg("new", t=NOW - 9)])
    arb = FakeLLM([answer_reply("ok")])
    await make(db, clock, arbiter=arb).run(req("what did I miss in the last 3 days?"), Rec())
    assert "two days old" in arb.calls[0]["messages"][1]["content"]
    assert "TASK: Summarise" in arb.calls[0]["messages"][0]["content"]


@pytest.mark.parametrize("text", ["tldr since the wedding last year", "summarise the 3rd day"])
async def test_a_time_that_is_not_understood_states_the_span(db, clock, text):
    await seed_dispute(db)
    r = await make(db, clock, arbiter=FakeLLM([answer_reply("📝 ok")])).run(req(text), Rec())
    body, note = r.text.split("\n")
    assert body == "📝 ok" and note.startswith("(Covers ") and "15:5" in note


async def test_no_span_note_without_a_time(db, clock):
    await seed_dispute(db)
    r = await make(db, clock, arbiter=FakeLLM([answer_reply("📝 ok")])).run(req("tldr"), Rec())
    assert r.text == "📝 ok"


# ---------------------------------------------------------------- S2: what a verdict is based on
async def _crowd(db, n: int = 1000) -> None:
    """A dispute between Kim (1) and Bob (2) in a chat of 12 people."""
    await busy(db, n)
    await db.insert_messages(
        [
            msg("noise", author=20 + i % 10, name=f"Guest{i % 10}", t=NOW - 900 + i)
            for i in range(50)
        ]
    )
    await seed_dispute(db)


async def _stored(db) -> VerdictRecord:
    v = await db.last_verdict(CHAN_A)
    assert v is not None
    return v


async def test_failed_selector_asks_for_ids_and_uses_them(db, clock):
    await _crowd(db)
    ruling = json.dumps({"kind": "verdict", "winner": "Kim", "losers": ["Bob"]})
    sel = FakeLLM([LLMError("down"), LLMError("down")])

    def respond(messages):
        assert '{"ids":[<short ids>]}' in messages[0]["content"]
        lines = json.loads(messages[1]["content"].split("\n")[1])["messages"]
        ids = [ln[1:].split(" ")[0] for ln in lines if "pineapple" in ln]
        return f"{ruling}\n⚖️ Kim wins.\n" + json.dumps({"ids": ids})

    await make(db, clock, sel, FakeLLM([respond])).run(req(), Rec())
    v = await _stored(db)
    assert v.message_ids == [101, 102] and v.parties == [1, 2] and v.losers == [2]


@pytest.mark.parametrize("trailer", ["", '\n{"ids":["1-5000"]}'])
async def test_without_usable_ids_the_basis_is_the_named_parties(db, clock, trailer):
    await _crowd(db)
    ruling = json.dumps({"kind": "verdict", "winner": "Kim", "losers": ["Bob"]})
    sel = FakeLLM([LLMError("down"), LLMError("down")])
    await make(db, clock, sel, FakeLLM([f"{ruling}\n⚖️ Kim wins.{trailer}"])).run(req(), Rec())
    v = await _stored(db)
    assert v.parties == [1, 2] and v.losers == [2]
    assert len(v.message_ids) <= 200 and {101, 102, 103} <= set(v.message_ids)


async def test_a_basis_without_names_is_capped(db, clock):
    await _crowd(db)
    sel = FakeLLM([LLMError("down"), LLMError("down")])
    arb = FakeLLM(['{"kind":"verdict","winner":null}\n⚖️ Someone wins.'])
    await make(db, clock, sel, arb).run(req(), Rec())
    assert len((await _stored(db)).message_ids) <= 200


async def test_the_loser_keeps_the_appeal_when_only_the_winner_is_named(db, clock):
    await seed_dispute(db)
    arb = FakeLLM(['{"kind":"verdict","winner":"Kim"}\n⚖️ Kim wins.'])
    await make(db, clock, arbiter=arb).run(req(), Rec())
    assert (await _stored(db)).losers == [2]


# ---------------------------------------------------------------- S3: honest, bounded detours
async def test_nothing_searched_is_not_called_a_history_search(db, clock):
    await seed_history(db)
    sel = FakeLLM([plan("x", about_chat=False)])
    r = await make(db, clock, sel, FakeLLM([NEED, NEED])).run(req("which campsite?"), Rec())
    assert r.text != messages.RECALL_NOTHING and "recent messages" in r.text


async def test_a_rejected_verdict_does_not_use_up_the_search(db, clock):
    await seed_history(db)
    sel = FakeLLM([NO, plan("campsite")])
    arb = FakeLLM([verdict_reply(), NEED, answer_reply("Heron Point.")])
    r = await make(db, clock, sel, arb).run(req("which campsite did Ines pick?"), Rec())
    assert r.text == "Heron Point." and (len(arb.calls), len(sel.calls)) == (3, 2)


async def test_detours_are_bounded(db, clock):
    await seed_history(db)
    sel = FakeLLM([NO, plan("x", about_chat=False)], default="{}")
    arb = FakeLLM([verdict_reply()], default=NEED)
    await make(db, clock, sel, arb).run(req("which campsite?"), Rec())
    assert (len(arb.calls), len(sel.calls)) == (3, 2)


# ---------------------------------------------------------------- S4: topic without a period
@pytest.mark.parametrize("mode", ["tldr", "summary"])
async def test_topic_summary_never_sends_the_window_to_the_selector(db, clock, mode):
    await busy(db, 3000)
    sel, arb = FakeLLM(), FakeLLM([answer_reply("ok")])
    await make(db, clock, sel, arb).run(req("LAN", mode=mode, topic="LAN"), Rec())
    text = arb.calls[0]["messages"][1]["content"]
    assert sel.calls == [] and '"topic": "LAN"' in text and "chatter 0" in text


# ---------------------------------------------------------------- minor
@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("**⚖️ Dex wins**", "**Dex wins**"),
        ("> ⚖️ Dex wins", "> Dex wins"),
        ("Fine.\n⚖️ Dex wins", "Fine.\nDex wins"),
        ("⚖ Dex wins", "Dex wins"),
        ("React with ⚖️ to ask for a ruling.", "React with ⚖️ to ask for a ruling."),
    ],
)
def test_strip_scales_everywhere_a_line_starts(text, want):
    assert strip_scales(text) == want


@pytest.mark.parametrize(
    "text",
    [
        "who is right for the job?",
        "who's right handed here?",
        "who's right-handed?",
        "who's right behind you?",
        "was that a verdict?",
        "who won it in 2010, spain?",
    ],
)
def test_more_questions_that_ask_for_no_ruling(text):
    assert not ruling_request(text)


@pytest.mark.parametrize(
    "text",
    ["who's right here?", "who is correct on this", "who won this argument?", "give us a verdict"],
)
def test_more_requests_for_a_ruling(text):
    assert ruling_request(text)


async def test_a_summon_has_an_overall_time_limit(db, clock):
    """The first call is quick, the search hangs: the channel is freed with an honest line."""
    await seed_history(db)

    class Slow(FakeLLM):
        async def complete(self, *a, **kw):
            await asyncio.sleep(30)

    p = make(db, clock, Slow(), FakeLLM([NEED]), summon_deadline_seconds=0.2)
    with telemetry.summon("question", GUILD, CHAN_A) as ev:
        r = await asyncio.wait_for(p.run(req("which campsite?"), Rec()), 5)
    assert r.kind == "error" and "took too long" in r.text and "recent messages" in r.text
    assert ev.outcome == "error:summon_timeout"


async def test_the_time_limit_covers_a_slow_answer_too(db, clock):
    await seed_dispute(db)

    class Slow(FakeLLM):
        async def stream(self, *a, **kw):
            await asyncio.sleep(30)
            yield ""

    p = make(db, clock, FakeLLM(), Slow(), summon_deadline_seconds=0.2)
    r = await asyncio.wait_for(p.run(req("which campsite?"), Rec()), 5)
    assert r.kind == "error" and r.text == messages.LLM_TIMEOUT


async def test_selector_still_finds_the_dispute_for_a_ruling(db, clock):
    await seed_dispute(db, n_filler=150)
    sel, arb = FakeLLM([selector_reply(ids=("1", "2"))]), FakeLLM([verdict_reply()])
    r = await make(db, clock, sel, arb).run(req(), Rec())
    assert r.selected_ids == [101, 102] and len(sel.calls) == 1


async def test_what_did_i_miss_covers_a_day_not_just_the_latest_conversation(db, clock):
    await db.insert_messages(
        [msg(f"morning {i}", t=NOW - 20 * H + i, id=i + 1) for i in range(40)]
        + [msg(f"now {i}", t=NOW - 60 + i, id=500 + i) for i in range(40)]
    )
    arb = FakeLLM(default=answer_reply("ok"))
    p = make(db, clock, arbiter=arb)
    await p.run(req("what did I miss?"), Rec())
    assert "morning 0" in arb.calls[0]["messages"][1]["content"]
    await p.run(req("summarise"), Rec())
    assert "morning 0" not in arb.calls[1]["messages"][1]["content"]
