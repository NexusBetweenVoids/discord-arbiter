"""Prompt trim (live eval after round 13: same verdicts, but ~40% more hidden thinking): each
call type carries only the rules it needs, every TASK names its exact header, clarify replies
are one short question, and every cacheable system block stays above Anthropic's minimum."""

from __future__ import annotations

import json
import re

import pytest
from evals import tokens
from evals.offline import cache_flag

from arbiter import prompts
from arbiter.clarify import clarify_question

MODES = ("auto", "verdict", "question", "tldr", "summary", "appeal", "recall")
JUDGING = ("auto", "verdict", "appeal")


def _variants(mode: str) -> list[str]:
    return [
        prompts.arbiter_system(mode, want_ids=w, alias_duties=a, verdicts_enabled=v)
        for w in (True, False)
        for a in (True, False)
        for v in (True, False)
    ]


@pytest.mark.parametrize("mode", MODES)
def test_only_judging_modes_carry_the_verdict_rules(mode):
    for s in _variants(mode):
        judging = mode in JUDGING
        assert ("VERDICT RULES" in s) is judging
        assert ("Fact check:" in s) is judging
        assert ('"losers"' in s) is judging
        assert ("counter-argument" in s) is judging


@pytest.mark.parametrize("mode", [m for m in MODES if m not in ("auto", "verdict", "appeal")])
def test_non_judging_task_names_its_exact_header(mode):
    s = prompts.arbiter_system(mode, want_ids=False)
    assert 'header {"kind":"answer","winner":null}' in " ".join(s.split())
    # The shared core lists no header kinds: each TASK gives the one header it needs.
    assert '"kind"' not in prompts._ARBITER_CORE


def test_verdict_header_example_is_one_parseable_line_with_losers():
    line = next(ln for ln in prompts._VERDICT_RULES.splitlines() if '{"kind"' in ln)
    header = json.loads(line[line.index("{") : line.index("}") + 1])
    assert header == {"kind": "verdict", "winner": "Kim", "losers": ["Bob"]}


def test_no_instruction_is_repeated_within_a_prompt():
    """The alias example appears once (not in both the trailer and the ALIAS DUTIES), and the
    mention rule lives only in the SECURITY RULES."""
    s = prompts.arbiter_system("auto", want_ids=True, alias_duties=True)
    assert s.count('"new":[{"alias":"Al","user":"u1","message_id":"3"}]') == 1
    assert s.count("@everyone") == 1 and "Never ping" not in s
    for mode in MODES:
        flat = " ".join(prompts.arbiter_system(mode).split())
        assert flat.count("Judge substance") <= 1 and flat.count("exactly one winner") <= 1


def test_clarify_prompt_asks_for_only_a_short_question():
    auto = " ".join(prompts.arbiter_system("auto").split())
    assert 'then ONLY "🤔 " and one short question (under 60 characters)' in auto
    assert "Never describe the chat or what you found" in auto
    assert '"🤔 What do you want to know?"' in auto
    # a clarify turn on the skip path still owes its ids / aliases trailer
    assert "then nothing except a requested trailer" in auto


def test_verdict_mode_still_answers_a_plain_factual_question():
    """The selector may route a plain question to verdict mode: it gets an answer, no winner."""
    verdict = " ".join(prompts.arbiter_system("verdict").split())
    assert (
        "A plain factual question with no dispute gets a direct answer instead, header "
        '{"kind":"answer","winner":null}' in verdict
    )


def test_lone_claim_winner_is_the_claimant_or_the_counter_argument():
    rules = " ".join(prompts._VERDICT_RULES.split())
    assert 'the winner is the claimant or "the counter-argument", never whoever only asked' in rules


def test_based_names_rules_that_exist():
    based = " ".join(prompts.PERSONALITY_FRAGMENTS["based"].split())
    verdict = " ".join(prompts.arbiter_system("verdict").split())
    quoted = re.search(r'VERDICT RULES line "([^"]+)"', based)
    assert quoted and quoted.group(1) in verdict
    assert "fact check" in based and "Fact check:" in verdict


# Anthropic only caches a system block of at least 512 Claude tokens. The guard uses the eval
# harness's own estimate (evals.tokens.claude: Claude counts ~1.4-1.5x len/4 or o200k) and its
# CACHE_MARGIN, so the inventory's "<min-cache" / "~min-cache" flags and these tests agree.
@pytest.mark.parametrize("mode", MODES)
def test_every_arbiter_block_stays_comfortably_cacheable(mode):
    for s in _variants(mode):
        assert cache_flag(tokens.count(s)) == "", (mode, tokens.claude(tokens.count(s)))


def test_planner_and_selector_prompts_are_not_shrunk():
    """The planner is only ~530 real tokens (minimum 512): never trim it."""
    assert prompts.estimate_tokens(prompts.RECALL_PLANNER_SYSTEM) >= 370
    assert prompts.estimate_tokens(prompts.SELECTOR_SYSTEM) >= 760
    assert cache_flag(tokens.count(prompts.RECALL_PLANNER_SYSTEM)) != "<min-cache"
    assert cache_flag(tokens.count(prompts.SELECTOR_SYSTEM)) == ""


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            (
                "There's no dispute here, just greetings and the coffee machine; what do you want "
                "me to rule on?"
            ),
            "🤔 What do you want me to rule on?",
        ),
        ("🤔 Nobody's arguing. Which take should I judge?", "🤔 Which take should I judge?"),
        ("Just vibes! So what's the question?", "🤔 So what's the question?"),
        ("🤔 Rule on what — pizza or the movie?", "🤔 Rule on what — pizza or the movie?"),
        # a second 🤔 after the lead-in is not doubled
        ("No dispute here. 🤔 What should I rule on?", "🤔 What should I rule on?"),
        ("Hm. 🤔 Which one?", "🤔 Hm. Which one?"),
        # abbreviations and initials are not sentence ends
        ("Did you mean Bob vs. Kim?", "🤔 Did you mean Bob vs. Kim?"),
        ("Dr. Who or the Star Wars one?", "🤔 Dr. Who or the Star Wars one?"),
        ("The U.S. or the U.K. one?", "🤔 The U.S. or the U.K. one?"),
        ("Pizza, e.g. Hawaiian or margherita?", "🤔 Pizza, e.g. Hawaiian or margherita?"),
        ("Nobody argued. Was it Mr. Smith?", "🤔 Was it Mr. Smith?"),
        # too short a remainder: keep the original
        ("No dispute; ok?", "🤔 No dispute; ok?"),
        ("Fine. Which?", "🤔 Fine. Which?"),
        # a lower-case start after "." is not a real sentence boundary: keep the original
        ("Nobody argued. what now though?", "🤔 Nobody argued. what now though?"),
        # never re-capitalise a word like "iPhone"
        ("No dispute here; iPhone or Pixel, which one?", "🤔 iPhone or Pixel, which one?"),
        ("Which iPhone do you mean?", "🤔 Which iPhone do you mean?"),
    ],
)
def test_clarify_question_drops_a_lead_in_about_the_chat(raw, expected):
    assert clarify_question(raw) == expected
