"""Live finding: "@Arbiter judge it again" replying to a verdict in a long conversation (selector
path) re-judged a DIFFERENT, more recent dispute. The selector wasn't told which verdict was
being re-judged, so follow-ups now reuse the previous verdict's messages."""

from __future__ import annotations

from zoneinfo import ZoneInfo

from arbiter import prompts
from arbiter.output import ANSWER, filter_output
from arbiter.pipeline import continue_dispute

from . import long_fixture as lf
from .conftest import CHAN_A, NOW, msg
from .fakes.llm import FakeLLM
from .test_pipeline import Rec, answer_reply, make, req, verdict_reply
from .test_robustness import _sel

UTC = ZoneInfo("UTC")


async def _gpu_verdict(db, clock, sel, arb, bot_msg=5151):
    """Seed the long conversation and rule on the GPU argument via the selector."""
    msgs = await lf.seed(db)
    tags = lf.tags()
    gpu = [str(i + 1) for i, m in enumerate(msgs) if tags[m.id] == "gpu"]
    elden = [str(i + 1) for i, m in enumerate(msgs) if tags[m.id] == "elden"]
    sel.responses[:0] = [_sel(gpu)]
    p = make(db, clock, sel, arb)
    v = await p.run(req("who won the GPU argument?"), Rec())
    assert v.kind == "verdict" and v.selector_skipped is False
    await db.set_verdict_message(v.verdict_id, bot_msg)
    gpu_ids = [m.id for m in msgs if tags[m.id] == "gpu"]
    assert v.selected_ids == gpu_ids
    return p, msgs, gpu_ids, elden


def _arbiter_saw(arb: FakeLLM, call: int) -> str:
    return arb.calls[call]["messages"][1]["content"]


async def test_rejudge_on_selector_path_reuses_previous_verdict_messages(db, clock):
    # If asked, the selector would pick the (more recent) Elden Ring argument.
    sel = FakeLLM()
    arb = FakeLLM(
        [
            verdict_reply(winner="Priya", text="⚖️ Priya wins — value."),
            verdict_reply(winner="Dex", text="⚖️ Dex wins — on reflection."),
        ]
    )
    p, msgs, gpu_ids, elden = await _gpu_verdict(db, clock, sel, arb)
    sel.responses.append(_sel(elden))
    r = await p.run(req("judge it again", reply_to_bot_message_id=5151), Rec())
    assert len(sel.calls) == 1  # the selector was not asked again
    assert r.kind == "verdict" and r.text == "⚖️ Dex wins — on reflection."
    assert r.selected_ids == gpu_ids
    seen = _arbiter_saw(arb, 1)
    by_id = {m.id: m for m in msgs}
    tags = lf.tags()
    elden_only = [m.content for m in msgs if tags[m.id] == "elden"]
    assert any(prompts.escape_untrusted(by_id[i].content) in seen for i in gpu_ids)
    assert not any(prompts.escape_untrusted(c) in seen for c in elden_only)
    # Re-judge bypasses the verdict cache and records a fresh ruling on the same messages.
    v2 = await db.verdict_by_bot_message(CHAN_A, 5151)
    assert v2 is not None
    rows = await db._fetchall("SELECT COUNT(*) AS n FROM verdicts")
    assert rows[0]["n"] == 2


async def test_follow_up_question_on_selector_path_uses_previous_verdict(db, clock):
    sel = FakeLLM()
    arb = FakeLLM(
        [
            verdict_reply(winner="Priya", text="⚖️ Priya wins — value."),
            answer_reply("Price per frame was her strongest point."),
        ]
    )
    p, _, gpu_ids, elden = await _gpu_verdict(db, clock, sel, arb)
    sel.responses.append(_sel(elden))
    r = await p.run(req("what was the strongest point?", reply_to_bot_message_id=5151), Rec())
    assert len(sel.calls) == 1  # only the verdict's: a question needs no selector
    # The ruling and its messages are given, along with the whole window like any question.
    assert '"previous_verdict"' in _arbiter_saw(arb, 1)
    assert r.kind == "answer" and set(r.selected_ids) > set(gpu_ids)
    assert "Answer the summoner's question" in arb.calls[1]["messages"][0]["content"]


async def test_rejudge_excludes_deleted_messages_and_adds_later_replies(db, clock):
    sel = FakeLLM()
    arb = FakeLLM([verdict_reply(winner="Priya"), verdict_reply(winner="Dex")])
    p, _, gpu_ids, _ = await _gpu_verdict(db, clock, sel, arb)
    await db.delete_messages([gpu_ids[0]])
    clock.advance(30)
    later = msg("no, the 4070 is better value", author=1001, t=clock() - 10, reply_to=gpu_ids[-1])
    chain = msg("source?", author=1002, t=clock() - 5, reply_to=later.id)
    unrelated = msg("anyone up for elden tonight", author=1003, t=clock() - 4)
    await db.insert_messages([later, chain, unrelated])
    r = await p.run(req("rule again", reply_to_bot_message_id=5151), Rec())
    assert len(sel.calls) == 1 and r.kind == "verdict"
    assert r.selected_ids == [*gpu_ids[1:], later.id, chain.id]


async def test_rejudge_without_previous_messages_tells_selector_about_the_verdict(db, clock):
    sel = FakeLLM()
    arb = FakeLLM([verdict_reply(winner="Priya"), verdict_reply(winner="Dex")])
    p, _, gpu_ids, _ = await _gpu_verdict(db, clock, sel, arb)
    await db.delete_messages(gpu_ids)  # nothing of the old dispute left to reuse
    sel.responses.append(_sel(["1", "2"]))
    await p.run(req("judge it again", reply_to_bot_message_id=5151), Rec())
    assert len(sel.calls) == 2
    payload = sel.calls[1]["messages"][1]["content"]
    assert '"previous_verdict"' in payload and "who won the GPU argument?" in payload
    assert "Priya" in payload
    # A plain summon (no verdict being replied to) doesn't carry the key.
    assert '"previous_verdict"' not in sel.calls[0]["messages"][1]["content"]


def test_continue_dispute_follows_reply_chains_after_the_verdict():
    base = [msg("a", id=1, t=NOW - 100), msg("b", id=2, t=NOW - 90)]
    window = [
        *base,
        msg("before verdict reply", id=3, t=NOW - 80, reply_to=1),
        msg("after: reply", id=4, t=NOW + 1, reply_to=2),
        msg("after: reply to reply", id=5, t=NOW + 2, reply_to=4),
        msg("after: unrelated", id=6, t=NOW + 3),
    ]
    got = continue_dispute(base, window, after=NOW)
    assert [m.id for m in got] == [1, 2, 4, 5]


# ---------------------------------------------------------------- "(23:51–23:51)" cosmetic
def test_span_of_one_minute_is_a_single_time():
    one = prompts.render_messages([msg("x", id=1, t=NOW), msg("y", id=2, t=NOW + 5)], {}, UTC)
    assert "–" not in one.span and one.span
    two = prompts.render_messages([msg("x", id=1, t=NOW), msg("y", id=2, t=NOW + 600)], {}, UTC)
    assert "–" in two.span


def test_output_collapses_identical_time_range():
    assert filter_output("Kim said it (23:51–23:51).", ANSWER) == "Kim said it (23:51)."
    assert filter_output("based on 14:02-14:02", ANSWER) == "based on 14:02"
    assert filter_output("based on 14:02–15:40", ANSWER) == "based on 14:02–15:40"
    assert filter_output("at 3:05–13:05", ANSWER) == "at 3:05–13:05"
