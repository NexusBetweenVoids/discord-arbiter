"""Round 13 (prompt & token efficiency): cache-stable prompt prefixes, the fact-check rule,
no wasted trailer ids on tldr/summary, alias-only trailers, reasoning-aware output budgets."""

from __future__ import annotations

import json
import os

from arbiter import prompts
from arbiter.llm import REASONING_OFF
from arbiter.pipeline import (
    ARBITER_MAX_TOKENS,
    REASONING_ALLOWANCE,
    RETRY_BUDGET_FACTOR,
    SELECTOR_MAX_TOKENS,
    output_budget,
)

from .conftest import GUILD
from .fakes.llm import FakeLLM
from .test_pipeline import Rec, make, req, seed_dispute, selector_reply, verdict_reply

MODES = ("auto", "verdict", "question", "tldr", "summary", "appeal", "recall")


def _variants() -> list[str]:
    return [
        prompts.arbiter_system(m, want_ids=w, alias_duties=a, verdicts_enabled=v)
        for m in MODES
        for w in (True, False)
        for a in (True, False)
        for v in (True, False)
    ]


def test_every_system_prompt_starts_with_the_same_safety_block():
    head = prompts._SAFETY
    for s in [*_variants(), prompts.SELECTOR_SYSTEM, prompts.RECALL_PLANNER_SYSTEM]:
        assert s.startswith(head)


def test_arbiter_prompts_share_the_core_and_vary_only_at_the_end():
    for s in _variants():
        assert s.startswith(prompts._ARBITER_CORE)
    judging = [prompts.arbiter_system(m) for m in ("auto", "verdict", "appeal")]
    prefix = prompts._ARBITER_CORE + "\n\n" + prompts._VERDICT_RULES
    assert all(s.startswith(prefix) for s in judging)
    # The common prefix of all variants is the whole core (cacheable by prefix providers).
    assert os.path.commonprefix(_variants()).startswith(prompts._ARBITER_CORE)  # noqa: RUF071


def test_fact_check_rule_is_in_judging_prompts():
    for m in ("auto", "verdict", "appeal"):
        s = prompts.arbiter_system(m)
        assert "Check claims against your" in s and "factually wrong" in s
    assert "factually wrong" not in prompts.arbiter_system("tldr")


def test_trailer_variants():
    ids = prompts.arbiter_system("auto", want_ids=True, alias_duties=True)
    # one combined trailer line: ids and aliases in the same object
    assert prompts.TRAILER_IDS_ALIASES in ids and "ALIAS DUTIES" in ids
    assert '{"ids":[3],"aliases":{' in ids and "never a second trailer line" in ids
    assert '{"ids":[<short ids>]}' not in ids
    plain = prompts.arbiter_system("auto", want_ids=True)
    assert '{"ids":[<short ids>]}' in plain and "aliases" not in plain
    alias_only = prompts.arbiter_system("tldr", want_ids=False, alias_duties=True)
    assert '{"ids"' not in alias_only and '{"aliases":{…}}' in alias_only
    assert "ALIAS DUTIES" in alias_only
    none = prompts.arbiter_system("verdict", want_ids=False)
    assert "Nothing after the reply text" in none and "ALIAS DUTIES" not in none


async def test_tldr_skip_path_asks_for_no_ids_but_still_reads_alias_trailer(db, clock):
    await seed_dispute(db)
    await db.upsert_member(GUILD, 1, "kim", "Kim")
    await db.upsert_member(GUILD, 2, "bob", "Bob")
    trailer = {"aliases": {"new": [{"alias": "Kimmy", "user": "u2", "message_id": "1"}]}}
    arb = FakeLLM(
        [
            '{"kind":"answer","winner":null}\n📝 Pineapple pizza: Kim for, Bob against.\n'
            + json.dumps(trailer)
        ]
    )
    r = await make(db, clock, arbiter=arb).run(req("tldr"), Rec())
    assert r.kind == "answer" and r.text.startswith("📝") and "aliases" not in r.text
    system = arb.calls[0]["messages"][0]["content"]
    assert '{"ids"' not in system and "ALIAS DUTIES" in system
    assert (await db.get_alias(GUILD, "kimmy", 1))["status"] == "candidate"


async def test_auto_skip_path_still_asks_for_ids(db, clock):
    await seed_dispute(db)
    arb = FakeLLM(['{"kind":"verdict","winner":"Kim"}\n⚖️ Kim wins — fair.\n{"ids":["1-2"]}'])
    r = await make(db, clock, arbiter=arb).run(req(), Rec())
    assert r.kind == "verdict"
    assert prompts.TRAILER_IDS_ALIASES in arb.calls[0]["messages"][0]["content"]
    assert arb.calls[0]["max_tokens"] <= 2 * ARBITER_MAX_TOKENS


def test_output_budget_adds_room_for_reasoning_only_when_on():
    class M:
        def __init__(self, reasoning):
            self.reasoning = reasoning

    assert output_budget(M(dict(REASONING_OFF)), 600) == 600
    assert output_budget(FakeLLM(), 600) == 600  # no attribute: treated as off
    assert output_budget(M({"effort": "low", "exclude": True}), 600) == 600 + REASONING_ALLOWANCE
    assert output_budget(M(None), 600) == 600 + REASONING_ALLOWANCE  # provider default
    assert SELECTOR_MAX_TOKENS >= 1000


def test_output_budget_sees_through_the_resilient_wrapper():
    """Round 12 wraps the clients in ResilientChat: the reasoning setting of the primary (or of
    the fallback, which may answer the same call) still decides the allowance."""
    from arbiter.resilience import ResilientChat

    class M(FakeLLM):
        def __init__(self, reasoning):
            super().__init__()
            self.reasoning = reasoning

    off, on = M(dict(REASONING_OFF)), M({"effort": "low", "exclude": True})
    assert output_budget(ResilientChat(off), 600) == 600
    assert output_budget(ResilientChat(on), 600) == 600 + REASONING_ALLOWANCE
    assert output_budget(ResilientChat(off, fallback=on), 600) == 600 + REASONING_ALLOWANCE


def test_based_relaxes_the_fact_check_and_other_personalities_keep_it():
    """The fact-check rule sits in the VERDICT RULES; `based` (vibes rulings allowed, with a
    wink) names it as relaxed, the other personalities pick the winner on the facts."""
    based = " ".join(prompts.PERSONALITY_FRAGMENTS["based"].split())
    assert 'who asked" and its fact check are relaxed' in based
    for name in ("spicy", "roast"):
        assert "fact check" not in prompts.PERSONALITY_FRAGMENTS[name]
    verdict = prompts.with_personality(prompts.arbiter_system("verdict"), "based")
    assert "Check claims against your" in verdict  # still there; based says it's relaxed
    stable, fragment = prompts.split_cacheable(verdict)
    assert stable == prompts.arbiter_system("verdict")
    assert fragment == prompts.PERSONALITY_FRAGMENTS["based"]


async def test_selector_retry_doubles_the_first_attempts_effective_budget(db, clock):
    """With reasoning on, attempt 1 is SELECTOR_MAX_TOKENS + the allowance; the retry
    (reasoning off) gets RETRY_BUDGET_FACTOR times that, never less than attempt 1."""

    class Reasoning(FakeLLM):
        reasoning = {"effort": "low", "exclude": True}  # noqa: RUF012

    await seed_dispute(db, n_filler=150)
    sel = Reasoning(["not json at all", selector_reply(ids=("1", "2"))])
    r = await make(db, clock, sel, FakeLLM([verdict_reply()]), selector_skip_tokens=10).run(
        req(), Rec()
    )
    assert r.kind == "verdict" and len(sel.calls) == 2
    first, retry = sel.calls
    assert first["max_tokens"] == SELECTOR_MAX_TOKENS + REASONING_ALLOWANCE
    assert retry["reasoning_off"] is True
    assert retry["max_tokens"] == RETRY_BUDGET_FACTOR * first["max_tokens"]
    # Reasoning off: no allowance, and the retry still doubles.
    sel2 = FakeLLM(["nope", selector_reply(ids=("1", "2"))])
    await make(db, clock, sel2, FakeLLM([verdict_reply()]), selector_skip_tokens=10).run(
        req("judge it again"), Rec()
    )
    assert [c["max_tokens"] for c in sel2.calls] == [
        SELECTOR_MAX_TOKENS,
        RETRY_BUDGET_FACTOR * SELECTOR_MAX_TOKENS,
    ]
