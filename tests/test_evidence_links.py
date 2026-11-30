"""EVIDENCE_LINKS (proposal, off by default): one code-built jump link to the deciding message."""

from __future__ import annotations

import json

import pytest

from arbiter import evidence
from arbiter.config import Settings

from .conftest import CHAN_A, CHAN_B, GUILD, NOW, msg
from .fakes.llm import FakeLLM
from .test_pipeline import Rec, make, req, seed_dispute, selector_reply

LINK = "🔗 Deciding message: <https://discord.com/channels/{g}/{c}/{m}>"


def verdict(key, text="⚖️ Kim wins — she cited the menu.", ids=(1, 2)):
    head = {"kind": "verdict", "winner": "Kim", "ids": list(ids)}
    if key is not None:
        head["key"] = key
    return json.dumps(head) + "\n" + text


async def run(db, clock, reply, **cfg):
    arb = FakeLLM([reply])
    r = await make(db, clock, arbiter=arb, evidence_links=True, **cfg).run(req(), Rec())
    return r, arb


def test_off_by_default(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    assert Settings().evidence_links is False  # type: ignore[call-arg]


async def test_off_no_link_and_no_prompt(db, clock):
    await seed_dispute(db)
    arb = FakeLLM([verdict("3")])
    r = await make(db, clock, arbiter=arb).run(req(), Rec())
    assert "discord.com" not in r.text and "🔗" not in r.text
    assert '"key"' not in arb.calls[0]["messages"][0]["content"]


async def test_link_to_deciding_message(db, clock):
    await seed_dispute(db)
    r, arb = await run(db, clock, verdict("3"))
    assert r.kind == "verdict"
    lines = r.text.split("\n")
    assert lines[0] == "⚖️ Kim wins — she cited the menu."
    assert lines[-1] == LINK.format(g=GUILD, c=CHAN_A, m=103)
    assert evidence.KEY_PROMPT in arb.calls[0]["messages"][0]["content"]
    # The stored answer (cache / follow-ups / appeals) has no link.
    v = await db.last_verdict(CHAN_A)
    assert "🔗" not in v.answer and "discord.com" not in v.answer


@pytest.mark.parametrize("key", ["#1", 1, " 1 "])
async def test_key_forms(db, clock, key):
    await seed_dispute(db)
    r, _ = await run(db, clock, verdict(key))
    assert r.text.endswith(f"/{GUILD}/{CHAN_A}/101>")


@pytest.mark.parametrize(
    "key",
    [
        None,  # absent
        "",
        "99",  # no such short id in the window
        "1-3",  # ranges are not a single message
        "1,2",
        True,
        ["1"],
        {"id": "1"},
        "101",  # a REAL message id is not a short id
        "https://discord.com/channels/1000/111/101",  # model-typed URL
        "-1",
        "1e2",
    ],
)
async def test_invalid_key_means_no_line(db, clock, key):
    await seed_dispute(db)
    r, _ = await run(db, clock, verdict(key))
    assert r.kind == "verdict" and "🔗" not in r.text and "discord.com" not in r.text


async def test_model_typed_jump_link_is_removed(db, clock):
    await seed_dispute(db)
    text = "⚖️ Kim wins, see https://discord.com/channels/1000/111/102 and <https://x.test>"
    r, _ = await run(db, clock, verdict(None, text=text))
    assert "discord.com" not in r.text and "x.test" not in r.text


async def test_link_line_does_not_count_against_body_caps(db, clock):
    await seed_dispute(db)
    r, _ = await run(db, clock, verdict("2", text="⚖️ Kim wins.\nline two.\nline three.\nfour."))
    lines = r.text.split("\n")
    assert lines[:3] == ["⚖️ Kim wins.", "line two.", "line three."]
    assert lines[3].endswith(f"/{CHAN_A}/102>") and len(lines) == 4


async def test_short_id_is_never_shown(db, clock):
    await seed_dispute(db)
    r, _ = await run(db, clock, verdict("3", text="⚖️ Kim wins per #3, see msg #3."))
    body = r.text.split("\n")[0]
    assert "#3" not in body and '"key"' not in r.text


# ---------------------------------------------------------------- isolation
async def test_message_outside_window_gets_no_link(db, clock):
    """Another channel's message (same short-id space can't reach it) and a message of this
    channel that the arbiter was not shown (selector path) never get a link."""
    await seed_dispute(db, n_filler=150)
    await db.insert_messages([msg("other channel", author=1, channel=CHAN_B, t=NOW - 100, id=555)])
    sel = FakeLLM([selector_reply(ids=("1", "2"))])
    # Short id "3" exists in the window (msg 103) but was not selected → not shown → no link.
    arb = FakeLLM([verdict("3")])
    r = await make(db, clock, sel, arb, selector_skip_tokens=10, evidence_links=True).run(
        req(), Rec()
    )
    assert r.kind == "verdict" and "🔗" not in r.text


async def test_selector_path_links_a_selected_message(db, clock):
    await seed_dispute(db, n_filler=150)
    sel = FakeLLM([selector_reply(ids=("1", "2"))])
    arb = FakeLLM([verdict("2")])
    r = await make(db, clock, sel, arb, selector_skip_tokens=10, evidence_links=True).run(
        req(), Rec()
    )
    assert r.text.endswith(f"<https://discord.com/channels/{GUILD}/{CHAN_A}/102>")


def test_resolve_rejects_foreign_channel_and_guild():
    shown = [msg("x", id=7, channel=CHAN_B), msg("y", id=8, guild=2000), msg("z", id=9)]
    s2i = {"1": 7, "2": 8, "3": 9, "4": 10}
    kw = {"guild_id": GUILD, "channel_id": CHAN_A}
    assert evidence.resolve({"key": "1"}, s2i, shown, **kw) is None  # other channel
    assert evidence.resolve({"key": "2"}, s2i, shown, **kw) is None  # other guild
    assert evidence.resolve({"key": "4"}, s2i, shown, **kw) is None  # mapped but not shown
    assert evidence.resolve({"key": "3"}, s2i, shown, **kw) == 9


def test_append_link_guards():
    kw = {"guild_id": GUILD, "channel_id": CHAN_A}
    assert evidence.append_link("body", None, **kw) == "body"
    assert evidence.append_link("", 5, **kw) == ""
    assert evidence.append_link("body", -5, **kw) == "body"
    assert evidence.append_link("body", 2**70, **kw) == "body"
    # A body still carrying a URL that isn't an allowed source URL gets no line.
    assert evidence.append_link("see https://a.test", 5, **kw) == "see https://a.test"
    ok = evidence.append_link("see https://a.test", 5, allowed_urls={"https://a.test"}, **kw)
    assert ok.endswith(f"<https://discord.com/channels/{GUILD}/{CHAN_A}/5>")
    assert evidence.is_own_jump_line(ok.split("\n")[1], GUILD, CHAN_A)
    assert not evidence.is_own_jump_line(ok.split("\n")[1], GUILD, CHAN_B)


async def test_answers_never_get_a_link(db, clock):
    await seed_dispute(db)
    reply = json.dumps({"kind": "answer", "winner": None, "key": "1"}) + "\nIt's a fruit."
    r, _ = await run(db, clock, reply)
    assert r.kind == "answer" and "🔗" not in r.text
