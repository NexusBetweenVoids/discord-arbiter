"""Tl;dr / summary periods, token ceiling and the reply length that grows with the chat."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from arbiter import messages, periods, prompts
from arbiter.output import LIMITS_BY_KIND, limits_for
from arbiter.pipeline import MIN_MESSAGE_TOKENS, summary_budget
from arbiter.progress import DISCORD_MAX_CHARS
from arbiter.reply_limits import MEDIUM_TOKENS, SHORT_TOKENS
from arbiter.window import latest_bursts, message_tokens

from .conftest import CHAN_A, GUILD, NOW, msg
from .fakes.llm import FakeLLM
from .test_pipeline import Rec, answer_reply, make, req

UTC = ZoneInfo("UTC")
HOUR, DAY = 3600.0, 86400.0
MIDNIGHT = datetime(2025, 11, 24, tzinfo=UTC).timestamp()  # NOW is Mon 24 Nov 2025 16:00


async def seed_days(db, days: int = 6, per_day: int = 40) -> None:
    await db.watch_channel(CHAN_A, GUILD)
    await db.insert_messages(
        [
            msg(
                f"day{d} note {i}",
                author=1 + i % 3,
                t=NOW - d * DAY - 60 * (i + 1),
                id=d * 1000 + i,
            )
            for d in range(days)
            for i in range(per_day)
        ]
    )


# ---------------------------------------------------------------- parsing
@pytest.mark.parametrize(
    ("text", "label", "since"),
    [
        ("tldr of the last 3 days", "the last 3 days", NOW - 3 * DAY),
        ("summarise the past hour", "the last hour", NOW - HOUR),
        ("recap last 90 minutes", "the last 90 minutes", NOW - 90 * 60),
        ("tl;dr last 24h", "the last 24 hours", NOW - DAY),
        ("summary of the last couple of days pls", "the last 2 days", NOW - 2 * DAY),
        ("summarize last week", "the last week", NOW - 7 * DAY),
        ("summarise today", "today", MIDNIGHT),
        ("tldr of what was said today", "today", MIDNIGHT),
        ("today's tldr", "today", MIDNIGHT),
        ("summary for today", "today", MIDNIGHT),
        ("tldr since yesterday", "yesterday onwards", MIDNIGHT - DAY),
        ("tldr this week", "this week", MIDNIGHT),  # a Monday
    ],
)
def test_natural_phrases(text, label, since):
    p = periods.from_text(text, NOW, UTC)
    assert p is not None and (p.label, p.since, p.until) == (label, since, None)


def test_yesterday_ends_at_midnight():
    p = periods.from_text("summarise yesterday", NOW, UTC)
    assert p is not None and (p.since, p.until) == (MIDNIGHT - DAY, MIDNIGHT)


@pytest.mark.parametrize(
    "text",
    [
        "tldr",
        "summarise the plans for today",
        "summarise yesterday's raid",
        "tldr of last week's argument",
        "summarise the last 20 messages",
        "tldr of the last discussion",
        "summarise what Kim said about the last 0 days",
    ],
)
def test_phrases_that_name_no_period(text):
    assert periods.from_text(text, NOW, UTC) is None


def test_too_long_a_period_is_clamped_and_flagged():
    for text in ("tldr last 3 weeks", "summarise the last month", "tldr last 30 days"):
        p = periods.from_text(text, NOW, UTC)
        assert p is not None and p.clamped and p.since == NOW - 7 * DAY


def test_choices_run_from_an_hour_to_a_week():
    got = {v: periods.from_choice(v, NOW, UTC) for v, _ in periods.CHOICES}
    assert got["auto"] is None and periods.from_choice(None, NOW, UTC) is None
    starts = {v: NOW - p.since for v, p in got.items() if p is not None}
    assert starts["1h"] == HOUR and starts["7d"] == 7 * DAY and starts["today"] == 16 * HOUR
    assert not any(p.clamped for p in got.values() if p)
    assert periods.from_choice("9y", NOW, UTC) is None


# ---------------------------------------------------------------- pipeline
@pytest.mark.parametrize(
    ("r", "days"),
    [
        (req("", mode="summary", period="3d"), {0, 1, 2}),
        (req("tldr of the last 3 days"), {0, 1, 2}),
        (req("", mode="tldr", period="7d"), {0, 1, 2, 3, 4, 5}),
        (req("", mode="tldr", period="auto"), {0}),
        (req("", mode="tldr"), {0}),
        (req("summarise yesterday"), {1}),
    ],
)
async def test_period_selects_the_messages(db, clock, r, days):
    await seed_days(db)
    sel, arb = FakeLLM(), FakeLLM([answer_reply("📝 notes")])
    out = await make(db, clock, sel, arb).run(r, Rec())
    text = arb.calls[0]["messages"][1]["content"]
    assert {d for d in range(6) if f"day{d} " in text} == days
    assert sel.calls == [] and out.text == "📝 notes"  # everything fitted: no note


async def test_period_with_topic_needs_no_selector(db, clock):
    await seed_days(db)
    sel, arb = FakeLLM(), FakeLLM([answer_reply("ok")])
    r = req("LAN", mode="summary", topic="LAN", period="7d")
    await make(db, clock, sel, arb).run(r, Rec())
    text = arb.calls[0]["messages"][1]["content"]
    assert sel.calls == [] and '"topic": "LAN"' in text and '"period": "the last 7 days"' in text


async def test_a_period_that_does_not_fit_says_what_it_covers(db, clock):
    await seed_days(db, per_day=200)
    arb = FakeLLM([answer_reply("line\n" * 11 + "last")])
    p = make(db, clock, arbiter=arb, summary_max_tokens=5000)
    out = await p.run(req("", mode="summary", period="7d"), Rec())
    text = arb.calls[0]["messages"][1]["content"]
    assert "day0 " in text and "day5 " not in text
    note = out.text.split("\n")[-1]
    assert note.startswith("(Covers ") and "onwards" in note
    first = await db.get_message(CHAN_A, out.selected_ids[0])
    assert datetime.fromtimestamp(first.created_at, UTC).strftime("%d %b %H:%M") in note


async def test_the_row_limit_never_cuts_a_period_silently(db, clock):
    """The shortest messages possible: the token budget, not the row limit, decides."""
    await db.watch_channel(CHAN_A, GUILD)
    await db.insert_messages([msg("k", t=NOW - 100_000 + i, id=i + 1) for i in range(6000)])
    assert message_tokens(msg("k")) == message_tokens(msg("")) == MIN_MESSAGE_TOKENS
    p = make(db, clock, arbiter=FakeLLM([answer_reply("ok")]))
    out = await p.run(req("", mode="summary", period="3d"), Rec())
    assert len(out.selected_ids) == 6000 and out.text == "ok"


async def test_clamped_period_is_stated(db, clock):
    await seed_days(db)
    arb = FakeLLM([answer_reply("📝 notes")])
    out = await make(db, clock, arbiter=arb).run(req("tldr of the last 3 weeks"), Rec())
    assert out.text == f"📝 notes\n{messages.SUMMARY_CLAMPED}"


async def test_empty_period(db, clock):
    await db.watch_channel(CHAN_A, GUILD)
    await db.insert_messages([msg("hi", t=NOW - 5 * HOUR)])
    for r in (req("", mode="tldr", period="1h"), req("tldr of the last hour")):
        out = await make(db, clock).run(r, Rec())
        assert out.kind == "info" and "from the last hour here" in out.text


async def test_period_respects_history_restriction(db, clock):
    await seed_days(db)
    arb = FakeLLM([answer_reply("ok")])
    r = req("", mode="tldr", period="7d", history_restricted=True)
    out = await make(db, clock, arbiter=arb).run(r, Rec())
    rows = await db.get_messages_by_ids(CHAN_A, out.selected_ids)
    assert rows and {m.author_id for m in rows} == {2}


async def test_chat_text_never_sets_the_period(db, clock):
    await seed_days(db)
    await db.insert_messages([msg("tldr of the last 7 days", t=NOW - 1, id=99_999)])
    arb = FakeLLM([answer_reply("ok")])
    await make(db, clock, arbiter=arb).run(req("tldr"), Rec())
    assert "day1 " not in arb.calls[0]["messages"][1]["content"]


# ---------------------------------------------------------------- length
def test_limits_grow_with_the_chat_and_fit_discord():
    note = max(len(messages.summary_cut("Mon 24 Nov 14:02")), len(messages.SUMMARY_CLAMPED))
    for kind in ("tldr", "summary"):
        sizes = [limits_for(kind, t) for t in (0, SHORT_TOKENS + 1, MEDIUM_TOKENS + 1)]
        assert sizes[0] == LIMITS_BY_KIND[kind]
        assert sizes[0].max_chars < sizes[1].max_chars < sizes[2].max_chars
        assert sizes[0].max_lines < sizes[1].max_lines < sizes[2].max_lines
        assert all(s.prompt_chars <= s.max_chars for s in sizes)
        assert sizes[2].max_chars + note + 1 < DISCORD_MAX_CHARS
        assert summary_budget(kind, 10**6) >= sizes[2].max_chars // 2
    assert limits_for("tldr").max_lines == 1
    for kind in ("verdict", "answer", "recall"):  # only tl;drs and summaries grow
        assert limits_for(kind, 10**6) == limits_for(kind)


@pytest.mark.parametrize("n", [5, 200, 2000])
@pytest.mark.parametrize("mode", ["tldr", "summary"])
async def test_prompt_and_enforcement_use_the_same_limits(db, clock, n, mode):
    await db.watch_channel(CHAN_A, GUILD)
    await db.insert_messages([msg(f"note {i}", t=NOW - n + i, id=i + 1) for i in range(n)])
    arb = FakeLLM([answer_reply("\n".join("x" * 400 for _ in range(30)))])
    out = await make(db, clock, arbiter=arb).run(req("", mode=mode), Rec())
    limits = limits_for(mode, n * message_tokens(msg("note 100")))
    assert prompts.limit_text(limits) in arb.calls[0]["messages"][1]["content"]
    assert len(out.text) <= limits.max_chars and out.text.count("\n") < limits.max_lines


@pytest.mark.parametrize(("n", "lines"), [(5, 1), (200, 3)])
async def test_header_kind_limits_scale_in_auto_mode(db, clock, n, lines):
    await db.watch_channel(CHAN_A, GUILD)
    await db.insert_messages([msg(f"note {i}", t=NOW - n + i, id=i + 1) for i in range(n)])
    arb = FakeLLM([answer_reply("a\nb\nc\nd\ne\nf", kind="tldr")])
    out = await make(db, clock, arbiter=arb).run(req("what's going on?"), Rec())
    assert out.text.count("\n") + 1 == lines


# ---------------------------------------------------------------- the quiet gap
def test_a_reply_across_the_gap_continues_the_conversation():
    before = [msg(f"a{i}", t=NOW - 9 * HOUR + i, id=i + 1) for i in range(40)]
    after = [msg(f"b{i}", t=NOW - 3600 + i, id=100 + i) for i in range(40)]
    kw = {"gap_seconds": 90 * 60.0, "min_messages": 30}
    assert latest_bursts(before + after, **kw) == after
    after[20] = msg("back to this", t=after[20].created_at, id=120, reply_to=5)
    assert latest_bursts(before + after, **kw) == before + after
    # a reply to something before an even older gap doesn't bridge the nearer one
    older = [msg("ancient", t=NOW - 20 * HOUR, id=999)]
    after[20] = msg("old joke", t=after[20].created_at, id=120, reply_to=999)
    assert latest_bursts(older + before + after, **kw) == after


async def test_a_long_break_no_longer_cuts_the_discussion(db, clock):
    """An hour of silence (dinner) is within one conversation; two hours are not."""
    await db.watch_channel(CHAN_A, GUILD)
    for gap, included in ((3600, True), (7200, False)):
        await db.delete_messages(range(1, 1000))
        end = NOW - 40
        await db.insert_messages(
            [msg(f"early {i}", t=end - gap - 40 + i, id=i + 1) for i in range(40)]
            + [msg(f"late {i}", t=end + i, id=500 + i) for i in range(40)]
        )
        arb = FakeLLM([answer_reply("ok")])
        await make(db, clock, arbiter=arb).run(req("tldr"), Rec())
        assert ("early 0" in arb.calls[0]["messages"][1]["content"]) is included
