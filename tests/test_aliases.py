"""Alias heuristics, AI validation parsing/application, manual commands, ignore list."""

from __future__ import annotations

import pytest

from arbiter.aliases import (
    AliasFeedback,
    AliasStore,
    Candidate,
    extract_candidates,
    format_alias_list,
    normalize,
    parse_alias_feedback,
    validate_alias,
)

from .conftest import GUILD

KNOWN = {1: ["alice", "Alice"], 2: ["bob", "Bob"], 3: ["kim", "Kim"]}


def cands(text, *, author=2, target=1, ignored=()):
    return [
        c.alias
        for c in extract_candidates(
            text=text,
            message_id=50,
            author_id=author,
            reply_to_author_id=target,
            known_names=KNOWN,
            ignored=ignored,
        )
    ]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Al, you're wrong", ["Al"]),
        ("hey Al, no", ["Al"]),
        ("that's not how it works, Al.", ["Al"]),
        ("the Admiral: stop", ["the Admiral"]),
        ("Alice, you're wrong", []),  # real name, not an alias
        ("Kim, back me up", []),  # someone else's real name
        ("Yes, exactly", []),  # stopword
        ("lol, ok", []),
        ("no idea what you mean", []),
        ("Idiot, you're wrong", ["Idiot"]),  # no blocklist: the AI abuse flag handles it
    ],
)
def test_heuristic_candidates(text, expected):
    assert cands(text) == expected


def test_heuristic_requires_reply_to_someone_else():
    assert cands("Al, hi", target=None) == []
    assert cands("Al, hi", author=1, target=1) == []
    assert cands("Al, hi", ignored={"al"}) == []


def test_validate_alias():
    assert validate_alias("Al") is None
    assert validate_alias("x" * 33)
    assert validate_alias("<@123>")
    assert validate_alias("@everyone")
    assert validate_alias("http://x.y")
    assert validate_alias("big idiot") is None  # owner decision: no hard-coded blocklist
    assert validate_alias("Kevin", ignored={"kevin"})
    assert normalize("  The   ADMIRAL ") == "the admiral"


def test_feedback_schema_parsing():
    fb = AliasFeedback.model_validate(
        {
            "confirm": [{"alias": "Al", "user": "u1"}],
            "new": [{"alias": "Bobby", "user": "u2", "message_id": "3"}],
        }
    )
    assert fb.confirm[0].alias == "Al" and fb.new[0].message_id == "3"


def test_lenient_feedback_parsing_never_raises():
    fb = parse_alias_feedback(
        {
            "confirm": [{"alias": "x" * 100, "user": 1}, "junk", {"alias": "", "user": "u1"}],
            "new": [{"alias": "Bobby", "user": "u2", "message_id": 3}, {"alias": "No", "user": 2}],
            "abuse": [{"alias": "Stinky", "user": "u2", "reason": "r" * 200}],
            "reject": None,
        }
    )
    assert len(fb.confirm) == 1 and len(fb.confirm[0].alias) == 64 and fb.confirm[0].user == "1"
    assert [(n.alias, n.message_id) for n in fb.new] == [("Bobby", "3")]
    assert len(fb.abuse[0].reason) == 40 and fb.reject == []
    for garbage in (None, [], "aliases", 5):
        assert parse_alias_feedback(garbage) == AliasFeedback()


async def test_ai_confirmation_on_its_own_word(db):
    """Owner decision: no distinct-observer threshold; the AI's confirmation suffices and
    abuse flags handle poisoning."""
    store = AliasStore(db)
    await store.observe(GUILD, Candidate("Al", 1, 100, 2))
    fb = AliasFeedback.model_validate({"confirm": [{"alias": "al", "user": "u1"}]})
    users = {"u1": 1, "u2": 2}
    await store.apply_ai(GUILD, fb, allowed_users=users, allowed_messages={}, message_authors={})
    assert await store.injectable(GUILD, [1]) == {1: ["Al"]}
    # an unknown user key or an alias that was never a candidate is ignored
    fb2 = AliasFeedback.model_validate(
        {"confirm": [{"alias": "Ghost", "user": "u1"}, {"alias": "al", "user": "u9"}]}
    )
    await store.apply_ai(GUILD, fb2, allowed_users=users, allowed_messages={}, message_authors={})
    assert await store.injectable(GUILD, [1]) == {1: ["Al"]}


async def test_ai_new_rejections_abuse_and_unknown_refs(db):
    store = AliasStore(db)
    fb = AliasFeedback.model_validate(
        {
            "new": [
                {"alias": "Bobby", "user": "u2", "message_id": "7"},
                {"alias": "Ghost", "user": "u9", "message_id": "7"},  # unknown user
                {"alias": "Nope", "user": "u2", "message_id": "999"},  # unknown message
                {"alias": "Self", "user": "u1", "message_id": "7"},  # observer == target
            ],
            "abuse": [{"alias": "Stinky", "user": "u2", "reason": "mocking"}],
        }
    )
    stats = await store.apply_ai(
        GUILD,
        fb,
        allowed_users={"u1": 1, "u2": 2},
        allowed_messages={"7": 700},
        message_authors={700: 1},
    )
    assert stats["new"] == 1 and stats["abuse"] == 1
    assert (await db.get_alias(GUILD, "bobby", 2))["status"] == "candidate"
    assert (await db.get_alias(GUILD, "stinky", 2))["status"] == "abuse"
    assert await db.get_alias(GUILD, "ghost", 9) is None
    # abuse-flagged aliases are never re-learned or injected
    await store.observe(GUILD, Candidate("Stinky", 2, 701, 3))
    assert (await db.get_alias(GUILD, "stinky", 2))["status"] == "abuse"
    rej = AliasFeedback.model_validate({"reject": [{"alias": "Bobby", "user": "u2"}]})
    await store.apply_ai(
        GUILD, rej, allowed_users={"u2": 2}, allowed_messages={}, message_authors={}
    )
    assert (await db.get_alias(GUILD, "bobby", 2))["status"] == "rejected"


async def test_manual_always_wins(db):
    store = AliasStore(db)
    assert await store.set_manual(GUILD, 1, "Al") is None
    fb = AliasFeedback.model_validate(
        {"reject": [{"alias": "Al", "user": "u1"}], "abuse": [{"alias": "Al", "user": "u1"}]}
    )
    await store.apply_ai(
        GUILD, fb, allowed_users={"u1": 1}, allowed_messages={}, message_authors={}
    )
    assert await store.injectable(GUILD, [1]) == {1: ["Al"]}


async def test_remove_and_ignore(db):
    store = AliasStore(db)
    await store.set_manual(GUILD, 1, "Kevin")
    assert await store.remove(GUILD, 1, "kevin")
    assert await store.injectable(GUILD, [1]) == {}
    await store.observe(GUILD, Candidate("Kevin", 1, 5, 2))  # tombstone: not re-learned
    assert (await db.get_alias(GUILD, "kevin", 1))["status"] == "rejected"
    assert await store.ignore(GUILD, "Noob") is None
    assert await store.set_manual(GUILD, 2, "noob")  # refused: ignored word
    await store.observe(GUILD, Candidate("Noob", 2, 6, 3))
    assert await db.get_alias(GUILD, "noob", 2) is None
    assert await store.set_manual(GUILD, 2, "x" * 33)  # length cap


async def test_alias_list_format(db):
    store = AliasStore(db)
    await store.set_manual(GUILD, 1, "Al")
    rows = await db.list_aliases(GUILD, ["confirmed", "manual"])
    out = format_alias_list(rows, {1: "Alice"})
    assert "**Alice**: Al ✎" in out
    assert format_alias_list([], {}) == "No known aliases yet."
