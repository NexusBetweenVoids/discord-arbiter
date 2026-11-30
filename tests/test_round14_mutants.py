"""Round 14: tests written to kill the mutants that survived a mutmut run on output.py and
limits.py (exact behaviour at boundaries, the text of refusals, what is kept around a removed
link). See pyproject ``[tool.mutmut]``."""

from __future__ import annotations

import pytest

from arbiter import messages as msg
from arbiter.limits import PRUNE_AT, LimitConfig, Limiter, Ticket
from arbiter.output import ANSWER, Limits, extract_urls, filter_output, one_line
from arbiter.output import strip_internal_ids as strip_ids

from .conftest import CHAN_A, CHAN_B, GUILD, Clock

DAY = 86400


# ======================================================================== output
def test_extract_urls_normalises_case_and_trailing_punctuation():
    got = extract_urls(["See HTTPS://Ok.org/A. and discord.gg/Abc!", "www.x.io/p)"])
    assert got == {"https://ok.org/a", "discord.gg/abc", "www.x.io/p"}


def test_masked_link_without_label_keeps_the_allowed_target():
    assert filter_output("[](https://ok.org/a)", ANSWER, allowed_urls=["https://ok.org/a"]) == (
        "https://ok.org/a"
    )
    assert filter_output("[src](https://ok.org/a)", ANSWER, allowed_urls=["https://ok.org/a"]) == (
        "src (https://ok.org/a)"
    )
    assert filter_output("[src](https://evil.com)", ANSWER) == "src"


def test_internal_ids_may_be_given_with_a_hash():
    assert filter_output("Kim wins (#1).", ANSWER, internal_ids=["#1"]) == "Kim wins."


def test_same_time_range_collapses_to_one_time():
    assert filter_output("at 23:51–23:51 Bob said", ANSWER) == "at 23:51 Bob said"
    assert filter_output("from 23:51-23:59", ANSWER) == "from 23:51-23:59"


def test_indentation_is_kept_trailing_spaces_are_not():
    assert filter_output("Points:   \n  - one\n  - two", ANSWER) == "Points:\n  - one\n  - two"


def test_char_cap_boundary_and_ellipsis():
    exact = "x" * ANSWER.max_chars
    assert filter_output(exact, ANSWER) == exact  # exactly at the cap: untouched
    cut = filter_output("a" * 8 + " " + "b" * 20, Limits(3, 10))
    assert cut == "aaaaaaaa…"  # no space left dangling before the ellipsis
    assert len(cut) <= 10


def test_removed_link_keeps_the_sentence_punctuation():
    assert filter_output("See https://evil.com/x.", ANSWER) == "See [link removed]."
    assert filter_output("(https://evil.com/x)", ANSWER) == "([link removed])"
    assert filter_output("join discord.gg/abc now", ANSWER) == "join [link removed] now"
    ok = filter_output("See https://ok.org/a.", ANSWER, allowed_urls=["https://ok.org/a"])
    assert ok == "See https://ok.org/a."


def test_mentions_inside_names_and_slash_mentions_become_plain_text():
    names = {123456: "<@654321> Mallory"}
    assert filter_output("<@123456> wins", ANSWER, names=names) == "someone Mallory wins"
    assert filter_output("use </ban user:123456789>", ANSWER) == "use /ban user"


def test_strip_internal_ids_trims_each_line():
    assert strip_ids("foo #1\n #2 bar", {"1", "2"}) == "foo\nbar"


def test_one_line_is_one_line_of_at_most_max_chars():
    assert one_line("first\nsecond") == "first"
    assert len(one_line("y" * 500)) == 200
    assert one_line("y" * 50, 10) == "y" * 9 + "…"


# ======================================================================== limits
def lim(db, clock, ucd=20, ccd=5, cap=10_000):
    return Limiter(db, LimitConfig(True, ucd, ccd, cap), clock=clock)


def test_claim_is_not_exempt_by_default(db):
    clock = Clock(1000)
    lm = lim(db, clock)
    assert isinstance(lm.claim_cooldown(GUILD, CHAN_A, 1), Ticket)
    assert lm.claim_cooldown(GUILD, CHAN_B, 1) == msg.cooldown_user(20)


async def test_failed_exempt_request_never_touches_the_cooldown(db):
    clock = Clock(1000)
    lm = lim(db, clock)
    t = await lm.acquire(GUILD, CHAN_A, 1)
    await lm.finish(t, ok=True)
    ex = await lm.acquire(GUILD, CHAN_A, 1, exempt=True)  # same instant as the stamp
    await lm.finish(ex, ok=False)
    assert await lm.acquire(GUILD, CHAN_B, 1) == msg.cooldown_user(20)


async def test_failed_requests_leave_usable_cooldown_state(db):
    clock = Clock(1000)
    lm = lim(db, clock)
    t = await lm.acquire(GUILD, CHAN_A, 1)  # first ever: nothing to restore
    await lm.finish(t, ok=False)
    t = await lm.acquire(GUILD, CHAN_A, 1)
    assert isinstance(t, Ticket)
    await lm.finish(t, ok=True)
    clock.advance(25)
    t = await lm.acquire(GUILD, CHAN_A, 1)  # restores the previous (expired) stamp
    await lm.finish(t, ok=False)
    assert lm._user_last[(GUILD, 1)] == 1000 and lm._channel_last[CHAN_A] == 1000
    clock.advance(1)
    assert isinstance(await lm.acquire(GUILD, CHAN_A, 1), Ticket)


async def test_storage_error_during_acquire_hands_everything_back(db):
    clock = Clock(1000)
    lm = lim(db, clock)

    async def busy(*a):
        raise RuntimeError("database is locked")

    db.usage_today = busy
    with pytest.raises(RuntimeError):
        await lm.acquire(GUILD, CHAN_A, 1)
    assert lm._inflight == {} and lm._user_last == {} and lm._channel_last == {}


async def test_daily_cap_refusal_text(db):
    clock = Clock(20_000 * DAY + 3601)  # 01:00:01 UTC: 22 h 59 min left, not 23 h
    lm = lim(db, clock, ucd=0, ccd=0, cap=1)
    first = await lm.acquire(GUILD, CHAN_A, 1)
    assert isinstance(first, Ticket)  # in flight, not finished yet
    refused = await lm.acquire(GUILD, CHAN_A, 2)
    assert refused == msg.daily_cap(1, 1, DAY - 3601)  # in-flight counts: "1/1"
    await lm.finish(first, ok=True)
    assert await lm.acquire(GUILD, CHAN_A, 3) == msg.daily_cap(1, 1, DAY - 3601)


class CountingDict(dict):
    scans = 0

    def items(self):
        CountingDict.scans += 1
        return super().items()


def test_prune_scans_only_when_the_maps_doubled_or_stamps_expired(db):
    clock = Clock(1000)
    lm = lim(db, clock)
    CountingDict.scans = 0
    lm._user_last, lm._channel_last = CountingDict(), CountingDict()
    n = PRUNE_AT // 2 + 10  # each claim stamps a user and a channel
    for u in range(n):
        lm.claim_cooldown(GUILD, u, u)
    assert CountingDict.scans == 2  # one scan (two maps) at PRUNE_AT, none after it
    clock.advance(41)  # every stamp is past twice the longest cooldown now
    lm.claim_cooldown(GUILD, 1, 99_999)
    assert len(lm._user_last) + len(lm._channel_last) == 2


def test_prune_at_exactly_the_threshold(db):
    clock = Clock(10_000)
    lm = lim(db, clock)
    lm._user_last = {(GUILD, i): 0.0 for i in range(PRUNE_AT)}
    lm.claim_cooldown(GUILD, CHAN_A, 1)
    assert len(lm._user_last) == 1


@pytest.mark.parametrize(("ucd", "ccd", "wait"), [(20, 5, 15), (5, 20, 15)])
def test_prune_never_drops_a_stamp_still_in_cooldown(db, ucd, ccd, wait):
    clock = Clock(1000)
    lm = lim(db, clock, ucd=ucd, ccd=ccd)
    assert isinstance(lm.claim_cooldown(GUILD, CHAN_A, 1), Ticket)
    clock.advance(wait)
    for u in range(PRUNE_AT):  # other users elsewhere fill the maps: a prune runs
        lm.claim_cooldown(GUILD, 10**6 + u, 10**6 + u)
    again = lm.claim_cooldown(GUILD, CHAN_A, 1 if ucd > ccd else 2)
    expected = msg.cooldown_user(5) if ucd > ccd else msg.cooldown_channel(5)
    assert again == expected
