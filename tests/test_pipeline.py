"""Pipeline: candidate window, selector skip/validation, verdict rules, cache, appeals, clarify,
verdicts-off mode, follow-ups on verdicts, streaming throttle. LLM mocked."""

from __future__ import annotations

import json
import re

import pytest

from arbiter import messages
from arbiter.llm import LLMError
from arbiter.pipeline import (
    ALREADY_RULED,
    EditThrottle,
    Pipeline,
    PipelineConfig,
    SelectorError,
    SummonRequest,
    header_state,
    keyword_intent,
    parse_header,
    parse_selector_output,
    should_skip_selector,
    trim_to_budget,
    validate_ids,
)

from .conftest import CHAN_A, GUILD, NOW, msg
from .fakes.llm import FakeLLM


class Rec:
    def __init__(self):
        self.statuses: list[str] = []
        self.partials: list[str] = []

    async def status(self, text):
        self.statuses.append(text)

    async def partial(self, text):
        self.partials.append(text)


def verdict_reply(winner="Kim", ids=(1, 2), text=None):
    header = json.dumps({"kind": "verdict", "winner": winner, "ids": list(ids)})
    return f"{header}\n{text or f'⚖️ {winner} wins — better argument.'}"


def answer_reply(text="It's 42.", kind="answer"):
    return json.dumps({"kind": kind, "winner": None, "ids": []}) + "\n" + text


def selector_reply(intent="verdict", ids=("1", "2"), confidence=0.9, aliases=None):
    return json.dumps(
        {
            "intent": intent,
            "topic": "pizza",
            "confidence": confidence,
            "message_ids": list(ids),
            "aliases": aliases or {},
        }
    )


async def seed_dispute(db, n_filler=0):
    await db.watch_channel(CHAN_A, GUILD)
    msgs = [
        msg("pineapple on pizza is great", author=1, name="Kim", t=NOW - 500, id=101),
        msg("pineapple is a crime", author=2, name="Bob", t=NOW - 400, id=102),
        msg(
            "fruit is fine on savoury food, see https://example.com/ham",
            author=1,
            name="Kim",
            t=NOW - 300,
            id=103,
        ),
    ]
    msgs += [
        msg(f"filler {i}", author=3, name="Lee", t=NOW - 200 + i * 0.01, id=200 + i)
        for i in range(n_filler)
    ]
    await db.insert_messages(msgs)
    return msgs


def make(db, clock, sel=None, arb=None, *, arbiter=None, **cfg):
    arb = arb or arbiter
    return Pipeline(
        db,
        PipelineConfig(**cfg),
        selector=sel or FakeLLM(),
        arbiter=arb or FakeLLM(),
        clock=clock,
    )


def req(text="who's right?", **kw):
    return SummonRequest(
        guild_id=GUILD, channel_id=CHAN_A, user_id=2, user_name="Bob", text=text, **kw
    )


# ---------------------------------------------------------------- pure helpers
@pytest.mark.parametrize(
    ("n", "tokens", "skip"),
    [
        (100, 10_000, True),  # at both limits -> skipped
        (100, 50_000, False),  # token limit exceeded -> selector runs
        (101, 10_000, False),  # message limit exceeded -> selector runs
        (101, 10_001, False),
        (5000, 9_000, False),
        (150, 150 * 15, False),  # 150 short messages -> selector runs
        (50, 12_000, False),  # 50 long messages (>10k tokens) -> selector runs
        (50, 50 * 15, True),  # 50 short messages -> skipped
        (0, 0, True),
    ],
)
def test_selector_skip_thresholds(n, tokens, skip):
    assert should_skip_selector(n, tokens, PipelineConfig()) is skip


def test_selector_json_validation():
    out = parse_selector_output(
        '```json\n{"intent":"verdict","confidence":"0.8","message_ids":[1,"#2"],"topic":null}\n```'
    )
    assert out.intent == "verdict" and out.confidence == 0.8 and out.message_ids == ["1", "2"]
    assert parse_selector_output('Sure! {"intent":"question","confidence":7}').confidence == 1.0
    for bad in (
        "not json",
        '{"intent":"destroy"}',
        '{"intent":"verdict","message_ids":"1,2"}',
        "[1,2]",
    ):
        with pytest.raises(SelectorError):
            parse_selector_output(bad)


def test_validate_ids_drops_unknown():
    assert validate_ids(["1", "#2", "99", "2", "x"], {"1": 101, "2": 102}) == [101, 102]


def test_parse_header():
    h, body = parse_header('{"kind":"verdict","winner":"Kim","ids":[1]}\n⚖️ Kim wins\nreason')
    assert h["winner"] == "Kim" and body == "⚖️ Kim wins\nreason"
    assert parse_header("⚖️ Kim wins") == (None, "⚖️ Kim wins")
    h, body = parse_header('```json\n{"kind":"answer"}\n```\nhello')
    assert h == {"kind": "answer"} and body == "hello"
    assert header_state("") == "pending"
    assert header_state('{"kind":') == "pending"
    assert header_state('{"kind":"x"}\n') == "complete"
    assert header_state("Kim wins") == "none"


def test_trim_to_budget_keeps_newest():
    newest_first = [msg("x" * 400, id=i) for i in range(10, 0, -1)]
    kept = trim_to_budget(newest_first, 250)
    assert [m.id for m in kept] == [9, 10]


def test_edit_throttle():
    t = EditThrottle(0.0, first_after=2.0, interval=1.5)
    assert not t.ready(1.9)
    assert t.ready(2.0)
    assert not t.ready(3.0)
    assert t.ready(3.6)
    assert t.edits == 2


# ---------------------------------------------------------------- candidate window
async def test_window_respects_hours_and_token_cap(db, clock):
    await db.insert_messages(
        [msg("old", t=NOW - 25 * 3600), *[msg("y" * 400, t=NOW - i) for i in range(1, 30)]]
    )
    p = make(db, clock, max_context_tokens=1000)
    w = await p.load_window(CHAN_A)
    assert all(m.content != "old" for m in w)
    assert 5 <= len(w) < 29
    assert w == sorted(w, key=lambda m: m.created_at)  # chronological


# ---------------------------------------------------------------- skipped selector path
async def test_small_window_skips_selector_and_returns_verdict(db, clock):
    await seed_dispute(db)
    sel, arb = FakeLLM(), FakeLLM([verdict_reply(ids=(1, 2))])
    rec = Rec()
    r = await make(db, clock, sel, arb).run(req(), rec)
    assert sel.calls == []  # call 1 skipped
    assert r.kind == "verdict" and r.selector_skipped and r.text.startswith("⚖️ Kim wins")
    assert set(r.selected_ids) == {101, 102}
    assert rec.statuses == ["🔍 Reading 3 messages…"]  # no "Deliberating…" on the skip path
    system = arb.calls[0]["messages"][0]["content"]
    assert "ANSWER unless it clearly asks" in system and "VERDICT RULES" in system
    v = await db.last_verdict(CHAN_A)
    assert v.winner == "Kim" and v.parties == [1, 2]
    assert next(s["text"] for s in v.snapshot) == "pineapple on pizza is great"


async def test_answer_has_no_winner_and_no_verdict_record(db, clock):
    await seed_dispute(db)
    arb = FakeLLM([answer_reply("Pineapple is a fruit.")])
    r = await make(db, clock, arbiter=arb).run(req("is pineapple a fruit?"), Rec())
    assert r.kind == "answer" and r.text == "Pineapple is a fruit."
    assert await db.last_verdict(CHAN_A) is None


async def test_missing_header_still_answers(db, clock):
    await seed_dispute(db)
    arb = FakeLLM(["Kim wins, obviously."])
    r = await make(db, clock, arbiter=arb).run(req(), Rec())
    assert r.kind == "answer" and r.text == "Kim wins, obviously."


async def test_output_is_filtered(db, clock):
    await seed_dispute(db)
    arb = FakeLLM(
        [
            verdict_reply(
                text="⚖️ @everyone Kim wins https://evil.test https://example.com/ham\nl2\nl3\nl4"
            )
        ]
    )
    r = await make(db, clock, arbiter=arb).run(req(), Rec())
    assert "@everyone" not in r.text and "evil" not in r.text
    assert "https://example.com/ham" in r.text  # in the source messages
    assert r.text.count("\n") == 2


async def test_arbiter_error_is_one_line(db, clock):
    await seed_dispute(db)
    arb = FakeLLM([LLMError("⚠️ AI provider timed out, try again")])
    r = await make(db, clock, arbiter=arb).run(req(), Rec())
    assert r.kind == "error" and r.text == "⚠️ AI provider timed out, try again"


# ---------------------------------------------------------------- selector path
async def test_large_window_runs_selector_and_sends_only_selected(db, clock):
    await seed_dispute(db, n_filler=150)
    sel = FakeLLM([selector_reply(ids=("1", "2", "3", "999"))])
    arb = FakeLLM([verdict_reply()])
    r = await make(db, clock, sel, arb, selector_skip_tokens=10).run(req(), Rec())
    assert len(sel.calls) == 1 and sel.calls[0]["json"] is True
    assert "filler 5" in sel.prompts[1]  # selector sees the whole window
    arb_user = arb.calls[0]["messages"][1]["content"]
    assert "filler" not in arb_user  # arbiter only sees the selection
    assert r.selected_ids == [101, 102, 103] and r.selector_skipped is False
    assert "exactly one winner" in arb.calls[0]["messages"][0]["content"]


async def test_invalid_selector_output_falls_back(db, clock):
    await seed_dispute(db, n_filler=150)
    sel = FakeLLM(['{"message_ids": "all of them"}'] * 2)
    arb = FakeLLM([verdict_reply()])
    r = await make(db, clock, sel, arb, selector_skip_tokens=10).run(req(), Rec())
    assert r.kind == "verdict"


async def test_selector_recall_intent_routes_to_recall(db, clock):
    await seed_dispute(db, n_filler=150)
    await db.insert_messages([msg("pineapple in March", author=1, t=NOW - 90 * 86400, id=7)])
    sel = FakeLLM(
        [
            selector_reply(intent="recall"),
            '{"keywords":["pineapple"],"phrases":[],"authors":[],"about_chat":true}',
        ]
    )
    arb = FakeLLM([answer_reply("12 Mar — Kim vs Bob; Kim won.")])
    r = await make(db, clock, sel, arb, selector_skip_tokens=10).run(
        req("who won the pineapple argument in March?"), Rec()
    )
    assert 7 in r.selected_ids and "in March" in arb.calls[0]["messages"][1]["content"]
    assert r.text.startswith("12 Mar") and len(sel.calls) == 2


# ---------------------------------------------------------------- verdict cache
async def test_verdict_cache_with_selector(db, clock):
    await seed_dispute(db, n_filler=150)
    sel = FakeLLM([selector_reply(), selector_reply()])
    arb = FakeLLM([verdict_reply()])
    p = make(db, clock, sel, arb, selector_skip_tokens=10)
    first = await p.run(req(), Rec())
    clock.advance(300)
    second = await p.run(req("so who wins?"), Rec())
    assert second.kind == "cached" and second.text.endswith(ALREADY_RULED)
    assert second.text.startswith(first.text.split("\n")[0])
    assert len(arb.calls) == 1  # no re-roll
    clock.advance(301)  # > 10 min after the verdict
    arb.responses.append(verdict_reply(winner="Bob"))
    sel.responses.append(selector_reply())
    third = await p.run(req(), Rec())
    assert third.kind == "verdict"


async def test_verdict_cache_when_selector_skipped(db, clock):
    await seed_dispute(db)
    arb = FakeLLM([verdict_reply(), verdict_reply(winner="Bob", text="⚖️ Bob wins")])
    p = make(db, clock, arbiter=arb)
    await p.run(req(), Rec())
    clock.advance(60)
    r = await p.run(req("who won?"), Rec())
    assert r.kind == "cached" and "Kim wins" in r.text and "Bob" not in r.text


async def test_cache_is_per_channel(db, clock):
    await seed_dispute(db)
    p = make(db, clock, arbiter=FakeLLM([verdict_reply()]))
    await p.run(req(), Rec())
    assert await p.find_cached_verdict(CHAN_A + 1, [101, 102]) is None


# ---------------------------------------------------------------- verdicts off
async def test_verdicts_off_with_selector(db, clock):
    await seed_dispute(db, n_filler=150)
    await db.set_verdicts_enabled(CHAN_A, False)
    sel = FakeLLM([selector_reply()])
    arb = FakeLLM()
    r = await make(db, clock, sel, arb, selector_skip_tokens=10).run(req(), Rec())
    assert r.text == messages.VERDICTS_OFF and arb.calls == []


async def test_verdicts_off_skip_path_never_records_verdict(db, clock):
    await seed_dispute(db)
    await db.set_verdicts_enabled(CHAN_A, False)
    arb = FakeLLM([verdict_reply()])
    r = await make(db, clock, arbiter=arb).run(req(), Rec())
    assert "Verdicts are DISABLED" in arb.calls[0]["messages"][0]["content"]
    assert r.kind == "answer" and await db.last_verdict(CHAN_A) is None


async def test_tldr_and_summary_modes(db, clock):
    await seed_dispute(db)
    arb = FakeLLM(
        [
            answer_reply("📝 Kim and Bob argue about pineapple.\nextra"),
            answer_reply("\n".join(f"line {i}" for i in range(9))),
        ]
    )
    p = make(db, clock, arbiter=arb)
    t = await p.run(req("", mode="tldr"), Rec())
    assert t.text == "📝 Kim and Bob argue about pineapple."
    s = await p.run(req("", mode="summary", topic="pizza"), Rec())
    assert s.text.count("\n") == 4
    assert "exactly 1 line, max 200 characters" in arb.calls[0]["messages"][1]["content"]
    assert '"topic": "pizza"' in arb.calls[1]["messages"][1]["content"]


async def test_tldr_with_empty_window(db, clock):
    r = await make(db, clock).run(req("", mode="tldr"), Rec())
    assert r.kind == "info" and "Nothing to summarise" in r.text


# ---------------------------------------------------------------- clarify flow
async def test_low_confidence_asks_to_clarify(db, clock):
    await seed_dispute(db, n_filler=150)
    sel = FakeLLM([selector_reply(intent="unclear", confidence=0.2)])
    arb = FakeLLM()
    p = make(db, clock, sel, arb, selector_skip_tokens=10)
    r = await p.run(req("settle this"), Rec())
    assert r.kind == "clarify" and r.text == messages.CLARIFY_RULING and arb.calls == []


async def test_clarified_summon_does_not_loop(db, clock):
    await seed_dispute(db, n_filler=150)
    sel = FakeLLM([selector_reply(intent="unclear", confidence=0.2)])
    arb = FakeLLM([answer_reply("Best guess answer.", kind="clarify")])
    p = make(db, clock, sel, arb, selector_skip_tokens=10)
    r = await p.run(req("x — clarification: the pizza thing", clarified=True), Rec())
    assert r.kind == "answer" and r.text == "Best guess answer."


async def test_arbiter_can_request_clarification_when_selector_skipped(db, clock):
    await seed_dispute(db)
    arb = FakeLLM([answer_reply("🤔 Rule on what — pizza or the movie?", kind="clarify")])
    r = await make(db, clock, arbiter=arb).run(req(""), Rec())
    assert r.kind == "clarify" and "pizza or the movie" in r.text


# ---------------------------------------------------------------- follow-ups on verdicts
async def test_reply_to_verdict_includes_verdict_and_its_messages(db, clock):
    await seed_dispute(db)
    arb = FakeLLM([verdict_reply(), answer_reply("Because Kim cited sources.")])
    p = make(db, clock, arbiter=arb)
    v = await p.run(req(), Rec())
    await db.set_verdict_message(v.verdict_id, 4242)
    await p.run(req("why?", reply_to_bot_message_id=4242), Rec())
    user = arb.calls[1]["messages"][1]["content"]
    assert "previous_verdict" in user and "Kim wins" in user


async def test_bot_messages_are_not_in_context(db, clock):
    await seed_dispute(db)
    arb = FakeLLM([answer_reply()])
    await make(db, clock, arbiter=arb).run(req(), Rec())
    assert 'previous_verdict": null' in arb.calls[0]["messages"][1]["content"]


# ---------------------------------------------------------------- appeals
async def _verdict(db, clock, p):
    await seed_dispute(db)
    r = await p.run(req(), Rec())
    assert r.kind == "verdict"
    return r


async def test_appeal_once_per_party_and_final(db, clock):
    arb = FakeLLM([verdict_reply(), verdict_reply(winner="Bob", text="⚖️ Bob wins — fair point.")])
    p = make(db, clock, arbiter=arb)
    await _verdict(db, clock, p)
    r = await p.appeal(GUILD, CHAN_A, 2, "Bob", "pineapple makes pizza soggy", Rec())
    assert r.kind == "verdict" and r.text.startswith("⚖️ Final ruling: ")
    assert "soggy" in arb.calls[1]["messages"][1]["content"]
    assert "APPEAL" in arb.calls[1]["messages"][0]["content"]
    again = await p.appeal(GUILD, CHAN_A, 2, "Bob", "again", Rec())
    assert "final" in again.text.lower() and len(arb.calls) == 2


async def test_second_appeal_by_same_party_refused(db, clock):
    arb = FakeLLM([verdict_reply(), verdict_reply(winner="Bob")])
    p = make(db, clock, arbiter=arb)
    v = await _verdict(db, clock, p)
    await p.appeal(GUILD, CHAN_A, 2, "Bob", "x", Rec())
    # Even targeting the original verdict directly, the reservation blocks a second appeal.
    assert not await db.record_appeal(v.verdict_id, 2)


async def test_appeal_only_by_party(db, clock):
    p = make(db, clock, arbiter=FakeLLM([verdict_reply()]))
    await _verdict(db, clock, p)
    r = await p.appeal(GUILD, CHAN_A, 77, "Rando", "I object", Rec())
    assert r.kind == "info" and r.text == messages.APPEAL_NOT_PARTY


async def test_appeal_without_verdict(db, clock):
    r = await make(db, clock).appeal(GUILD, CHAN_A, 2, "Bob", "", Rec())
    assert "no verdict" in r.text


async def test_failed_appeal_is_not_consumed(db, clock):
    arb = FakeLLM(
        [
            verdict_reply(),
            LLMError("⚠️ AI provider timed out, try again"),
            verdict_reply(winner="Bob"),
        ]
    )
    p = make(db, clock, arbiter=arb)
    await _verdict(db, clock, p)
    r1 = await p.appeal(GUILD, CHAN_A, 2, "Bob", "x", Rec())
    assert r1.kind == "error"
    r2 = await p.appeal(GUILD, CHAN_A, 2, "Bob", "x", Rec())
    assert r2.kind == "verdict"


async def test_appeal_refreshes_edits_and_keeps_deleted_marked(db, clock):
    """Open question 12: edits show their current text, deletes stay (marked)."""
    arb = FakeLLM([verdict_reply(ids=(1, 2, 3)), verdict_reply()])
    p = make(db, clock, arbiter=arb)
    await _verdict(db, clock, p)
    await db.update_message_content(101, "EDITED AFTER VERDICT")
    await db.delete_messages([103])
    await p.appeal(GUILD, CHAN_A, 2, "Bob", "", Rec())  # Kim won: Bob may appeal
    user = arb.calls[1]["messages"][1]["content"]
    assert "pineapple on pizza is great" not in user
    assert "Kim (edited): EDITED AFTER VERDICT" in user
    assert "Kim (deleted): fruit is fine" in user
    assert '"markers"' in user


async def test_deleted_messages_never_reach_ai(db, clock):
    await seed_dispute(db)
    await db.delete_messages([102])
    arb = FakeLLM([answer_reply()])
    await make(db, clock, arbiter=arb).run(req(), Rec())
    assert "pineapple is a crime" not in "\n".join(arb.prompts)


# ---------------------------------------------------------------- streaming
async def test_streaming_partials_are_throttled(db, clock):
    await seed_dispute(db)
    long_text = verdict_reply(text="⚖️ Kim wins — " + "because reasons " * 20)
    arb = FakeLLM([long_text], chunk=5)
    ticks = iter(i * 0.25 for i in range(10_000))
    p = Pipeline(
        db,
        PipelineConfig(),
        selector=FakeLLM(),
        arbiter=arb,
        clock=clock,
        monotonic=lambda: next(ticks),
    )
    rec = Rec()
    r = await p.run(req(), rec)
    assert r.kind == "verdict"
    assert rec.partials, "long generations stream"
    assert all("{" not in s for s in rec.partials)  # header never shown
    # chunks arrive every 0.25 s -> at most one edit per 1.5 s after the first 2 s
    n_chunks = len(long_text) // 5 + 1
    assert len(rec.partials) <= (n_chunks * 0.25 - 2) / 1.5 + 1


async def test_fast_generation_does_not_stream(db, clock):
    await seed_dispute(db)
    p = Pipeline(
        db,
        PipelineConfig(),
        selector=FakeLLM(),
        arbiter=FakeLLM([verdict_reply()]),
        clock=clock,
        monotonic=lambda: 0.0,
    )
    rec = Rec()
    await p.run(req(), rec)
    assert rec.partials == []


# ---------------------------------------------------------------- review fixes
def test_parse_multiline_and_fenced_headers():
    pretty = '{\n  "kind": "verdict",\n  "winner": "Kim",\n  "ids": [1, 2]\n}\n⚖️ Kim wins'
    h, body = parse_header(pretty)
    assert h == {"kind": "verdict", "winner": "Kim", "ids": [1, 2]} and body == "⚖️ Kim wins"
    h, body = parse_header('```json\n{\n "kind": "answer"\n}\n```\nhello')
    assert h == {"kind": "answer"} and body == "hello"
    assert header_state('{\n  "kind": "verdict",\n') == "pending"
    assert header_state('{\n  "kind": "verdict"\n}') == "complete"
    # a broken header is never shown to users
    h, body = parse_header('{\n  "kind": "verdict",\n  "winner": \n⚖️ Kim wins')
    assert h is None and body == "⚖️ Kim wins"


async def test_multiline_header_is_recorded_and_never_streamed(db, clock):
    await seed_dispute(db)
    arb = FakeLLM(
        [verdict_reply(text="⚖️ Kim wins — " + "because reasons " * 20)],
        chunk=3,
        multiline_headers=True,
    )
    ticks = iter(i * 0.25 for i in range(100_000))
    p = Pipeline(
        db,
        PipelineConfig(),
        selector=FakeLLM(),
        arbiter=arb,
        clock=clock,
        monotonic=lambda: next(ticks),
    )
    rec = Rec()
    r = await p.run(req(), rec)
    assert r.kind == "verdict" and r.text.startswith("⚖️ Kim wins") and "{" not in r.text
    assert rec.partials and all('"kind"' not in s and "{" not in s for s in rec.partials)
    assert (await db.last_verdict(CHAN_A)).winner == "Kim"


def test_prompt_header_format_is_one_line():
    from arbiter import prompts

    s = prompts.arbiter_system("verdict")
    line = next(ln for ln in s.splitlines() if '{"kind":"verdict"' in ln)
    header = line[line.index("{") : line.index("}") + 1]
    assert json.loads(header) == {"kind": "verdict", "winner": "Kim", "losers": ["Bob"]}
    trailer = next(ln for ln in s.splitlines() if ln.startswith('{"ids"'))
    assert trailer.endswith("]}")  # ids go on the trailing line


async def test_cache_requires_exact_message_set(db, clock):
    await seed_dispute(db, n_filler=150)
    sel = FakeLLM([selector_reply(ids=("1", "2")), selector_reply(ids=("1", "2", "3"))])
    arb = FakeLLM([verdict_reply(), verdict_reply(winner="Bob", text="⚖️ Bob wins")])
    p = make(db, clock, sel, arb, selector_skip_tokens=10)
    await p.run(req(), Rec())
    r = await p.run(req(), Rec())  # 2 of 3 overlap is not "the same set"
    assert r.kind == "verdict" and "Bob" in r.text


async def test_skip_path_cache_keyed_on_window_not_header_ids(db, clock):
    await seed_dispute(db)
    arb = FakeLLM([verdict_reply(ids=(1, 2)), verdict_reply(ids=(3,), winner="Bob")])
    p = make(db, clock, arbiter=arb)
    await p.run(req(), Rec())
    r = await p.run(req(), Rec())  # same window, different header ids -> still cached
    assert r.kind == "cached" and "Kim wins" in r.text
    await db.insert_message(msg("new point", author=2, name="Bob", t=NOW - 10, id=104))
    arb.responses.append(verdict_reply(winner="Bob", text="⚖️ Bob wins"))
    r = await p.run(req(), Rec())  # window changed -> new ruling
    assert r.kind == "verdict" and "Bob" in r.text


async def test_cached_verdict_not_returned_when_verdicts_off(db, clock):
    await seed_dispute(db)
    arb = FakeLLM([verdict_reply(), verdict_reply(text="Verdicts are off in this channel.")])
    p = make(db, clock, arbiter=arb)
    await p.run(req(), Rec())
    await db.set_verdicts_enabled(CHAN_A, False)
    r = await p.run(req(), Rec())
    assert r.kind == "answer" and "already ruled" not in r.text


async def test_appeal_prefix_respects_caps(db, clock):
    long = "x" * 440
    arb = FakeLLM([verdict_reply(), verdict_reply(text=f"⚖️ Bob wins {long}\nl2\nl3")])
    p = make(db, clock, arbiter=arb)
    await _verdict(db, clock, p)
    r = await p.appeal(GUILD, CHAN_A, 2, "Bob", "", Rec())
    assert r.text.startswith("⚖️ Final ruling: Bob wins")
    assert len(r.text) <= 450 and r.text.count("\n") <= 2


async def test_alias_slip_keeps_selector_result(db, clock):
    await seed_dispute(db, n_filler=150)
    bad_aliases = json.dumps(
        {
            "intent": "verdict",
            "confidence": 0.9,
            "message_ids": ["1", "2"],
            "aliases": {
                "abuse": [{"alias": "a" * 70, "user": 1, "reason": "r" * 99}],
                "new": [{"alias": "Bobby", "user": "u2", "message_id": 3}],
            },
        }
    )
    for raw in (bad_aliases, bad_aliases.replace('"aliases": {', '"aliases": null, "x": {')):
        sel = FakeLLM([raw])
        arb = FakeLLM([verdict_reply()])
        r = await make(db, clock, sel, arb, selector_skip_tokens=10).run(req("settle it"), Rec())
        assert r.selected_ids == [101, 102] and r.selector_skipped is False
        clock.advance(3600)


# ---------------------------------------------------------------- tldr/summary caps (intent)
LONG = "📝 " + "Kim and Bob argue about pineapple on pizza, " * 8


def _long_lines(n=8):
    return "\n".join(f"line {i}: " + "x" * 120 for i in range(n))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("tldr", "tldr"),
        ("TL;DR please", "tldr"),
        ("give me a tl;dr of the pizza thing", "tldr"),
        ("summarize", "summary"),
        ("summarise this", "summary"),
        ("quick summary?", "summary"),
        ("recap pls", "summary"),
        ("who's right?", None),
        ("tldrx", None),
    ],
)
def test_keyword_intent(text, expected):
    assert keyword_intent(text) == expected


async def test_skip_path_tldr_mention_gets_tldr_caps(db, clock):
    await seed_dispute(db)
    arb = FakeLLM([answer_reply(LONG + "\nsecond line")])
    r = await make(db, clock, arbiter=arb).run(req("tldr"), Rec())
    assert r.selector_skipped is True and r.kind == "answer"
    assert "\n" not in r.text and len(r.text) <= 200
    assert "TASK: A gist" in arb.calls[0]["messages"][0]["content"]
    assert "exactly 1 line, max 200 characters" in arb.calls[0]["messages"][1]["content"]


async def test_skip_path_summarize_mention_gets_summary_caps(db, clock):
    await seed_dispute(db)
    arb = FakeLLM([answer_reply(_long_lines())])
    r = await make(db, clock, arbiter=arb).run(req("summarize"), Rec())
    assert r.text.count("\n") <= 4 and len(r.text) <= 600
    assert "max 5 lines, max 600 characters" in arb.calls[0]["messages"][1]["content"]


async def test_auto_mode_honours_header_kind_caps(db, clock):
    await seed_dispute(db)
    arb = FakeLLM([answer_reply(LONG + "\nmore", kind="tldr")])
    r = await make(db, clock, arbiter=arb).run(req("what's going on here, in short?"), Rec())
    assert r.kind == "answer" and "\n" not in r.text and len(r.text) <= 200
    assert await db.last_verdict(CHAN_A) is None


async def test_header_kind_cannot_loosen_verdict_caps(db, clock):
    await seed_dispute(db, n_filler=150)
    sel = FakeLLM([selector_reply(intent="verdict")])
    arb = FakeLLM([answer_reply(_long_lines(), kind="summary")])
    r = await make(db, clock, sel, arb, selector_skip_tokens=10).run(req(), Rec())
    assert r.text.count("\n") <= 2 and len(r.text) <= 450


@pytest.mark.parametrize("intent", ["tldr", "summary"])
async def test_selector_path_intent_caps(db, clock, intent):
    await seed_dispute(db, n_filler=150)
    sel = FakeLLM([selector_reply(intent=intent)])
    arb = FakeLLM([answer_reply(_long_lines())])
    r = await make(db, clock, sel, arb, selector_skip_tokens=10).run(req(), Rec())
    # ~150 short messages: the middle size of arbiter.reply_limits
    lines, chars = (3, 550) if intent == "tldr" else (8, 1100)
    assert r.text.count("\n") + 1 <= lines and len(r.text) <= chars


async def test_selector_unsure_but_keyword_says_tldr(db, clock):
    await seed_dispute(db, n_filler=150)
    sel = FakeLLM([selector_reply(intent="unclear", confidence=0.1)])
    arb = FakeLLM([answer_reply(LONG)])
    r = await make(db, clock, sel, arb, selector_skip_tokens=10).run(req("tldr"), Rec())
    assert r.kind == "answer" and len(r.text) <= 200


async def test_selector_failure_falls_back_to_keyword_mode(db, clock):
    await seed_dispute(db, n_filler=150)
    sel = FakeLLM(["not json"] * 2)
    arb = FakeLLM([answer_reply(_long_lines())])
    r = await make(db, clock, sel, arb, selector_skip_tokens=10).run(req("summarize"), Rec())
    assert r.text.count("\n") <= 4 and len(r.text) <= 600


@pytest.mark.parametrize(("mode", "lines", "chars"), [("tldr", 1, 200), ("summary", 5, 600)])
@pytest.mark.parametrize("header_kind", ["answer", "verdict", "summary", "tldr"])
async def test_slash_commands_enforce_caps(db, clock, mode, lines, chars, header_kind):
    await seed_dispute(db)
    arb = FakeLLM([answer_reply(_long_lines(), kind=header_kind)])
    r = await make(db, clock, arbiter=arb).run(req("", mode=mode), Rec())
    assert r.kind == "answer"
    assert r.text.count("\n") + 1 <= lines and len(r.text) <= chars
    assert await db.last_verdict(CHAN_A) is None


async def test_reply_never_cites_internal_ids_or_starts_with_status_emoji(db, clock):
    await seed_dispute(db)
    arb = FakeLLM([verdict_reply(text="🔍 ⚖️ Kim wins — her link (#3) beat Bob's #2.")])
    r = await make(db, clock, arbiter=arb).run(req(), Rec())
    assert r.kind == "verdict"
    assert not re.search(r"#\d", r.text) and not r.text.startswith("🔍")
    assert r.text.startswith("⚖️ Kim wins")
    assert "cite the time" in arb.calls[0]["messages"][0]["content"]


# ---------------------------------------------------------------- alias duties in skip path
def header_reply(header, text):
    return json.dumps(header) + "\n" + text


async def test_skip_path_sends_alias_review_and_applies_header_feedback(db, clock):
    from arbiter.aliases import AliasStore, Candidate

    await seed_dispute(db)
    await db.upsert_member(GUILD, 1, "kim", "Kim")
    await db.upsert_member(GUILD, 2, "bob", "Bob")
    store = AliasStore(db)
    await store.observe(GUILD, Candidate("Kimmy", 1, 102, 2))
    header = {
        "kind": "verdict",
        "winner": "Kim",
        "ids": [1, 2],
        "aliases": {
            "confirm": [{"alias": "Kimmy", "user": "u2"}],  # u2 = Kim (u1 is the summoner)
            "new": [{"alias": "Bobster", "user": "u1", "message_id": 1}],
            "abuse": [{"alias": "Stinky", "user": "u1", "reason": "mocking"}],
        },
    }
    arb = FakeLLM([header_reply(header, "⚖️ Kim wins — better argument.")])
    r = await make(db, clock, arbiter=arb).run(req(), Rec())
    assert r.kind == "verdict" and r.selector_skipped is True
    system, user = (m["content"] for m in arb.calls[0]["messages"])
    assert "ALIAS DUTIES" in system
    assert '"alias_review"' in user and "Kimmy" in user and "u2: Kim" in user
    assert (await db.get_alias(GUILD, "kimmy", 1))["status"] == "confirmed"
    assert (await db.get_alias(GUILD, "bobster", 2))["status"] == "candidate"
    assert (await db.get_alias(GUILD, "stinky", 2))["status"] == "abuse"
    assert "aliases" not in r.text and "Kimmy" not in r.text


async def test_skip_path_malformed_alias_header_is_ignored(db, clock):
    await seed_dispute(db)
    for bad in ("nonsense", [1, 2], {"new": "x", "confirm": [{"alias": 5}]}, None):
        header = {"kind": "answer", "winner": None, "ids": [], "aliases": bad}
        arb = FakeLLM([header_reply(header, "It's 42.")])
        r = await make(db, clock, arbiter=arb).run(req("what is it?"), Rec())
        assert r.kind == "answer" and r.text == "It's 42."
    assert await db.list_aliases(GUILD, ["candidate", "confirmed", "abuse"]) == []


async def test_single_author_window_yields_ai_confirmable_candidate(db, clock):
    """Integration limitation: every message comes from one account (incl. the summon).
    The header path still records an AI-observed nickname as a candidate."""
    from arbiter.aliases import AliasStore

    await db.watch_channel(CHAN_A, GUILD)
    await db.upsert_member(GUILD, 2, "testbot", "Testbot")
    await db.insert_messages(
        [
            msg("Alice: Python is the best first language", author=2, name="Testbot", id=301),
            msg("Al, you're wrong, JS runs everywhere", author=2, name="Testbot", id=302),
            msg("Al: I'm right, beginners need readable code", author=2, name="Testbot", id=303),
        ]
    )
    header = {
        "kind": "verdict",
        "winner": "Testbot",
        "ids": [1, 2, 3],
        "aliases": {"new": [{"alias": "Al", "user": "u1", "message_id": "3"}]},
    }
    arb = FakeLLM(
        [
            header_reply(header, "⚖️ Testbot wins — readable code matters."),
            header_reply(
                {
                    "kind": "answer",
                    "ids": [],
                    "aliases": {"confirm": [{"alias": "Al", "user": "u1"}]},
                },
                "Still Python.",
            ),
        ]
    )
    p = make(db, clock, arbiter=arb)
    await p.run(req("who's right, Al or Bob?"), Rec())
    row = await db.get_alias(GUILD, "al", 2)
    assert row["status"] == "candidate" and row["source"] == "ai"
    clock.advance(3600)
    await p.run(req("and now?"), Rec())
    assert await AliasStore(db).injectable(GUILD, [2]) == {2: ["Al"]}
    assert "Al" in arb.calls[1]["messages"][1]["content"]
