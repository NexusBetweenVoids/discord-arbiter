"""Follow-ups after question-first went live: no verdict without a verdict header, and questions
about somebody's summary."""

from __future__ import annotations

import pytest

from arbiter import buttons
from arbiter.llm import LLMError
from arbiter.pipeline import keyword_intent

from .conftest import CHAN_A, NOW, msg
from .fakes.llm import FakeLLM, Resp
from .test_bot import BOT_ID, FakeMessage, bot, seed  # noqa: F401
from .test_pipeline import (
    Rec,
    answer_reply,
    make,
    req,
    seed_dispute,
    selector_reply,
    verdict_reply,
)
from .test_question_first_review import LATE_VERDICT

LATE = f"Here is my ruling:\n{LATE_VERDICT}\n⚖️ Dex wins on the facts."
SHOWN = "Here is my ruling:\nDex wins on the facts."


async def selector_ruling(db, clock, *replies, text="who's right?", **kw):
    """A ruling in a big window: the selector picks the dispute, the arbiter runs in mode
    "verdict"."""
    await seed_dispute(db, n_filler=150)
    arb = FakeLLM(list(replies))
    p = make(db, clock, FakeLLM([selector_reply()]), arb)
    r = await p.run(req(text, **kw), Rec())
    assert r.selector_skipped is False and "TASK: Rule on" in arb.calls[0]["messages"][0]["content"]
    return p, r


# ---------------------------------------------------------------- 1. no header, no verdict
@pytest.mark.parametrize(
    ("replies", "shown"),
    [
        ((LATE, LATE), SHOWN),
        ((LATE, LLMError("⚠️ down")), SHOWN),
        ((LATE, ""), SHOWN),
        ((LATE, Resp("Dex is", "length")), SHOWN),
        (("⚖️ Kim wins — better argument.", ""), "Kim wins — better argument."),
        (('⚖️ Kim wins.\n{"ids":[1,2]}', ""), "Kim wins."),
    ],
    ids=["late twice", "retry fails", "retry empty", "retry cut off", "no header", "only ids"],
)
async def test_selector_path_stores_nothing_without_a_verdict_header(db, clock, replies, shown):
    p, r = await selector_ruling(db, clock, *replies)
    assert (r.kind, r.text, r.verdict_id) == ("answer", shown, None)
    assert await db.last_verdict(CHAN_A) is None
    a = await p.appeal(1000, CHAN_A, 2, "Bob", "no!", Rec())
    assert a.kind == "info"  # nothing to appeal


async def test_a_rejudge_without_a_header_keeps_the_old_verdict(db, clock):
    p, first = await selector_ruling(db, clock, verdict_reply(), LATE, LATE)
    await db.set_verdict_message(first.verdict_id, 5151)
    r = await p.run(req("judge it again", reply_to_bot_message_id=5151), Rec())
    assert (r.kind, r.verdict_id) == ("answer", None)
    v = await db.last_verdict(CHAN_A)
    assert v is not None and v.id == first.verdict_id and v.winner == "Kim"


async def test_no_buttons_under_such_a_reply(bot, monkeypatch):  # noqa: F811
    await seed(bot.db)
    now = bot.pipeline.clock()
    await bot.db.insert_messages([msg(f"f {i}", author=3, t=now - 20 + i / 10) for i in range(150)])
    bot.pipeline.selector.responses.append(selector_reply())
    bot.pipeline.arbiter.responses += [LATE, LATE]
    views = []
    orig = buttons.safe_view_for

    async def spy(*a):
        views.append(await orig(*a))
        return views[-1]

    monkeypatch.setattr(buttons, "safe_view_for", spy)
    m = FakeMessage(f"<@{BOT_ID}> who's right?")
    await bot.on_message(m)
    assert m.log[-1][1] == SHOWN and views == [None]
    assert await bot.db.last_verdict(CHAN_A) is None


async def test_valid_headers_still_store_cache_rejudge_and_react(db, clock):
    p, first = await selector_ruling(db, clock, verdict_reply())
    v = await db.last_verdict(CHAN_A)
    assert first.kind == "verdict" and v is not None and (v.winner, v.losers) == ("Kim", [2])
    p.selector.responses.append(selector_reply())
    again = await p.run(req("who wins?"), Rec())
    assert again.kind == "cached" and again.verdict_id == first.verdict_id
    await db.set_verdict_message(first.verdict_id, 5151)
    p.arbiter.responses.append(verdict_reply(winner="Bob"))
    rejudged = await p.run(req("judge it again", reply_to_bot_message_id=5151), Rec())
    assert rejudged.kind == "verdict"
    clock.advance(3600)
    p.selector.responses.append(selector_reply())
    p.arbiter.responses.append(verdict_reply())
    reacted = await p.run(req("", ruling=True, reply_to_id=102), Rec())
    assert reacted.kind == "verdict"


BROKEN = {
    "single quotes": "{'kind': 'verdict', 'winner': 'Dex', 'losers': ['Mia']}\n⚖️ Dex wins.",
    "bare keys": '{kind: "verdict", winner: "Dex"}\n⚖️ Dex wins.',
    "curly quotes": "{“kind”: “verdict”, “winner”: “Dex”}\n⚖️ Dex wins.",
    "trailing comma": '{"kind":"verdict","winner":"Dex",}\n⚖️ Dex wins.',
    "missing brace": '{"kind":"verdict","winner":"Dex","losers":["Mia"]\n⚖️ Dex wins.',
    "capital key": '{"Kind":"verdict","Winner":"Dex"}\n⚖️ Dex wins.',
    "capital kind only": '{"Kind":"verdict","winner":"Dex"}\n⚖️ Dex wins.',
    "capital value": '{"kind":"Verdict","winner":"Dex"}\n⚖️ Dex wins.',
    "no kind": '{"winner":"Dex","losers":["Mia"]}\n⚖️ Dex wins.',
    "odd kind": '{"kind":["verdict"],"winner":"Dex"}\n⚖️ Dex wins.',
    "fenced": "```json\n{'kind': 'verdict'}\n```\n⚖️ Dex wins.",
    "no header": "⚖️ Dex wins.",
    "no header, bold": "**⚖️ Dex wins.**",
}


@pytest.mark.parametrize("n_filler", [0, 150], ids=["small", "big"])
@pytest.mark.parametrize("chunk", [1, 10_000])
@pytest.mark.parametrize("broken", BROKEN.values(), ids=list(BROKEN))
async def test_a_ruling_with_a_broken_header_is_retried_once(db, clock, broken, chunk, n_filler):
    await seed_dispute(db, n_filler=n_filler)
    sel = FakeLLM(default=selector_reply())
    arb = FakeLLM([broken, verdict_reply()], chunk=chunk)
    r = await make(db, clock, sel, arb).run(req("who's right?"), Rec())
    assert r.kind == "verdict" and r.text.startswith("⚖️ Kim wins") and len(arb.calls) == 2
    v = await db.last_verdict(CHAN_A)
    assert v is not None and v.winner == "Kim"
    # No better the second time: the first reply as an answer; a broken header makes no verdict.
    clock.advance(3600)
    for second in (broken.replace("Dex wins", "Dex won"), "", LLMError("⚠️ down")):
        arb = FakeLLM([broken, second], chunk=chunk)
        r = await make(db, clock, sel, arb).run(req("who's right?"), Rec())
        assert (r.kind, r.text.strip("*")) == ("answer", "Dex wins.") and len(arb.calls) == 2
    last = await db.last_verdict(CHAN_A)
    assert last is not None and last.id == v.id


@pytest.mark.parametrize("n_filler", [0, 150], ids=["small", "big"])
@pytest.mark.parametrize(
    "reply", [answer_reply("The Moon is bigger."), "There is no dispute here."]
)
async def test_a_plain_answer_is_not_retried(db, clock, reply, n_filler):
    await seed_dispute(db, n_filler=n_filler)
    arb = FakeLLM([reply])
    r = await make(db, clock, FakeLLM([selector_reply()]), arb).run(req("who's right?"), Rec())
    assert r.kind == "answer" and len(arb.calls) == 1


async def test_a_question_with_a_broken_header_is_not_retried(db, clock):
    await seed_dispute(db)
    arb = FakeLLM(["{'kind': 'answer'}\nAt eight."])
    r = await make(db, clock, arbiter=arb).run(req("when is dinner?"), Rec())
    assert (r.kind, r.text) == ("answer", "At eight.") and len(arb.calls) == 1


async def test_a_verdict_header_without_a_winner_is_a_split_call(db, clock):
    """Unchanged: stored, and with no clear loser every party may appeal (SPEC §4.4)."""
    _, r = await selector_ruling(db, clock, '{"kind":"verdict","winner":null}\n⚖️ Nobody wins.')
    v = await db.last_verdict(CHAN_A)
    assert r.kind == "verdict" and v is not None and (v.winner, v.losers) == (None, [])


# ---------------------------------------------------------------- 2. somebody's summary
@pytest.mark.parametrize(
    "text",
    [
        "where is the summary Kim posted?",
        "what was last week's recap about?",
        "do the summary notes mention the party?",
        "what's the recap Bob wrote like?",
        "does anyone have the summary Kim made?",
        "what's your summary missing?",
        "where's the recap that Kim wrote?",
        "what was the summary like?",
        "where is the summary Kim linked?",
    ],
)
async def test_questions_about_somebodys_summary(db, clock, text):
    assert keyword_intent(text) is None
    await db.insert_messages([msg("I posted the summary", t=NOW - 60, id=1)])
    arb = FakeLLM([answer_reply("Above.")])
    r = await make(db, clock, arbiter=arb).run(req(text), Rec())
    assert r.text == "Above." and "ANSWER unless" in arb.calls[0]["messages"][0]["content"]


@pytest.mark.parametrize(
    "text",
    [
        "what's the summary?",
        "what's the tldr of this chat",
        "what's the recap for today?",
        "what's the summary so far?",
        "what's the tl;dr here?",
        "what's last week's recap?",
        "what's the short summary please",
        "do a summary since monday",
        "what's the tldr? I was away",
        "where's today's recap, pls",
        "what's the tldr guys",
        "what's the tldr lol",
        "what's the tldr 😅",
        "what's the tldr then",
        "what's the tldr now?",
        "what's the tldr again?",
        "what is the tldr from yesterday",
        "what's the summary from today",
        "what's the summary on the boiler?",
        "what's the tldr on this argument?",
        "what's the summary about the boiler",
        "what's the recap in one line?",
        "what's the summary (short)?",
        "do the summary again",
        "what's the summary of what Kim posted?",
        "what's the tldr i was away",
    ],
)
def test_requests_for_a_summary(text):
    assert keyword_intent(text) in ("summary", "tldr")
