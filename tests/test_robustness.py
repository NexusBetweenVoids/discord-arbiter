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
    assert out.endswith((".", '."', ".”", "?", "!", "…"))
    assert cut.startswith(out.rstrip("…"))


@pytest.mark.parametrize(
    ("text", "expected"),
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


# ---------------------------------------------------------------- 2. selector failures
from arbiter.pipeline import (  # noqa: E402
    SelectorError,
    extract_json_object,
    parse_selector_output,
)


def _sel(ids, intent="verdict"):
    return json.dumps(
        {"intent": intent, "topic": "gpu", "confidence": 0.9, "message_ids": ids, "aliases": {}}
    )


@pytest.mark.parametrize(
    "raw",
    [
        '```json\n{"intent":"verdict","message_ids":["1"]}\n```',
        'Here you go:\n```json\n{"intent":"verdict","message_ids":["1"]}\n```\nHope that helps {:}',
        '{"intent":"verdict","message_ids":["1"]}\n\nNote: picked the GPU messages {see above}.',
        'Sure! {not json} then {"intent":"verdict","message_ids":["1"]}',
    ],
)
def test_extract_json_tolerates_fences_and_trailing_text(raw):
    assert extract_json_object(raw)["message_ids"] == ["1"]


def test_selector_error_reasons_are_specific_and_content_free():
    with pytest.raises(SelectorError) as e:
        parse_selector_output('{"intent": "verdict", "message_ids": ["1", "2", "3')  # cut off
    assert e.value.reason.startswith("parse: invalid JSON")
    with pytest.raises(SelectorError) as e:
        parse_selector_output('{"intent": "vibes", "message_ids": "Priya said 9070 XT"}')
    assert "intent: literal_error" in e.value.reason and "message_ids" in e.value.reason
    assert "Priya" not in e.value.reason
    with pytest.raises(SelectorError) as e:
        parse_selector_output("")
    assert e.value.reason == "parse: empty response"


async def test_selector_retries_once_then_uses_selection(db, clock, caplog):
    msgs = await lf.seed(db)
    gpu = [str(i + 1) for i, m in enumerate(msgs) if lf.tags()[m.id] == "gpu"]
    truncated = _sel(gpu)[:120]  # JSON cut off by the token budget
    sel = FakeLLM([Resp(truncated, "length"), _sel(gpu)])
    arb = FakeLLM([verdict_reply(winner="Priya", ids=gpu[:3], text="⚖️ Priya wins — value.")])
    r = await make(db, clock, sel, arb).run(req("who won the GPU argument?"), Rec())
    assert r.selector_skipped is False and r.kind == "verdict"
    assert set(r.selected_ids) == {m.id for m in msgs if lf.tags()[m.id] == "gpu"}
    assert [c["reasoning_off"] for c in sel.calls] == [False, True]
    warn = [x.getMessage() for x in caplog.records if x.levelname == "WARNING"]
    assert any("selector attempt 1/2 failed: parse: invalid JSON" in w for w in warn)
    assert any("finish_reason=length" in w for w in warn)
    # no chat content in WARNING/INFO logs
    assert not any("9070" in x.getMessage() for x in caplog.records if x.levelno >= 20)


async def test_selector_http_error_reason_logged_then_fallback(db, clock, caplog):
    from arbiter.llm import LLMError

    class Upstream(Exception):
        status_code = 502

    await lf.seed(db)
    err = LLMError("⚠️ AI provider error, try again", cause=Upstream("bad gateway"))
    sel = FakeLLM([err, err])
    arb = FakeLLM([answer_reply("It's about GPUs.")])
    r = await make(db, clock, sel, arb).run(req("who's right?"), Rec())
    assert r.kind == "answer" and len(sel.calls) == 2
    warn = [x.getMessage() for x in caplog.records if x.levelname == "WARNING"]
    assert any("HTTP 502" in w and "falling back" in w for w in warn)


# ---------------------------------------------------------------- 3. multi-topic summaries
TOPIC_PROBES = {
    "gpu": "9070 XT",
    "lan": "community hall",
    "elden": "Messmer",
}


def _sees_all_topics(arb_call) -> bool:
    user = arb_call["messages"][1]["content"]
    return all(p in user for p in TOPIC_PROBES.values())


MULTI = (
    "GPU: Priya won on value (9070 XT); Dex conceded at 15:43.\n"
    "LAN: hall vs Bobby's garage; hall booked Sat 10–midnight.\n"
    "Elden Ring DLC: Sol won, Kenji admitted blessing 12.\n"
    "Deadlock queue tonight.\nline five\nline six is too many"
)


@pytest.mark.parametrize(("text", "mode"), [("summarize", "ask"), ("", "summary")])
async def test_summary_covers_every_topic_in_long_window(db, clock, text, mode):
    await lf.seed(db)
    sel = FakeLLM()  # must not be needed
    arb = FakeLLM([answer_reply(MULTI)])
    r = await make(db, clock, sel, arb).run(req(text, mode=mode), Rec())
    assert sel.calls == [] and _sees_all_topics(arb.calls[0])
    assert "cover ALL the" in arb.calls[0]["messages"][0]["content"]
    assert len(r.selected_ids) == len(lf.data()["messages"])
    # A long chat (~330 messages) gets more room than a short one: up to 12 lines, code-enforced.
    assert "max 12 lines" in arb.calls[0]["messages"][1]["content"]
    assert r.text.count("\n") == 5 and len(r.text) <= 1700


async def test_tldr_of_a_long_chat_may_take_a_few_lines(db, clock):
    await lf.seed(db)
    arb = FakeLLM([answer_reply("📝 " + MULTI)])
    r = await make(db, clock, FakeLLM(), arb).run(req("tldr"), Rec())
    assert _sees_all_topics(arb.calls[0])
    assert "max 6 lines" in arb.calls[0]["messages"][1]["content"]
    assert r.text.count("\n") == 5 and len(r.text) <= 1000


async def test_selector_summary_intent_uses_whole_window(db, clock):
    msgs = await lf.seed(db)
    lan = [str(i + 1) for i, m in enumerate(msgs) if lf.tags()[m.id] == "lan"]
    sel = FakeLLM([_sel(lan, intent="summary")])
    arb = FakeLLM([answer_reply(MULTI)])
    r = await make(db, clock, sel, arb).run(req("who won?"), Rec())
    assert len(sel.calls) == 1 and _sees_all_topics(arb.calls[0])
    assert len(r.selected_ids) == len(msgs)


async def test_summary_with_topic_is_narrowed_by_the_arbiter(db, clock):
    msgs = await lf.seed(db)
    sel = FakeLLM()  # up to SUMMARY_MAX_TOKENS would be too much for its short timeout
    arb = FakeLLM([answer_reply("LAN: hall booked Sat 10–midnight.")])
    r = await make(db, clock, sel, arb).run(req("", mode="summary", topic="LAN venue"), Rec())
    assert sel.calls == [] and '"topic": "LAN venue"' in _user(arb)
    assert "With a topic, cover only that" in arb.calls[0]["messages"][0]["content"]
    assert len(r.selected_ids) == len(msgs)


def _user(arb) -> str:
    return arb.calls[0]["messages"][1]["content"]


# ---------------------------------------------------------------- 4. recall routing
from arbiter import prompts  # noqa: E402
from arbiter.pipeline import recall_hint  # noqa: E402

from .conftest import NOW, msg  # noqa: E402

FIRST_Q = lf.data()["summons"][1]  # "when did someone first suggest a location for the LAN?"
PLAN = '{"keywords":["lan","location"],"phrases":[],"authors":[],"about_chat":true}'


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (FIRST_Q, "first"),
        ("who first said the 9070 XT was better?", "first"),
        ("when was the first time Bobby brought up his garage", "first"),
        ("when was the last time we did a LAN?", "last"),
        ("did anyone ever finish the Elden Ring DLC?", "last"),
        ("has anyone ever mentioned Deadlock", "last"),
        ("who won the GPU argument?", None),
        ("what did Bobs say he'd bring to game night?", None),
        ("summarize", None),
    ],
)
def test_recall_hint(text, expected):
    assert recall_hint(text) == expected


async def _seed_with_old_lan(db, *, old=True):
    await lf.seed(db)
    if old:
        await db.insert_messages(
            [
                msg(
                    "LAN location idea: my uncle's barn, booking it is free",
                    author=1001,
                    name="Dex",
                    t=NOW - 40 * 86400,
                    id=1,
                )
            ]
        )


def _skip(db, clock, sel, arb):
    # the live window had 384 messages; force the skip path (both limits raised, since the
    # selector runs when either is exceeded) to exercise its routing
    return make(db, clock, sel, arb, selector_skip_messages=10_000, selector_skip_tokens=1_000_000)


async def test_skip_path_first_question_with_older_match_goes_to_recall(db, clock):
    await _seed_with_old_lan(db)
    sel = FakeLLM([PLAN])
    arb = FakeLLM([answer_reply("12 Oct 2025 — Dex first suggested his uncle's barn.")])
    r = await _skip(db, clock, sel, arb).run(req(FIRST_Q), Rec())
    assert r.kind == "answer" and "barn" in r.text
    assert "search excerpts" in arb.calls[0]["messages"][0]["content"]  # recall answer prompt
    assert 1 in r.selected_ids and max(r.selected_ids) >= lf.FIRST_ID  # old + window hits


async def test_skip_path_first_question_without_older_history_answers_from_window(db, clock):
    await _seed_with_old_lan(db, old=False)
    first = lf.reply("first_location_answer")
    arb = FakeLLM([answer_reply(first)])
    sel = FakeLLM()
    r = await _skip(db, clock, sel, arb).run(req(FIRST_Q), Rec())
    assert sel.calls == [] and r.text == first


async def test_skip_path_last_time_prefers_window_match(db, clock):
    await _seed_with_old_lan(db)
    arb = FakeLLM([answer_reply("Today at 15:46, Wren confirmed the LAN booking.")])
    sel = FakeLLM()
    r = await _skip(db, clock, sel, arb).run(
        req("when was the last time someone talked about the LAN booking?"), Rec()
    )
    assert sel.calls == [] and r.text.startswith("Today")


async def test_selector_prompt_routes_past_questions_to_recall():
    assert "did anyone ever" in prompts.SELECTOR_SYSTEM
    assert "who first said" in prompts.SELECTOR_SYSTEM


async def test_selector_recall_intent_on_long_window(db, clock):
    await _seed_with_old_lan(db)
    sel = FakeLLM([_sel([], intent="recall"), PLAN])
    arb = FakeLLM([answer_reply("12 Oct 2025 — Dex first suggested his uncle's barn.")])
    r = await make(db, clock, sel, arb).run(req("who won the LAN location debate?"), Rec())
    assert r.kind == "answer" and len(sel.calls) == 2


# ---------------------------------------------------------------- 5. one-line clarify
from arbiter.pipeline import CLARIFY_DEFAULT, clarify_question  # noqa: E402


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (lf.data()["replies"]["clarify_with_trailing_text"], "🤔 What should I rule on?"),
        ("🤔 Rule on what — pizza or the movie?", "🤔 Rule on what — pizza or the movie?"),
        (
            "Which argument, GPUs or the LAN venue? Both look settled.",
            "🤔 Which argument, GPUs or the LAN venue?",
        ),
        ("🤔 What should I\nrule on? extra", "🤔 What should I rule on?"),
        ("I'm not sure what you want.", CLARIFY_DEFAULT),
        ("", CLARIFY_DEFAULT),
        ("?", CLARIFY_DEFAULT),
    ],
)
def test_clarify_question(raw, expected):
    assert clarify_question(raw) == expected


async def test_arbiter_clarify_is_just_the_question(db, clock):
    await seed_dispute(db)
    live = lf.data()["replies"]["clarify_with_trailing_text"]
    arb = FakeLLM([answer_reply(live, kind="clarify")])
    r = await make(db, clock, arbiter=arb).run(req(""), Rec())
    assert r.kind == "clarify" and r.text == "🤔 What should I rule on?"
    assert "describe the chat" in arb.calls[0]["messages"][0]["content"]
