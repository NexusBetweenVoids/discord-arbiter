"""Owner decisions on the open questions (docs/OPEN_QUESTIONS.md, 2026-11-30): verdicts-off
inheritance for threads (4), final rulings can't be re-judged (5), only the losing side may
appeal (6), summons serialised per channel (8), free follow-up scope (9), snapshots refresh
edits and keep deletes (12), secure_delete + FTS optimize (13)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time

import pytest

from arbiter import db as dbmod
from arbiter import maintenance, parties
from arbiter import messages as msgs
from arbiter.bot import FREE_FOLLOW_UP_SECONDS
from arbiter.db import Database
from arbiter.pipeline import KeyedLocks, QueueTimeout
from arbiter.records import VerdictRecord
from arbiter.schema import MIGRATIONS

from .conftest import BOT_ID, CHAN_A, GUILD, NOW, THREAD_A, msg
from .fakes.llm import FakeLLM
from .test_bot import FakeChannel, FakeMessage, bot, seed, verdict  # noqa: F401 - fixture
from .test_pipeline import Rec, answer_reply, make, req, seed_dispute, verdict_reply

KIM, BOB, LEE = 1, 2, 3


def ruling(winner="Bob", losers=None, text=None):
    head = {"kind": "verdict", "winner": winner}
    if losers is not None:
        head["losers"] = losers
    return json.dumps(head) + "\n" + (text or f"⚖️ Final ruling: {winner} wins.")


# =========================================================================== 4: verdicts off
async def test_thread_inherits_parent_verdicts_off(db):
    await db.watch_channel(CHAN_A, GUILD)
    await db.watch_channel(THREAD_A, GUILD, kind="thread", parent_id=CHAN_A)
    assert await db.verdicts_enabled(THREAD_A) is True
    await db.set_verdicts_enabled(CHAN_A, False)
    assert await db.verdicts_enabled(CHAN_A) is False
    assert await db.verdicts_enabled(THREAD_A) is False  # inherited
    await db.set_verdicts_enabled(THREAD_A, True)  # the thread's own explicit setting wins
    assert await db.verdicts_enabled(THREAD_A) is True
    await db.set_verdicts_enabled(CHAN_A, True)
    await db.set_verdicts_enabled(THREAD_A, False)
    assert await db.verdicts_enabled(THREAD_A) is False and await db.verdicts_enabled(CHAN_A)


async def test_unknown_channel_and_orphan_thread_default_on(db):
    assert await db.verdicts_enabled(424242) is True
    await db.watch_channel(THREAD_A, GUILD, kind="thread", parent_id=CHAN_A)  # parent unwatched
    assert await db.verdicts_enabled(THREAD_A) is True


async def test_pipeline_in_thread_follows_parent_off(db, clock):
    await db.watch_channel(CHAN_A, GUILD)
    await db.watch_channel(THREAD_A, GUILD, kind="thread", parent_id=CHAN_A)
    await db.set_verdicts_enabled(CHAN_A, False)
    await db.insert_messages(
        [
            msg("pineapple is great", author=KIM, name="Kim", channel=THREAD_A, t=NOW - 50),
            msg("pineapple is a crime", author=BOB, name="Bob", channel=THREAD_A, t=NOW - 40),
        ]
    )
    arb = FakeLLM([verdict_reply()])
    r = await make(db, clock, arbiter=arb).run(_thread_req(), Rec())
    assert r.kind == "answer"  # no verdict row in a verdicts-off thread
    assert "Verdicts are DISABLED" in arb.calls[0]["messages"][0]["content"]
    assert await db.last_verdict(THREAD_A) is None
    a = await make(db, clock).appeal(GUILD, THREAD_A, BOB, "Bob", "", Rec())
    assert a.text == msgs.VERDICTS_OFF


def _thread_req():
    r = req("who's right?")
    r.channel_id = THREAD_A
    return r


# =========================================================================== schema v8
async def test_migration_v8_marks_existing_off_explicit_and_keeps_old_verdicts(
    tmp_path, monkeypatch
):
    path = tmp_path / "arbiter.sqlite3"
    monkeypatch.setattr(dbmod, "MIGRATIONS", MIGRATIONS[:7])
    d = await Database.open(str(path))
    await d.watch_channel(CHAN_A, GUILD)
    await d.watch_channel(THREAD_A, GUILD, kind="thread", parent_id=CHAN_A)
    await d.conn.execute(
        "UPDATE watched_channels SET verdicts_enabled=0 WHERE channel_id=?", (CHAN_A,)
    )
    await d.conn.execute(
        "INSERT INTO verdicts(guild_id, channel_id, kind, message_ids, question, answer, winner, "
        "parties, snapshot, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            GUILD,
            CHAN_A,
            "verdict",
            "[1, 2]",
            "who?",
            "⚖️ Kim wins",
            "Kim",
            json.dumps([KIM, BOB, LEE]),
            json.dumps(
                [
                    {"id": 1, "author_id": KIM, "author": "Kim", "t": NOW, "text": "a"},
                    {"id": 2, "author_id": BOB, "author": "Bob", "t": NOW, "text": "b"},
                    {"id": 3, "author_id": LEE, "author": "Lee", "t": NOW, "text": "c"},
                ]
            ),
            NOW,
        ),
    )
    await d.conn.commit()
    await d.close()
    monkeypatch.setattr(dbmod, "MIGRATIONS", MIGRATIONS)
    assert len(MIGRATIONS) == 8
    d = await Database.open(str(path))
    try:
        assert await d.schema_version() == 8
        w = await d.get_watched(CHAN_A)
        assert w is not None and w.verdicts_explicit and not w.verdicts_enabled
        t = await d.get_watched(THREAD_A)
        assert t is not None and not t.verdicts_explicit
        assert await d.verdicts_enabled(THREAD_A) is False  # now inherits the parent's off
        v = await d.last_verdict(CHAN_A)
        assert v is not None and v.losers is None and v.summoner_id is None
        # Old verdicts: everyone but the (matched) winner may appeal.
        assert parties.losers_of(v) == [BOB, LEE]
        assert not parties.may_appeal(v, KIM) and parties.may_appeal(v, BOB)
    finally:
        await d.close()


# =========================================================================== 6: losers
SNAP = [
    {"id": 1, "author_id": KIM, "author": "Kim", "t": NOW, "text": "a"},
    {"id": 2, "author_id": BOB, "author": "Bob", "t": NOW, "text": "b"},
    {"id": 3, "author_id": LEE, "author": "Lee", "t": NOW, "text": "c"},
]


@pytest.mark.parametrize(
    ("winner", "losers", "want"),
    [
        ("Kim", ["Bob"], [BOB]),  # bystander Lee is not a loser
        ("Kim", "Bob", [BOB]),  # a bare string is accepted
        ("Kim", ["Bob", "Kim"], [BOB]),  # the winner is never a loser
        ("Kim", None, [BOB, LEE]),  # no list: everyone but the winner
        ("Kim", ["Dex"], [BOB, LEE]),  # unmatchable names: same fallback
        ("Kim", [], [BOB, LEE]),
        ("the counter-argument", ["Bob"], [BOB]),
        ("the counter-argument", None, []),  # no clear loser: every party may appeal
        (None, None, []),
        ("Kim", 5, [BOB, LEE]),  # malformed
    ],
)
def test_verdict_losers(winner, losers, want):
    assert parties.verdict_losers(winner, losers, [KIM, BOB, LEE], SNAP) == want


def _v(losers):
    return VerdictRecord(
        id=1,
        guild_id=GUILD,
        channel_id=CHAN_A,
        kind="verdict",
        message_ids=[1, 2, 3],
        question="",
        answer="",
        winner="Kim",
        parties=[KIM, BOB, LEE],
        snapshot=SNAP,
        created_at=NOW,
        losers=losers,
    )


def test_may_appeal():
    assert parties.may_appeal(_v([BOB]), BOB)
    assert not parties.may_appeal(_v([BOB]), KIM)  # winner
    assert not parties.may_appeal(_v([BOB]), LEE)  # bystander
    assert not parties.may_appeal(_v([BOB]), 77)  # not even in the dispute
    assert not parties.may_appeal(_v([KIM, BOB]), KIM)  # the winner, even if listed
    split = _v([])
    split.winner = "the counter-argument"
    assert all(parties.may_appeal(split, u) for u in (KIM, BOB, LEE))  # no clear loser
    assert not parties.may_appeal(split, 77)
    # Winner matched but no other loser matched: nobody (never the winner) may appeal.
    assert not any(parties.may_appeal(_v([]), u) for u in (KIM, BOB, LEE))


async def test_losers_matched_beyond_a_basis_narrowed_to_the_winner(db, clock):
    """Review finding: winner Kim, losers [Bob], trailer ids = Kim's message only. Bob isn't
    a party of the narrowed basis but must still be the (only) one who may appeal."""
    arb = FakeLLM(
        [
            json.dumps({"kind": "verdict", "winner": "Kim", "losers": ["Bob"], "ids": [1]})
            + "\n⚖️ Kim wins — better argument.",
            ruling("Bob"),
        ]
    )
    p, r = await _verdict_by_bob(db, clock, arb)
    v = await db.get_verdict(r.verdict_id)
    assert v.parties == [KIM] and v.losers == [BOB]
    assert not parties.may_appeal(v, KIM) and parties.may_appeal(v, BOB)
    kim = await p.appeal(GUILD, CHAN_A, KIM, "Kim", "", Rec())
    assert kim.text == msgs.APPEAL_NOT_PARTY
    bob = await p.appeal(GUILD, CHAN_A, BOB, "Bob", "", Rec())
    assert bob.kind == "verdict"


async def _lee_dispute(db, clock, arb, *, summoner=BOB):
    await seed_dispute(db)
    await db.insert_messages([msg("lol you two", author=LEE, name="Lee", t=NOW - 250, id=150)])
    p = make(db, clock, arbiter=arb)
    r = await p.run(_req_by(summoner), Rec())
    assert r.kind == "verdict"
    return p, r


def _req_by(uid):
    r = req()
    r.user_id = uid
    return r


async def test_only_the_losing_side_may_appeal(db, clock):
    arb = FakeLLM(
        [
            json.dumps({"kind": "verdict", "winner": "Kim", "losers": ["Bob"], "ids": [1, 2, 3, 4]})
            + "\n⚖️ Kim wins — better argument.",
            ruling("Bob"),
        ]
    )
    p, r = await _lee_dispute(db, clock, arb, summoner=LEE)
    v = await db.get_verdict(r.verdict_id)
    assert v.losers == [BOB] and v.summoner_id == LEE and LEE in v.parties
    for who in (KIM, LEE, 77):  # winner, bystander who summoned, outsider
        a = await p.appeal(GUILD, CHAN_A, who, "x", "I object", Rec())
        assert a.kind == "info" and a.text == msgs.APPEAL_NOT_PARTY
    assert len(arb.calls) == 1  # refusals never reach the AI
    a = await p.appeal(GUILD, CHAN_A, BOB, "Bob", "I object", Rec())
    assert a.kind == "verdict"
    final = await db.get_verdict(a.verdict_id)
    assert final.summoner_id == BOB and final.final
    # The first appeal ruling is final for everyone (Kim can't appeal it either).
    again = await p.appeal(GUILD, CHAN_A, KIM, "Kim", "", Rec())
    assert again.text == msgs.APPEAL_FINAL


async def test_no_clear_loser_lets_every_party_appeal(db, clock):
    arb = FakeLLM(
        [
            json.dumps({"kind": "verdict", "winner": "the counter-argument", "ids": [1, 2, 3]})
            + "\n⚖️ The counter-argument wins.",
            ruling("Kim"),
        ]
    )
    p, r = await _lee_dispute(db, clock, arb)
    assert (await db.get_verdict(r.verdict_id)).losers == []
    a = await p.appeal(GUILD, CHAN_A, KIM, "Kim", "", Rec())
    assert a.kind == "verdict"


async def test_summoner_who_lost_may_appeal(db, clock):
    arb = FakeLLM([verdict_reply(winner="Kim", ids=(1, 2, 3)), ruling("Bob")])
    p, _ = await _verdict_by_bob(db, clock, arb)
    a = await p.appeal(GUILD, CHAN_A, BOB, "Bob", "", Rec())
    assert a.kind == "verdict"


async def _verdict_by_bob(db, clock, arb):
    await seed_dispute(db)
    p = make(db, clock, arbiter=arb)
    r = await p.run(req(), Rec())  # req() is by Bob (user 2)
    assert r.kind == "verdict"
    return p, r


async def test_appeal_button_refusal_uses_the_same_rule(bot):  # noqa: F811
    from arbiter import buttons

    await seed(bot.db)
    bot.pipeline.arbiter.responses.append(
        json.dumps({"kind": "verdict", "winner": "Kim", "losers": ["Bob"], "ids": [1, 2]})
        + "\n⚖️ Kim wins."
    )
    await bot.on_message(FakeMessage(f"<@{BOT_ID}> who's right?", author=BOB))
    v = await bot.db.last_verdict(CHAN_A)
    assert await buttons.appeal_refusal(bot, v, KIM) == msgs.APPEAL_NOT_PARTY_HERE
    assert await buttons.appeal_refusal(bot, v, BOB) is None


# =========================================================================== 5: final rulings
async def _appealed(db, clock, arb):
    p, r = await _verdict_by_bob(db, clock, arb)
    await db.set_verdict_message(r.verdict_id, 7001)
    a = await p.appeal(GUILD, CHAN_A, BOB, "Bob", "", Rec())
    assert a.kind == "verdict"
    await db.set_verdict_message(a.verdict_id, 7002)
    return p


@pytest.mark.parametrize("bot_msg", [7002, 7001], ids=["reply-to-ruling", "reply-to-appealed"])
async def test_rejudging_a_final_ruling_is_refused(db, clock, bot_msg):
    arb = FakeLLM([verdict_reply(winner="Kim", ids=(1, 2, 3)), ruling("Bob")])
    p = await _appealed(db, clock, arb)
    calls = len(arb.calls)
    r = await p.run(req("rule again", reply_to_bot_message_id=bot_msg), Rec())
    assert r.kind == "info" and r.text == msgs.REJUDGE_FINAL
    assert len(arb.calls) == calls  # no AI call, no new verdict
    assert (await db.last_verdict(CHAN_A)).kind == "appeal"


async def test_follow_up_question_on_a_final_ruling_still_works(db, clock):
    arb = FakeLLM([verdict_reply(winner="Kim", ids=(1, 2, 3)), ruling("Bob")])
    p = await _appealed(db, clock, arb)
    arb.responses.append(answer_reply("Because Bob cited sources."))
    r = await p.run(req("why?", reply_to_bot_message_id=7002), Rec())
    assert r.kind == "answer" and "Bob cited" in r.text


async def test_rejudging_an_unappealed_verdict_still_works(db, clock):
    arb = FakeLLM([verdict_reply(winner="Kim", ids=(1, 2, 3)), verdict_reply(winner="Bob")])
    p, r = await _verdict_by_bob(db, clock, arb)
    await db.set_verdict_message(r.verdict_id, 7001)
    r2 = await p.run(req("rule again", reply_to_bot_message_id=7001), Rec())
    assert r2.kind == "verdict"


async def test_mention_reply_to_final_ruling_is_refused_and_keeps_free_follow_up(bot):  # noqa: F811
    await seed(bot.db)
    bot.pipeline.arbiter.responses += [verdict(), ruling("Bob")]
    first = FakeMessage(f"<@{BOT_ID}> who's right?", author=BOB)
    await bot.on_message(first)
    a = await bot.pipeline.appeal(GUILD, CHAN_A, BOB, "Bob", "", Rec())
    await bot.db.set_verdict_message(a.verdict_id, 555)
    calls = len(bot.pipeline.arbiter.calls)
    m = FakeMessage(f"<@{BOT_ID}> judge it again", author=BOB, reply_to=555)
    await bot.on_message(m)
    assert m.log[-1][1] == msgs.REJUDGE_FINAL
    assert len(bot.pipeline.arbiter.calls) == calls
    assert (a.verdict_id, BOB) not in bot._follow_ups  # refused: the free follow-up is kept


# =========================================================================== 9: free follow-up
async def test_free_follow_up_only_parties_and_summoner_within_30_min(bot):  # noqa: F811
    await seed(bot.db)
    bot.pipeline.arbiter.responses.append(verdict())
    await bot.on_message(FakeMessage(f"<@{BOT_ID}> who's right?", author=LEE))
    v = await bot.db.last_verdict(CHAN_A)
    assert v.summoner_id == LEE and LEE not in v.parties
    assert bot.free_follow_up_allowed(v, KIM)  # party
    assert bot.free_follow_up_allowed(v, LEE)  # summoner
    assert not bot.free_follow_up_allowed(v, 77)  # anyone else
    v.created_at = time.time() - FREE_FOLLOW_UP_SECONDS - 1
    assert not bot.free_follow_up_allowed(v, KIM)  # too late


async def test_late_follow_up_goes_through_the_cooldown(bot):  # noqa: F811
    await seed(bot.db)
    bot.pipeline.arbiter.responses.append(verdict())
    first = FakeMessage(f"<@{BOT_ID}> who's right?", author=BOB)
    await bot.on_message(first)
    vid = first.replies[0].id
    old = time.time() - FREE_FOLLOW_UP_SECONDS - 5
    await bot.db.conn.execute("UPDATE verdicts SET created_at=?", (old,))
    await bot.db.conn.commit()
    why = FakeMessage(f"<@{BOT_ID}> why?", author=BOB, reply_to=vid)
    await bot.on_message(why)
    assert "⏳" in why.log[-1][1]


# =========================================================================== 8: serialised
async def test_keyed_locks_max_wait():
    locks = KeyedLocks()
    async with locks.hold(1):
        assert locks.busy(1) and not locks.busy(2)
        with pytest.raises(QueueTimeout):
            async with locks.hold(1, max_wait=0.01):
                pass  # pragma: no cover
    assert len(locks) == 0 and not locks.busy(1)
    async with locks.hold(1, max_wait=0.01):
        assert locks.busy(1)


class _Gate:
    """An arbiter response that waits until released (a slow first summon)."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.release = asyncio.Event()
        self.started = asyncio.Event()


class SlowLLM(FakeLLM):
    def __init__(self, gate: _Gate, *rest: str) -> None:
        super().__init__(list(rest))
        self.gate = gate
        self.slow_used = False

    async def stream(self, messages, **kw):
        if not self.slow_used:
            self.slow_used = True
            self.calls.append({"kind": "stream", "messages": list(messages)})
            self.gate.started.set()
            await self.gate.release.wait()
            yield self.gate.text
            return
        async for c in super().stream(messages, **kw):
            yield c


async def test_second_summon_waits_and_points_to_the_fresh_verdict(bot):  # noqa: F811
    import dataclasses

    await seed(bot.db)
    gate = _Gate(verdict())
    bot.pipeline.arbiter = SlowLLM(gate)
    bot.limiter.cfg = dataclasses.replace(bot.limiter.cfg, enabled=False)
    first = FakeMessage(f"<@{BOT_ID}> who's right?", author=BOB)
    anchor = (await bot.db.get_window(CHAN_A, 0))[0].id  # one of the disputed messages
    second = FakeMessage(f"<@{BOT_ID}> who's right here?", author=KIM, reply_to=anchor)
    t1 = asyncio.create_task(bot.on_message(first))
    await gate.started.wait()
    t2 = asyncio.create_task(bot.on_message(second))
    for _ in range(200):
        await asyncio.sleep(0.01)
        if second.log:
            break
    assert second.log and second.log[0][1] == msgs.QUEUED  # visible while waiting
    gate.release.set()
    await asyncio.gather(t1, t2)
    v = await bot.db.last_verdict(CHAN_A)
    assert len(bot.pipeline.arbiter.calls) == 1  # the second summon made no AI call
    assert second.log[-1][1] == msgs.just_ruled(
        f"https://discord.com/channels/{GUILD}/{CHAN_A}/{v.bot_message_id}"
    )
    assert "(already ruled)" not in second.log[-1][1]


async def test_second_question_waits_then_runs(bot):  # noqa: F811
    import dataclasses

    await seed(bot.db)
    gate = _Gate(verdict())
    bot.pipeline.arbiter = SlowLLM(gate, verdict("📝 It's 42.", "answer"))
    bot.limiter.cfg = dataclasses.replace(bot.limiter.cfg, enabled=False)
    first = FakeMessage(f"<@{BOT_ID}> who's right?", author=BOB)
    second = FakeMessage(f"<@{BOT_ID}> what is the answer to everything?", author=KIM)
    t1 = asyncio.create_task(bot.on_message(first))
    await gate.started.wait()
    t2 = asyncio.create_task(bot.on_message(second))
    await asyncio.sleep(0.05)
    assert len(bot.pipeline.arbiter.calls) == 1  # still waiting for its turn
    gate.release.set()
    await asyncio.gather(t1, t2)
    assert len(bot.pipeline.arbiter.calls) == 2 and second.log[-1][1] == "📝 It's 42."


async def test_summon_waiting_too_long_gets_busy_line(bot, monkeypatch):  # noqa: F811
    import dataclasses

    from arbiter import bot as botmod

    monkeypatch.setattr(botmod, "SUMMON_QUEUE_SECONDS", 0.01)
    await seed(bot.db)
    gate = _Gate(verdict())
    bot.pipeline.arbiter = SlowLLM(gate)
    bot.limiter.cfg = dataclasses.replace(bot.limiter.cfg, enabled=False)
    first = FakeMessage(f"<@{BOT_ID}> who's right?", author=BOB)
    t1 = asyncio.create_task(bot.on_message(first))
    await gate.started.wait()
    second = FakeMessage(f"<@{BOT_ID}> who's right?", author=KIM)
    await bot.on_message(second)
    assert second.log[-1][1] == msgs.SUMMON_BUSY
    gate.release.set()
    await t1
    assert first.log[-1][1].startswith("⚖️ Kim wins")


async def test_appeal_waiting_too_long_is_private_busy(bot, monkeypatch):  # noqa: F811
    from arbiter import bot as botmod

    from .test_bot import FakeInteraction

    monkeypatch.setattr(botmod, "SUMMON_QUEUE_SECONDS", 0.01)
    it = FakeInteraction()
    await it.response.defer()  # as /appeal's admission does
    async with bot._channel_slots.hold(CHAN_A):
        await bot.run_interaction_appeal(it, "x", None)
    assert it.followups[-1] == (msgs.SUMMON_BUSY, True)


async def test_ruled_while_waiting_skips_other_requests(db, clock):
    p, r = await _verdict_by_bob(db, clock, FakeLLM([verdict_reply()]))
    since = clock() - 1

    def anchored(text="who's right?", **kw):
        return req(text, reply_to_id=101, **kw)  # 101 is one of the verdict's messages

    assert await p.ruled_while_waiting(anchored(), since) is not None
    assert await p.ruled_while_waiting(anchored(), clock() + 1) is None  # older
    # No reply anchor: nothing says it's the same dispute -> runs normally.
    for text in ("who's right?", "hi", "thoughts on this?", ""):
        assert await p.ruled_while_waiting(req(text), since) is None
    assert await p.ruled_while_waiting(anchored("tldr"), since) is None
    assert await p.ruled_while_waiting(anchored("what is the capital of France?"), since) is None
    assert await p.ruled_while_waiting(anchored(mode="summary"), since) is None
    assert await p.ruled_while_waiting(anchored(clarified=True), since) is None
    assert await p.ruled_while_waiting(anchored(history_restricted=True), since) is None
    assert await p.ruled_while_waiting(req("who's right?", reply_to_id=999), since) is None
    await db.set_verdict_message(r.verdict_id, 8080)
    follow = req("who's right?", reply_to_id=8080, reply_to_bot_message_id=8080)
    assert await p.ruled_while_waiting(follow, since) is None
    hit = await p.ruled_while_waiting(anchored(), since)
    assert hit is not None and hit.kind == "cached" and "/8080>" in hit.text


# =========================================================================== 12: snapshots
async def test_snapshot_typo_fix_is_dropped_other_deletes_kept(db, clock):
    arb = FakeLLM([verdict_reply(winner="Kim", ids=(1, 2, 3)), ruling("Bob")])
    p, _ = await _verdict_by_bob(db, clock, arb)
    # Kim deletes 103 and re-posts it with a typo fixed 30 s later; Bob deletes 102 for good.
    await db.delete_messages([103, 102])
    await db.insert_messages(
        [
            msg(
                "fruit is fine on savory food, see https://example.com/ham",
                author=KIM,
                name="Kim",
                t=NOW - 270,
                id=160,
            )
        ]
    )
    a = await p.appeal(GUILD, CHAN_A, BOB, "Bob", "", Rec())
    seen = arb.calls[-1]["messages"][1]["content"]
    assert "savoury" not in seen  # the typo'd original is dropped
    assert "Bob (deleted): pineapple is a crime" in seen  # a real delete is kept, marked
    stored = await db.get_verdict(a.verdict_id)
    assert [s["id"] for s in stored.snapshot] == [101, 102]
    assert stored.snapshot[1]["deleted"] is True
    # The main message store is untouched by snapshot handling.
    assert await db.get_message(CHAN_A, 102) is None and await db.get_message(CHAN_A, 103) is None


async def test_snapshot_delete_is_not_a_typo_fix_when_far_apart_or_different(db, clock):
    p = make(db, clock)
    await db.insert_messages(
        [
            msg("totally different words here", author=KIM, t=NOW - 100, id=301),
            msg("fruit is fine on savory food", author=KIM, t=NOW + 500, id=302),  # too late
            msg("fruit is fine on savory food", author=BOB, t=NOW - 90, id=303),  # other author
        ]
    )
    text = "fruit is fine on savoury food"
    snap = [{"id": 999, "author_id": KIM, "author": "Kim", "t": NOW, "text": text}]
    out = await p.refresh_snapshot(CHAN_A, snap)
    assert out == [{**snap[0], "deleted": True}]
    assert await p.refresh_snapshot(CHAN_A, out) == out  # stays marked, no re-check
    empty = [{"id": 998, "author_id": KIM, "author": "Kim", "t": NOW, "text": ""}]
    assert (await p.refresh_snapshot(CHAN_A, empty))[0]["deleted"] is True


async def test_follow_up_sees_refreshed_snapshot(db, clock):
    arb = FakeLLM([verdict_reply(winner="Kim", ids=(1, 2, 3))])
    p, r = await _verdict_by_bob(db, clock, arb)
    await db.set_verdict_message(r.verdict_id, 7001)
    await db.update_message_content(101, "pineapple on pizza is AMAZING")
    await db.delete_messages([102])
    arb.responses.append(answer_reply("Because."))
    await p.run(req("why?", reply_to_bot_message_id=7001), Rec())
    seen = arb.calls[-1]["messages"][1]["content"]
    assert "Kim (edited): pineapple on pizza is AMAZING" in seen
    assert "Bob (deleted): pineapple is a crime" in seen


# =========================================================================== 13: on disk
async def test_secure_delete_is_on(db):
    async with db.conn.execute("PRAGMA secure_delete") as cur:
        row = await cur.fetchone()
    assert row is not None and row[0] == 1


def test_maintenance_connection_secure_delete_and_fts_optimize(tmp_path):
    path = tmp_path / "x.sqlite3"
    con = sqlite3.connect(path)
    con.execute("CREATE VIRTUAL TABLE messages_fts USING fts5(content)")
    for i in range(30):
        con.execute("INSERT INTO messages_fts(content) VALUES (?)", (f"word{i} common",))
        con.commit()
    con.close()
    con = maintenance._connect(str(path))
    try:
        assert con.execute("PRAGMA secure_delete").fetchone()[0] == 1
        steps, complete = maintenance.fts_merge(con)
        assert complete and steps >= 1
        n = con.execute("SELECT count(*) FROM messages_fts WHERE messages_fts MATCH 'common'")
        assert n.fetchone()[0] == 30
    finally:
        con.close()


# =========================================================================== review fixes
async def test_busy_counts_a_waiter_between_release_and_takeover():
    locks = KeyedLocks()
    release = asyncio.Event()
    entered: list[str] = []

    async def holder() -> None:
        async with locks.hold(7):
            entered.append("a")
            await release.wait()

    async def waiter() -> None:
        async with locks.hold(7):
            entered.append("b")

    a = asyncio.create_task(holder())
    await asyncio.sleep(0)
    b = asyncio.create_task(waiter())
    await asyncio.sleep(0)
    release.set()
    while not a.done():  # noqa: ASYNC110 - step the loop exactly until A has released
        await asyncio.sleep(0)
    # A released; B is woken but hasn't run yet: a newcomer must still queue.
    assert entered == ["a"] and locks.busy(7)
    await b
    assert not locks.busy(7) and len(locks) == 0


def test_fts_merge_never_runs_a_full_optimize(tmp_path):
    path = tmp_path / "y.sqlite3"
    con = sqlite3.connect(path)
    con.execute("CREATE VIRTUAL TABLE messages_fts USING fts5(content)")
    for i in range(20):
        con.execute("INSERT INTO messages_fts(content) VALUES (?)", (f"w{i}",))
        con.commit()
    con.close()
    con = maintenance._connect(str(path))
    seen: list[str] = []
    con.set_trace_callback(seen.append)
    try:
        _, complete = maintenance.fts_merge(con)
    finally:
        con.close()
    assert complete and seen
    assert not any("'optimize'" in s for s in seen)


async def test_restricted_invoker_skips_the_verdict_cache_and_gets_own_key(db, clock):
    arb = FakeLLM([verdict_reply(ids=(1, 2, 3)), verdict_reply(winner="Bob", ids=(1,))])
    p, r = await _verdict_by_bob(db, clock, arb)  # everyone's messages, cached
    # Bob without history: only his own message is visible; never the cached verdict.
    r2 = await p.run(req("who's right?", history_restricted=True), Rec())
    assert r2.kind == "verdict" and r2.verdict_id != r.verdict_id
    v2 = await db.get_verdict(r2.verdict_id)
    assert v2.cache_key.startswith("restricted:")
    # A normal summon on the same (one-message) set never gets the restricted verdict.
    assert await p.find_cached_verdict(CHAN_A, v2.message_ids) is None


async def test_restricted_invoker_never_sees_another_members_question(db, clock):
    sel = FakeLLM()
    arb = FakeLLM([verdict_reply(winner="Kim", ids=(1, 2, 3)), ruling("Bob")])
    await seed_dispute(db)
    p = make(db, clock, sel, arb)
    first = req("SECRET QUESTION by Kim about the pizza: who's right?")
    first.user_id = KIM
    r = await p.run(first, Rec())
    # A re-judge of a verdict whose messages are gone goes through the selector: no question.
    await db.set_verdict_message(r.verdict_id, 9090)
    await db.delete_messages([101, 102, 103])
    await db.insert_messages(
        [msg(f"filler {i}", author=BOB, name="Bob", t=NOW - 100 + i) for i in range(120)]
    )
    sel.responses.append(
        json.dumps({"intent": "question", "confidence": 0.9, "message_ids": ["1"]})
    )
    arb.responses.insert(0, answer_reply("Because."))
    f = req("judge it again", reply_to_bot_message_id=9090, history_restricted=True)
    await p.run(f, Rec())
    assert sel.calls and "SECRET QUESTION" not in sel.calls[-1]["messages"][1]["content"]
    # Bob (a loser) appeals without Read Message History.
    a = await p.appeal(GUILD, CHAN_A, BOB, "Bob", "", Rec(), history_restricted=True)
    assert a.kind == "verdict"
    assert "SECRET QUESTION" not in arb.calls[-1]["messages"][1]["content"]
