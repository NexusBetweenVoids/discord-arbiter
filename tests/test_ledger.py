"""Ledger: /record, /leaderboard, /arbiter ledger — derived from stored verdicts, no AI."""

from __future__ import annotations

import json

from arbiter import ledger
from arbiter.db import VerdictRecord
from arbiter.ledger import Outcome, record_text, resolve_winner, tally

from .conftest import CHAN_A, GUILD, GUILD2, NOW
from .test_bot import BOT_ID, FakeInteraction, FakeMessage, Perms, bot, cmd, seed  # noqa: F401

KIM, BOB, ALI = 1, 2, 3
DAY = 86400.0


def snap(*people: tuple[int, str]) -> list[dict]:
    return [
        {"id": i, "author_id": uid, "author": n, "t": NOW, "text": "x"}
        for i, (uid, n) in enumerate(people)
    ]


async def add_verdict(
    db,
    winner,
    parties=(KIM, BOB),
    *,
    at=NOW,
    guild=GUILD,
    kind="verdict",
    appeal_of=None,
    names=None,
):
    names = names or {KIM: "Kim", BOB: "Bob", ALI: "Ali"}
    return await db.insert_verdict(
        VerdictRecord(
            id=0,
            guild_id=guild,
            channel_id=CHAN_A,
            kind=kind,
            message_ids=[1, 2],
            question="?",
            answer="⚖️ ruling",
            winner=winner,
            parties=list(parties),
            snapshot=snap(*[(p, names[p]) for p in parties]),
            created_at=at,
            appeal_of=appeal_of,
            final=kind == "appeal",
        )
    )


async def add_appeal(db, verdict_id, appellant, winner, *, at=NOW):
    assert await db.record_appeal(verdict_id, appellant)
    rid = await add_verdict(db, winner, kind="appeal", appeal_of=verdict_id, at=at + 1)
    await db.complete_appeal(verdict_id, appellant, rid)
    return rid


# ---------------------------------------------------------------- pure logic
def test_resolve_winner_matches_snapshot_members_and_loose_names():
    s = snap((KIM, "Kim"), (BOB, "Bob"))
    assert resolve_winner("Kim", [KIM, BOB], s, {}) == KIM
    assert resolve_winner("  @kim ", [KIM, BOB], s, {}) == KIM
    assert resolve_winner("bobby", [KIM, BOB], s, {BOB: ("bobby", "Bob")}) == BOB
    assert resolve_winner("Kim (pineapple side)", [KIM, BOB], s, {}) == KIM
    assert resolve_winner("Dex", [KIM, BOB], s, {}) is None  # not a party
    assert resolve_winner(None, [KIM, BOB], s, {}) is None
    assert resolve_winner("null", [KIM, BOB], s, {}) is None
    # two parties share the name: ambiguous, not counted
    assert resolve_winner("Sam", [KIM, BOB], snap((KIM, "Sam"), (BOB, "Sam")), {}) is None


def test_streaks_and_counts():
    outs = [
        Outcome(1, KIM, (BOB,)),
        Outcome(2, BOB, (KIM,)),
        Outcome(3, KIM, (BOB, ALI)),
        Outcome(4, KIM, (BOB,)),
    ]
    recs = tally(outs)
    assert (recs[KIM].wins, recs[KIM].losses, recs[KIM].streak) == (3, 1, 2)
    assert (recs[BOB].wins, recs[BOB].losses, recs[BOB].streak) == (1, 3, -2)
    assert (recs[ALI].wins, recs[ALI].losses, recs[ALI].streak) == (0, 1, -1)


def test_record_and_leaderboard_text_have_no_mentions():
    rec = tally([Outcome(1, KIM, (BOB,))])[KIM]
    t = record_text("<@123> @everyone **Kim**", rec)
    assert "1 W / 0 L (100%)" in t and "1 win in a row" in t
    assert "@everyone" not in t and "<@123>" not in t
    assert "no recorded verdicts" in record_text("Bob", None)
    board = ledger.leaderboard_text(
        ledger.leaderboard(tally([Outcome(1, KIM, (BOB,))])), {KIM: "@here Kim"}, "week"
    )
    assert board.splitlines()[1].startswith("1. ") and "@here" not in board
    assert "last 7 days" in board
    assert "No verdicts" in ledger.leaderboard_text([], {}, "all")


# ---------------------------------------------------------------- from the DB
async def test_only_verdicts_with_a_winner_count(db):
    await add_verdict(db, "Kim")
    await add_verdict(db, None)  # no winner named
    await add_verdict(db, "Somebody Else")  # unmatched name
    recs = await ledger.guild_records(db, GUILD)
    assert (recs[KIM].wins, recs[BOB].losses) == (1, 1)
    assert set(recs) == {KIM, BOB}


async def test_successful_appeal_flips_the_result(db):
    v = await add_verdict(db, "Kim")
    await add_appeal(db, v, BOB, "Bob")
    recs = await ledger.guild_records(db, GUILD)
    assert (recs[BOB].wins, recs[BOB].losses, recs[BOB].appeals_won) == (1, 0, 1)
    assert (recs[KIM].wins, recs[KIM].losses, recs[KIM].streak) == (0, 1, -1)


async def test_failed_appeal_keeps_result_and_counts_as_appeal_lost(db):
    v = await add_verdict(db, "Kim")
    await add_appeal(db, v, BOB, "Kim")
    recs = await ledger.guild_records(db, GUILD)
    assert (recs[KIM].wins, recs[BOB].losses) == (1, 1)
    assert (recs[BOB].appeals_won, recs[BOB].appeals_lost) == (0, 1)
    assert "appeals won 0/1" in record_text("Bob", recs[BOB])


async def test_appeal_without_winner_or_unfinished_leaves_original(db):
    v = await add_verdict(db, "Kim")
    await add_appeal(db, v, BOB, None)
    v2 = await add_verdict(db, "Bob", at=NOW + 10)
    assert await db.record_appeal(v2, KIM)  # reserved, never completed
    recs = await ledger.guild_records(db, GUILD)
    assert (recs[KIM].wins, recs[KIM].losses) == (1, 1)
    assert recs[KIM].appeals_won == recs[KIM].appeals_lost == 0


async def test_periods_and_guild_isolation(db):
    await add_verdict(db, "Kim", at=NOW - 40 * DAY)
    await add_verdict(db, "Kim", at=NOW - 20 * DAY)
    await add_verdict(db, "Bob", at=NOW - 1 * DAY)
    await add_verdict(db, "Bob", guild=GUILD2)
    week = await ledger.guild_records(db, GUILD, period="week", now=NOW)
    month = await ledger.guild_records(db, GUILD, period="month", now=NOW)
    alltime = await ledger.guild_records(db, GUILD, period="all", now=NOW)
    assert (week[BOB].wins, KIM in week and week[KIM].wins) == (1, 0)
    assert (month[KIM].wins, month[BOB].wins) == (1, 1)
    assert (alltime[KIM].wins, alltime[BOB].wins) == (2, 1)


async def test_leaderboard_top_10_by_wins(db):
    names = {uid: f"P{uid}" for uid in range(1, 15)}
    for uid in range(1, 13):
        for _ in range(uid):
            await add_verdict(db, f"P{uid}", parties=(uid, 14), names=names)
    ranked = ledger.leaderboard(await ledger.guild_records(db, GUILD))
    assert [r.user_id for r in ranked] == list(range(12, 2, -1))


# ---------------------------------------------------------------- commands
async def test_ledger_off_by_default_and_admin_toggle(bot):  # noqa: F811
    assert bot.settings.ledger_default_enabled is False
    it = FakeInteraction()
    await cmd(bot, "record").callback(it, user=None, private=False)
    assert "ledger is off" in it.timeline[-1] and "ephemeral=True" in it.timeline[-1]
    it = FakeInteraction()
    await cmd(bot, "leaderboard").callback(it, period=None)
    assert "ledger is off" in it.timeline[-1]

    on = type("C", (), {"value": "on"})()
    it = FakeInteraction(perms=Perms())
    await cmd(bot, "arbiter", "ledger").callback(it, mode=on)
    assert "You need Manage Server" in it.timeline[-1]
    assert not await ledger.is_enabled(bot.db, GUILD, False)
    it = FakeInteraction(perms=Perms(manage_guild=True))
    await cmd(bot, "arbiter", "ledger").callback(it, mode=on)
    assert "Ledger on" in it.timeline[-1]
    assert await ledger.is_enabled(bot.db, GUILD, False)
    off = type("C", (), {"value": "off"})()
    await cmd(bot, "arbiter", "ledger").callback(
        FakeInteraction(perms=Perms(manage_guild=True)), mode=off
    )
    assert not await ledger.is_enabled(bot.db, GUILD, True)  # explicit off beats default on


async def test_default_enabled_setting(monkeypatch, tmp_path, db):
    from arbiter.bot import ArbiterBot
    from arbiter.config import Settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    monkeypatch.setenv("LEDGER_DEFAULT_ENABLED", "true")
    b = ArbiterBot(Settings(), db)  # type: ignore[call-arg]
    try:
        it = FakeInteraction()
        await cmd(b, "record").callback(it, user=None, private=True)  # pyright: ignore[reportCallIssue]
        assert it.timeline[0] == "defer(ephemeral=True)"
        assert "no recorded verdicts" in it.edits[-1]
    finally:
        await b.selector_llm.aclose()


async def test_record_and_leaderboard_after_real_verdict_and_appeal(bot):  # noqa: F811
    await ledger.set_enabled(bot.db, GUILD, True)
    await seed(bot.db)
    head = json.dumps({"kind": "verdict", "winner": "Kim", "ids": [1, 2]})
    flipped = json.dumps({"kind": "verdict", "winner": "Bob", "ids": [1, 2]})
    bot.pipeline.arbiter.responses += [head + "\n⚖️ Kim wins.", flipped + "\n⚖️ Bob wins."]
    await bot.on_message(FakeMessage(f"<@{BOT_ID}> who's right?", author=3))

    it = FakeInteraction(user_id=KIM)
    await cmd(bot, "record").callback(it, user=None, private=False)
    assert it.timeline[0] == "defer(ephemeral=False)"
    assert "1 W / 0 L" in it.edits[-1]

    appeal = FakeInteraction(user_id=BOB)
    await cmd(bot, "appeal").callback(appeal, argument="soggy")
    assert appeal.edits[-1].split("\n\n", 1)[1].startswith("⚖️ Final ruling")

    it = FakeInteraction(user_id=BOB)
    await cmd(bot, "record").callback(it, user=None, private=False)
    assert "1 W / 0 L" in it.edits[-1] and "appeals won 1/1" in it.edits[-1]
    it = FakeInteraction()
    await cmd(bot, "leaderboard").callback(it, period=None)
    lines = it.edits[-1].splitlines()
    assert lines[1].startswith("1. Bob — 1 W / 0 L") and len(lines) == 2
    assert bot.pipeline.arbiter.calls and len(bot.pipeline.arbiter.calls) == 2  # no extra AI
