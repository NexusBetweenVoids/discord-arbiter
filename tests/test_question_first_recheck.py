"""Second review of the question-first change (recheck of aa415ca)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from arbiter import messages, periods
from arbiter.anthropic_llm import AnthropicClient
from arbiter.bot import ArbiterBot
from arbiter.config import Settings
from arbiter.llm import LLMError
from arbiter.pipeline import SUMMON_DEADLINE_SECONDS, keyword_intent
from arbiter.resilience import CircuitBreaker, ResilientChat
from arbiter.trailer import split_control, visible_partial

from .conftest import CHAN_A, NOW, msg
from .fakes.llm import FakeLLM
from .test_pipeline import Rec, answer_reply, make, req, seed_dispute, verdict_reply
from .test_question_first import busy, payload, plan, seed_history
from .test_question_first_review import ANSWER, LATE_VERDICT, SIGNAL, D, H, Live, streaming

TZ = ZoneInfo("UTC")
MONDAY = datetime(2025, 11, 24, tzinfo=TZ).timestamp()  # NOW is 16:00 that day


def at(day: int, hour: float) -> float:
    """``hour`` on the ``day``-th day after Monday 24 Nov 2025."""
    return MONDAY + day * D + hour * H


# ---------------------------------------------------------------- N1: only whole catch-ups
QUESTIONS = [
    "what's happening tonight?",
    "what's going on tonight",
    "what's happening this weekend?",
    "did I miss something, why is Kim mad?",
    "what happened in the last race?",
    "did I miss anything important about the exam?",
    "fill me in on why Kim is mad",
    "did I miss much at the party?",
    "what happened over the last season of f1?",
    "what did Kim say 3 days ago?",
    "what did we decide last week?",
    "what happened yesterday?",
    "what did I miss on friday's exam?",
    "catch me up on the boiler",
    "did Kim read the summary?",
    "who wrote the recap yesterday?",
    "what did Kim say in the summary?",
    "who summarised the book last week?",
]


@pytest.mark.parametrize("text", QUESTIONS)
async def test_questions_are_questions_with_the_whole_window(db, clock, text):
    await db.insert_messages(
        [
            msg("party at Kim's tonight at 8, bbq on Saturday", t=NOW - 22 * H, id=1),
            msg("cool", t=NOW - 60, id=2),
        ]
    )
    assert keyword_intent(text) is None
    sel, arb = FakeLLM(), FakeLLM([answer_reply("Kim's party at 8.")])
    r = await make(db, clock, sel, arb).run(req(text), Rec())
    assert r.text == "Kim's party at 8." and r.selected_ids == [1, 2]
    assert "ANSWER unless" in arb.calls[0]["messages"][0]["content"]


@pytest.mark.parametrize("text", QUESTIONS)
async def test_questions_in_an_empty_channel_never_say_nothing_to_summarise(db, clock, text):
    arb = FakeLLM(default=answer_reply("No idea."))
    r = await make(db, clock, FakeLLM(), arb).run(req(text), Rec())
    assert r.text == "No idea."


@pytest.mark.parametrize(
    ("text", "since"),
    [
        ("what did I miss?", NOW - D),
        ("hey, what have we missed here?", NOW - D),
        ("did I miss anything?", NOW - D),
        ("catch me up please", NOW - D),
        ("can you fill me in?", NOW - D),
        ("bring me up to speed!", NOW - D),
        ("what did I miss in the last 3 days?", NOW - 3 * D),
        ("catch me up since friday", MONDAY - 3 * D),
        ("what did I miss yesterday?", MONDAY - D),
        ("what did I miss today so far?", MONDAY),
    ],
)
async def test_whole_catch_ups_are_summaries(db, clock, text, since):
    await db.insert_messages([msg("before", t=since - 60, id=1), msg("after", t=since + 60, id=2)])
    arb = FakeLLM([answer_reply("ok")])
    r = await make(db, clock, arbiter=arb).run(req(text), Rec())
    assert r.selected_ids == [2] and "TASK: Summarise" in arb.calls[0]["messages"][0]["content"]


async def test_a_period_beyond_the_window_is_searched_for(db, clock):
    await seed_history(db)
    arb = FakeLLM(['{"kind":"need_history","winner":null}', answer_reply("Heron Point.")])
    p = make(db, clock, FakeLLM([plan("campsite")]), arb)
    r = await p.run(req("which campsite did we decide on last month?"), Rec())
    assert r.text == "Heron Point." and len(payload(arb, 0)["messages"]) >= 50


# ---------------------------------------------------------------- N2 / N4: the past, stated
ALL_NAMED = [
    "today", "yesterday", "tonight", "this morning", "this afternoon", "this evening",
    "last night", "the weekend", "this weekend", "last weekend", "since last monday",
    "since the weekend", "since midnight", "since 14:30", "this week", "monday", "sunday",
]  # fmt: skip


@pytest.mark.parametrize("phrase", ALL_NAMED)
def test_no_period_ever_starts_in_the_future_or_silently_late(phrase):
    for half_hours in range(7 * 48):
        now = MONDAY + half_hours * 1800 + 60
        p = periods.from_text(f"tldr {phrase}", now, TZ)
        assert p is not None, phrase
        assert p.since < now and (p.until is None or p.until > p.since)
        assert now - p.since <= 7 * D
        if p.since == now - 7 * D:
            assert p.clamped, (phrase, now)


@pytest.mark.parametrize(
    ("text", "now", "since", "until"),
    [
        ("tldr tonight", at(1, 0.5), at(0, 18), None),
        ("tldr this evening", at(1, 2), at(0, 18), None),
        ("tldr this evening", at(1, 20), at(1, 18), None),
        ("tldr this afternoon", at(1, 9), at(0, 12), at(0, 18)),
        ("tldr this afternoon", at(1, 15), at(1, 12), at(1, 18)),
    ],
)
def test_parts_of_the_day_are_the_most_recent_past_ones(text, now, since, until):
    p = periods.from_text(text, now, TZ)
    assert p is not None and (p.since, p.until) == (since, until)


@pytest.mark.parametrize(
    ("text", "now"), [("tldr last weekend", at(5, 16)), ("tldr since last monday", at(0, 16))]
)
async def test_a_start_moved_by_the_limit_is_stated(db, clock, text, now):
    clock.t = now
    await db.insert_messages([msg("hi", t=now - 6.9 * D, id=1)])
    assert periods.from_text(text, now, TZ).clamped  # type: ignore[union-attr]
    r = await make(db, clock, arbiter=FakeLLM([answer_reply("ok")])).run(req(text), Rec())
    note = r.text.split("\n")[1]
    start = datetime.fromtimestamp(now - 7 * D, TZ).strftime("%a %d %b %H:%M")
    assert start in note and "7 days" in note


@pytest.mark.parametrize("text", ["summarise March", "recap of may", "summary of 3 days in Rome"])
async def test_other_times_get_no_period_but_a_note(db, clock, text):
    await seed_dispute(db)
    assert periods.from_text(text, NOW, TZ) is None
    r = await make(db, clock, arbiter=FakeLLM([answer_reply("ok")])).run(req(text), Rec())
    assert r.text.split("\n")[1].startswith("(Covers ")


# ---------------------------------------------------------------- N3: deadlines fit together
class Trickle:
    """An Anthropic stream that only ever sends keep-alives."""

    def __init__(self) -> None:
        self.calls = 0
        self.messages = self
        self.beta = SimpleNamespace(messages=self)

    def stream(self, **kw):
        self.calls += 1
        return self

    async def __aenter__(self):
        return self._events()

    async def _events(self):
        while True:
            await asyncio.sleep(0.01)
            yield SimpleNamespace(type="ping")

    async def __aexit__(self, *exc):
        return None


async def test_a_trickling_provider_is_left_for_the_fallback(db, clock):
    await seed_dispute(db)
    sdk, breaker = Trickle(), CircuitBreaker(threshold=1)
    primary = AnthropicClient(
        api_key="", model="claude-opus-5-6", client=sdk, first_text_deadline=0.2
    )
    chat = ResilientChat(primary, fallback=FakeLLM([answer_reply("At 8.")]), breaker=breaker)
    r = await make(db, clock, arbiter=chat, summon_deadline_seconds=5).run(req("when?"), Rec())
    assert r.text == "At 8." and sdk.calls == 1 and breaker.state == "open"


def settings(monkeypatch, tmp_path, **env) -> Settings:
    monkeypatch.chdir(tmp_path)
    for k, v in {"DISCORD_TOKEN": "x", "LLM_API_KEY": "x", **env}.items():
        monkeypatch.setenv(k, v)
    return Settings()  # type: ignore[call-arg]


@pytest.mark.parametrize("provider", ["anthropic", "openrouter"])
@pytest.mark.parametrize("fallback", ["", "claude-sonnet-5-6"])
@pytest.mark.parametrize("explicit", ["", "300"])
async def test_call_deadlines_fit_inside_the_summon_limit(
    monkeypatch, tmp_path, provider, fallback, explicit
):
    env = {"LLM_PROVIDER": provider, "ANTHROPIC_API_KEY": "x", "LLM_REASONING": "low"}
    env |= {"LLM_FALLBACK_MODEL": fallback, "LLM_DEADLINE_SECONDS": explicit}
    b = ArbiterBot(settings(monkeypatch, tmp_path, **env), db=None)  # type: ignore[arg-type]
    try:
        total = b.pipeline.cfg.summon_deadline_seconds
        longest = b.arbiter_llm.deadline_for(50_000)
        assert longest < total and longest >= 100  # room for a large summary
        assert longest == 300 if explicit else total == SUMMON_DEADLINE_SECONDS
        first = b.arbiter_llm.first_text_deadline
        if fallback and not explicit:
            assert first is not None and 45 <= first < total / 2  # the fallback gets as long
        else:
            assert first is None
    finally:
        await b.arbiter_llm.aclose()


async def test_text_that_started_in_time_is_not_cut_by_the_first_text_deadline():
    class Slow(Trickle):
        async def _events(self):
            for part in ("a", "b", "c", "d"):
                delta = SimpleNamespace(type="text_delta", text=part)
                yield SimpleNamespace(type="content_block_delta", delta=delta)
                await asyncio.sleep(0.08)

    c = AnthropicClient(api_key="", model="m", client=Slow(), first_text_deadline=0.15)
    assert [x async for x in c.stream([{"role": "user", "content": "x"}])] == list("abcd")
    c = AnthropicClient(api_key="", model="m", client=Trickle(), first_text_deadline=0.05)
    with pytest.raises(LLMError):
        [x async for x in c.stream([{"role": "user", "content": "x"}])]


# ---------------------------------------------------------------- minor: control JSON
@pytest.mark.parametrize("chunk", [1, 7, 1000])
@pytest.mark.parametrize("posted", [SIGNAL, LATE_VERDICT])
async def test_a_quoted_control_object_is_no_signal(db, clock, posted, chunk):
    await seed_dispute(db)
    await db.insert_messages([msg(f"lol {posted}", author=5, name="Dex", t=NOW - 5, id=900)])
    arb = FakeLLM([f"{ANSWER}\nDex wrote {posted} at 14:02."], chunk=chunk)
    live, sel = Live(), FakeLLM()
    r = await streaming(make(db, clock, sel, arb)).run(req("what did Dex write?"), live)
    assert r.text == "Dex wrote (a JSON snippet) at 14:02." and sel.calls == []
    assert not any('"kind"' in t for t in live.partials)


@pytest.mark.parametrize(
    ("body", "want"),
    [
        ('The header is {"kind": and the rest follows. More text.', None),
        ("{why: 1 is odd. More text.", None),
        ('Nested {"a":{"kind":"answer"}} stays.', None),
        ("Yaml {kind: verdict, x: 1} stays. More.", None),
        ("Use { and } or just {", None),
        ('A {"kind": "need_history", "winner": null\nB', "A \nB"),
        ('A {"kind": "need_his', "A"),
        ('A {"kin', "A"),
        ("A {kind: need_history}", "A "),
        ("A {'kind': 'verdict', 'winner': 'Dex',} B", "A  B"),
    ],
)
def test_only_control_objects_are_cut(body, want):
    assert split_control(body)[1] == (body if want is None else want)


def test_partials_never_show_a_control_object_being_typed():
    for obj in (SIGNAL, LATE_VERDICT, "{'kind': 'need_history'}", "{kind: need_history}"):
        for end in range(1, len(obj)):
            assert visible_partial(f"Hm. {obj[:end]}") == "Hm.", obj[:end]


async def test_a_ruling_with_a_misplaced_header_is_asked_for_once_more(db, clock):
    await seed_dispute(db)
    late = f"Here is my ruling:\n{LATE_VERDICT}\n⚖️ Dex wins."
    arb = FakeLLM([late, verdict_reply()])
    r = await make(db, clock, arbiter=arb).run(req("who's right?"), Rec())
    assert r.kind == "verdict" and r.text.startswith("⚖️ Kim wins") and len(arb.calls) == 2
    # Still misplaced: shown as an answer, never stored; no further retry.
    clock.advance(3600)
    arb = FakeLLM([late, late])
    r = await make(db, clock, arbiter=arb).run(req("who's right?"), Rec())
    assert r.kind == "answer" and len(arb.calls) == 2
    v = await db.last_verdict(CHAN_A)
    assert v is not None and v.winner == "Kim"


async def test_a_misplaced_verdict_nobody_asked_for_is_not_retried(db, clock):
    await busy(db, 20)
    arb = FakeLLM([f"{ANSWER}\nAt 8.\n{LATE_VERDICT}\n⚖️ Dex wins."])
    r = await make(db, clock, arbiter=arb).run(req("when is dinner?"), Rec())
    assert r.text == "At 8." and json.dumps(messages.catalogue())
