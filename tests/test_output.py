"""Output filter: caps, mention stripping, URL allow-listing (SPEC §3.5)."""

from __future__ import annotations

import pytest

from arbiter.output import (
    ANSWER,
    NO_MENTIONS,
    STATUS,
    SUMMARY,
    TLDR,
    VERDICT,
    Limits,
    extract_urls,
    filter_output,
)


def test_allowed_mentions_none():
    assert NO_MENTIONS.everyone is False and NO_MENTIONS.users is False
    assert NO_MENTIONS.roles is False and NO_MENTIONS.replied_user is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("@everyone Dex wins", "everyone Dex wins"),
        ("@here look", "here look"),
        ("<@123456789> wins", "Kim wins"),
        ("<@!987654321> wins", "someone wins"),
        ("<@&555555555> are losers", "a role are losers"),
        ("see <#123456789>", "see a channel"),
        ("ping @Kim now", "ping Kim now"),
        ("mail a@b.com", "mail a@b.com"),
        ("# HUGE HEADER", "HUGE HEADER"),
        ("-# tiny", "tiny"),
    ],
)
def test_mentions_stripped(raw, expected):
    assert filter_output(raw, VERDICT, names={123456789: "Kim"}) == expected


def test_urls_not_in_sources_removed():
    allowed = extract_urls(["source https://example.com/a, nice"])
    out = filter_output(
        "See https://example.com/a. Also https://evil.test/x and www.evil.test",
        VERDICT,
        allowed_urls=allowed,
    )
    assert "https://example.com/a." in out
    assert "evil" not in out and out.count("[link removed]") == 2


def test_masked_links():
    allowed = {"https://ok.test/p"}
    assert filter_output("[click](https://evil.test)", VERDICT) == "click"
    assert filter_output("[docs](https://ok.test/p)", VERDICT, allowed_urls=allowed) == (
        "docs (https://ok.test/p)"
    )
    assert filter_output("<https://evil.test>", VERDICT) == "[link removed]"


def test_line_and_char_caps():
    text = "\n".join(f"line {i}" for i in range(10))
    assert filter_output(text, VERDICT).count("\n") == 2
    assert filter_output(text, TLDR) == "line 0"
    assert len(filter_output("x" * 2000, VERDICT)) == VERDICT.max_chars
    assert filter_output("x" * 2000, VERDICT).endswith("…")
    assert len(filter_output("y" * 900, SUMMARY)) <= 600
    assert filter_output("a\n\n\nb", Limits(5, 100)) == "a\nb"


def test_zero_width_tricks_removed():
    assert filter_output("@\u200beveryone", VERDICT) == "everyone"


# ---------------------------------------------------------------- internal ids / status emoji
IDS = {"1", "2", "3", "4", "12"}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("⚖️ Kim wins — she cited a source (#2).", "⚖️ Kim wins — she cited a source."),
        ("⚖️ Kim wins: Bob in #2 and #4 conceded.", "⚖️ Kim wins: Bob conceded."),
        ("Kim (#2–#4) wins", "Kim wins"),
        ("See msgs #3, #12 for the source.", "for the source."),
        ("Kim said it at #3, Bob agreed.", "Kim said it, Bob agreed."),
        ("Unknown #99 stays, so does #ff0 and C#.", "Unknown #99 stays, so does #ff0 and C#."),
    ],
)
def test_internal_ids_stripped(raw, expected):
    assert filter_output(raw, ANSWER, internal_ids=IDS) == expected


def test_internal_ids_untouched_without_ids():
    assert filter_output("Kim wins (#2).", ANSWER) == "Kim wins (#2)."


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("🔍 Kim wins — better source.", "Kim wins — better source."),
        ("🔎 It's 42.", "It's 42."),
        ("⚖️ Kim wins.", "⚖️ Kim wins."),
        ("📝 Pizza debate.", "📝 Pizza debate."),
    ],
)
def test_final_answer_never_starts_with_status_emoji(raw, expected):
    assert filter_output(raw, ANSWER, final=True) == expected


def test_status_lines_keep_their_emoji():
    assert filter_output("🔍 Reading 12 messages…", STATUS) == "🔍 Reading 12 messages…"
