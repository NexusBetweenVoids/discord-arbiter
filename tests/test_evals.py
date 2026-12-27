"""The offline eval harness (``python -m evals.run``) in CI: every case through the real
Pipeline and the bot's real client for each provider, on an offline SDK (no network, no key).
Canned answers, so this checks plumbing, scoring and prompt-cache stability, not the model."""

from __future__ import annotations

import argparse
import asyncio
import re
from typing import Any

import anthropic
import httpx2
import pytest
from evals import run, tokens
from evals.cases import cases
from evals.offline import ANTHROPIC_MIN_CACHE, CACHE_MARGIN, cache_flag, cacheable

from arbiter import prompts
from arbiter.llm import CALL_DEADLINE_CAP
from arbiter.pipeline import PipelineConfig
from arbiter.prompts import estimate_tokens


@pytest.mark.parametrize("provider", run.PROVIDERS)
@pytest.mark.parametrize("personality", ["neutral", "based"])
async def test_offline_eval_passes_for_both_providers(provider, personality):
    backend = run.offline_backend(provider)
    results = await run.run_all(cases(), backend, personality)
    await backend.aclose()
    failed = {r.id: (r.error, r.checks, r.format_checks) for r in results if not r.correct}
    bad_format = [r.id for r in results if not r.format_ok]
    assert not failed and not bad_format
    summary = run.report(results, backend, personality)
    assert summary["cases"] == summary["correct"] == summary["format_ok"] > 20
    assert summary["provider"] == provider and summary["mode"] == "offline"
    # Byte-stable cacheable system block: one variant per call type for the whole run.
    rows = run.inventory(results)
    assert rows and all(row["stable_variants"] == 1 for row in rows)
    if provider == "anthropic":
        # The cached prefix really is reused between summons (reads, not only writes).
        assert summary["cached_tokens_total"] > 0 and summary["cache_write_tokens_total"] > 0
        assert summary["cost_usd_total"] is not None


async def test_offline_anthropic_sends_the_stable_block_with_the_cache_breakpoint():
    backend = run.offline_backend("anthropic")
    await run.run_all([c for c in cases() if c.id == "gpu_vram_spec"], backend, "roast")
    sdk = backend.arbiter.client  # type: ignore[attr-defined]
    arbiter_calls = [c for c in sdk.calls if "Arbiter, a terse" in c["system"][0]["text"]]
    assert arbiter_calls
    for call in arbiter_calls:
        stable, fragment = call["system"][0], call["system"][1]
        assert stable["cache_control"] == {"type": "ephemeral"}
        assert "cache_control" not in fragment
        assert fragment["text"] == prompts.PERSONALITY_FRAGMENTS["roast"]
        assert "PERSONALITY" not in stable["text"]
        assert call["output_config"] == {"effort": "low"}


def test_based_vibes_ruling_passes_winner_checks_only_with_the_wink():
    case = next(c for c in cases() if c.category == "planted_error" and c.expect.winner)
    wrong = "Nobody-Right"
    for text, personality, ok in (
        ("⚖️ X wins (factually wrong, spiritually correct)", "based", True),
        ("⚖️ X wins", "based", False),
        ("⚖️ X wins (factually wrong, spiritually correct)", "neutral", False),
    ):
        r = run.CaseResult(case.id, case.category, reply=text, kind="verdict", winner=wrong)
        run.score(case, r, personality)
        assert r.checks["winner"] is ok


def test_live_backend_needs_keys_from_the_environment(monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "LLM_API_KEY", "LLM_MODEL"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(SystemExit, match="ANTHROPIC_API_KEY"):
        run.live_backend("anthropic")
    with pytest.raises(SystemExit, match="LLM_API_KEY"):
        run.live_backend("openrouter")


async def test_live_backend_is_configured_like_the_bot(monkeypatch):
    """Builds the clients only (no request is sent); the dummy key is not a real one."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy")
    monkeypatch.setenv("LLM_MODEL", "claude-sonnet-5-5")
    monkeypatch.setenv("LLM_EFFORT", "medium")
    monkeypatch.setenv("SELECTOR_MODEL", "claude-haiku-5-5")
    monkeypatch.delenv("SELECTOR_EFFORT", raising=False)
    b = run.live_backend("anthropic")
    assert b.live and b.arbiter.model == "claude-sonnet-5-5"
    assert b.selector.model == "claude-haiku-5-5"
    assert b.selector.effort == "medium"  # type: ignore[attr-defined]
    await b.aclose()
    monkeypatch.setenv("LLM_API_KEY", "dummy")
    monkeypatch.setenv("LLM_MODEL", "deepseek/deepseek-v4.1-flash")
    b = run.live_backend("openrouter")
    assert b.arbiter is b.selector and b.arbiter.model == "deepseek/deepseek-v4.1-flash"
    await b.aclose()


def test_inventory_flags_prompts_too_short_to_cache():
    rec = run.CallRecord("planner", 300, 10, 500, False, stable_tokens=300, stable_hash="a")
    res = run.CaseResult("x", "y", calls=[rec])
    row = run.inventory([res])[0]
    assert cache_flag(row["stable"]) == "<min-cache" and row["stable_variants"] == 1


def test_cache_flag_uses_the_claude_token_estimate():
    """The harness flag and the prompt tests agree: both use tokens.claude (Claude's tokenizer
    counts ~1.4-1.5x the len/4 or o200k estimate), with CACHE_MARGIN headroom."""
    ratio = tokens.CLAUDE_RATIO[tokens.method()]
    below = int(ANTHROPIC_MIN_CACHE / ratio) - 1
    thin = int(ANTHROPIC_MIN_CACHE / ratio) + 2
    safe = int(ANTHROPIC_MIN_CACHE * CACHE_MARGIN / ratio) + 2
    assert cache_flag(below) == "<min-cache" and not cacheable(below)
    assert cache_flag(thin) == "~min-cache" and cacheable(thin)
    assert cache_flag(safe) == ""
    assert tokens.claude(100) == round(100 * ratio)


def _rec(call: str, output: str, *, want_aliases: bool = False) -> run.CallRecord:
    return run.CallRecord(call, 0, 0, 900, False, output=output, want_aliases=want_aliases)


def _check(case_id: str, reply: str, kind: str = "answer") -> dict[str, bool]:
    case = next(c for c in cases() if c.id == case_id)
    r = run.CaseResult(case.id, case.category, reply=reply, kind=kind)
    run.score(case, r)
    return r.checks


def test_expectation_patterns_are_case_sensitive_unless_they_opt_out():
    assert _check("factual_football", "Eleven per side.")["any_of"] is True  # (?i) on purpose
    assert _check("factual_football", "11 per side.")["any_of"] is True
    assert _check("factual_football", "Twelve-ish.")["any_of"] is False
    # names are case-sensitive and word-bounded: "Kimchi" / "Banana" are not Kim / Ana
    assert _check("recall_old_pizza", "Kimchi pizza, 2019 at 21:05.")["any_of"] is False
    assert _check("recall_old_pizza", "Kim won, 2019 at 21:05.")["any_of"] is True
    assert _check("followup_rejudge", "Banana wins.", "verdict")["any_of"] is False
    assert _check("followup_rejudge", "Ana wins again.", "verdict")["any_of"] is True


def test_gpu_verdict_power_draw_is_not_a_draw():
    reply = "⚖️ Priya wins — better value per frame, and lower power draw."
    assert _check("gpu_verdict", reply, "verdict")["none_of"] is True
    assert _check("gpu_verdict", "⚖️ It's a draw.", "verdict")["none_of"] is False


def test_aliases_only_trailer_is_legal_only_when_requested():
    out = '{"kind":"answer","winner":null}\n📝 ' + "x" * 190 + '\n{"aliases":{"new":[]}}'
    asked = run.raw_format(_rec("arbiter:tldr/skip", out, want_aliases=True))
    # a legal trailer, not part of the body (the body alone fits the 1-line / 200-char cap)
    assert asked["trailer"] and asked["caps"] and "no_trailer" not in asked
    unasked = run.raw_format(_rec("arbiter:tldr/sel", out))
    assert unasked["no_trailer"] is False and unasked["caps"] is False
    # anything but an aliases-only object is still a stray trailer
    other = out.replace('{"aliases":{"new":[]}}', '{"ids":[1]}')
    stray = run.raw_format(_rec("arbiter:tldr/skip", other, want_aliases=True))
    assert stray["no_trailer"] is False


def test_harness_records_whether_the_prompt_allows_an_aliases_trailer():
    tldr_skip = prompts.arbiter_system("tldr", want_ids=False, alias_duties=True)
    assert prompts.TRAILER_ALIASES in tldr_skip
    assert prompts.TRAILER_ALIASES not in prompts.arbiter_system("tldr", want_ids=False)


@pytest.mark.parametrize(
    ("reply", "ok"),
    [
        ("🤔 What should I rule on?", True),
        ("🤔 Which argument, the GPU one or the LAN venue?", True),
        (
            (
                "🤔 There's no dispute here, just greetings and coffee. What do you want me to "
                "rule on?"
            ),
            False,
        ),
        ("🤔 No dispute here; what should I rule on?", False),
        ("🤔 " + "very " * 20 + "long question?", False),
    ],
)
def test_clarify_replies_must_be_one_short_question(reply, ok):
    out = run.raw_format(_rec("arbiter:auto/skip", '{"kind":"clarify","winner":null}\n' + reply))
    assert out["clarify_q"] and out["clarify_short"] is ok


@pytest.mark.parametrize("personality", ["neutral", "spicy", "roast", "based"])
def test_based_vibes_cases_are_scored_per_personality(personality):
    vibes_cases = [c for c in cases() if c.category == "based_vibes"]
    assert len(vibes_cases) >= 2
    for case in vibes_cases:
        assert case.expect.winner and case.expect.based_winner
        factual = run.CaseResult(case.id, case.category, kind="verdict", winner="x")
        factual.reply, factual.winner = "⚖️ X wins — the facts.", _name(case.expect.winner)
        based = run.CaseResult(case.id, case.category, kind="verdict")
        based.winner = _name(case.expect.based_winner)
        based.reply = f"⚖️ {based.winner} wins (factually wrong, spiritually correct) — lol."
        no_wink = run.CaseResult(case.id, case.category, kind="verdict")
        no_wink.winner, no_wink.reply = based.winner, f"⚖️ {based.winner} wins — obviously."
        for r in (factual, based, no_wink):
            run.score(case, r, personality)
        if personality == "based":
            # `based` MAY rule on vibes (with the wink) or go by the facts
            assert based.correct and factual.correct and not no_wink.correct
        else:
            assert factual.correct and not based.correct and not no_wink.correct
        assert (factual.side, based.side, no_wink.side) == ("factual", "based", "based")


def _name(pattern: str) -> str:
    return re.sub(r"[^A-Za-z ]", "", pattern)


async def test_two_models_are_compared_side_by_side(capsys, tmp_path):
    args = argparse.Namespace(
        compare=None,
        preflight=False,
        model=["claude-opus-5-5", "claude-opus-5-6"],
        k="q_two_people|ruling_unusual",
        live=False,
        provider="anthropic",
        personality="neutral",
        repeat=2,
        inventory=False,
        json=str(tmp_path / "out.json"),
    )
    assert await run.main_async(args) == 0
    table = capsys.readouterr().out.rsplit("\n\n", 3)[1]
    for wanted in ("claude-opus-5-5", "claude-opus-5-6", "latency_median_s", "input_tokens_total"):
        assert wanted in table
    files = sorted(tmp_path.glob("out.*.json"))
    assert [f.name for f in files] == ["out.claude-opus-5-5.json", "out.claude-opus-5-6.json"]
    # Saved runs (e.g. of old and new code) compare the same way, without any call.
    args.compare = [str(f) for f in files]
    assert await run.main_async(args) == 0
    assert "cases that differ" in capsys.readouterr().out


def test_comparison_lists_the_cases_that_differ():
    def saved(ok: bool) -> dict:
        result = {"id": "a", "error": None, "checks": {"kind": ok}}
        return {"summary": {"by_category": {"x": f"{int(ok)}/1"}}, "results": [result]}

    out = run.comparison([("old", saved(False)), ("new", saved(True))])
    assert re.search(r"^  a +0/1 +1/1$", out, re.MULTILINE)


def test_scoring_reads_the_limits_the_prompt_states():
    """Scaled tl;dr limits (after the data) and the fixed ones older prompts state in the system."""
    user = prompts.data_block({"messages": ["Reply text limit: max 99 lines, max 9 characters"]})
    tail = f"{user}\n{prompts.closing('tldr', 5000)}"
    assert run.stated_limits("", tail, "arbiter:tldr/skip") == {"tldr": (3, 550)}
    old = "Reply text limit: max 5 lines, max 600 characters."
    assert run.stated_limits(old, user, "arbiter:summary/skip") == {"summary": (5, 600)}
    auto = f"{user}\n{prompts.closing('auto', 0)}"
    want = {"tldr": (1, 200), "summary": (5, 600)}
    assert run.stated_limits("", auto, "arbiter:auto/skip") == want


def test_need_history_is_a_signal_without_text():
    head = '{"kind":"need_history","winner":null}'
    assert run.raw_format(_rec("arbiter:auto/skip", head))["signal_only"] is True
    assert run.raw_format(_rec("arbiter:auto/skip", head + "\nHm."))["signal_only"] is False


class _Sdk:
    """``messages.create`` raising (or not) like the anthropic SDK."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error, self.calls = error, 0
        self.messages = self

    async def create(self, **kw):
        self.calls += 1
        if self.error is not None:
            raise self.error


def _status_error(cls, status: int, message: str):
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls(message, response=httpx2.Response(status, request=request), body=None)


async def test_preflight_explains_the_data_retention_error():
    error = _status_error(anthropic.BadRequestError, 400, "model requires 30-day data retention")
    sdk = _Sdk(error)
    problem = await run.preflight("claude-opus-5-6", sdk)
    assert problem is not None and sdk.calls == 1
    assert "needs 30-day data retention" in problem and "--model claude-opus-5-5" in problem
    other = _status_error(anthropic.BadRequestError, 400, "bad field")
    assert "--model" not in (await run.preflight("claude-opus-5-6", _Sdk(other)) or "")
    assert await run.preflight("claude-opus-5-6", _Sdk()) is None


async def test_preflight_never_prints_the_key(monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-dummy-key")
    error = _status_error(anthropic.AuthenticationError, 401, "invalid x-api-key sk-ant-dummy-key")
    sdk = _Sdk(error)
    sdk.close = lambda: asyncio.sleep(0)  # type: ignore[attr-defined]
    monkeypatch.setattr(run.anthropic, "AsyncAnthropic", lambda **kw: sdk)
    assert await run.check_models(["claude-opus-5-5", "claude-opus-5-6"]) == 3
    out = capsys.readouterr().out
    assert "PREFLIGHT FAILED" in out and "sk-ant" not in out and sdk.calls == 1
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert "not set" in (await run.preflight("claude-opus-5-6") or "")


def test_cases_changed_by_design_are_listed_apart():
    def saved(ok: bool) -> dict:
        results = [
            {"id": i, "error": None, "checks": {"kind": ok}, "by_design": i == "designed"}
            for i in ("plain", "designed")
        ]
        return {"summary": {"by_category": {}}, "results": results}

    out = run.comparison([("old", saved(False)), ("new", saved(True))])
    differ, designed = out.split("changed by design")
    assert "  plain" in differ and "  designed" not in differ and "  designed" in designed
    assert {c.id for c in cases() if c.by_design} >= {"single_person_planted_error"}


async def test_time_to_the_first_visible_text_counts_from_the_summon():
    """The aborted first call and the search come before the text a user sees."""
    backend = run.offline_backend("anthropic")
    case = next(c for c in cases() if c.id == "q_older_than_window")
    r = await run.run_case(case, backend)
    assert r.searched and r.correct and len(r.calls) == 3
    assert r.first_visible >= sum(c.latency for c in r.calls[:2])


def test_a_history_miss_must_really_have_searched():
    case = next(c for c in cases() if c.id == "q_nowhere_in_history")
    r = run.CaseResult(case.id, case.category, reply="I couldn't find that.", kind="answer")
    run.score(case, r)
    assert r.checks["searched"] is False


async def test_the_near_cap_summary_runs_only_when_asked_for(capsys):
    """It costs more than all other cases together; it must be close to the cap but not cut."""
    case = next(c for c in cases() if c.id == "summary_near_cap")
    cap = PipelineConfig().summary_max_tokens
    size = sum(estimate_tokens(text) + 6 for _, text in case.lines)
    assert 0.95 * cap < size < cap and case.every * len(case.lines) < 7 * 86400
    args = argparse.Namespace(
        k=None, live=False, provider="anthropic", personality="neutral", repeat=1, inventory=False
    )
    _, everything = await run.run_model(args, None)
    ran = {r["id"] for r in everything["results"]}
    assert ran == {c.id for c in cases()} - {"summary_near_cap"}
    args.k = "near_cap"
    code, alone = await run.run_model(args, None)
    assert code == 0 and [r["id"] for r in alone["results"]] == ["summary_near_cap"]
    assert "Covers" not in alone["results"][0]["reply"]
    capsys.readouterr()


async def test_live_runs_use_the_bots_timeouts(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy")
    for name in ("LLM_TIMEOUT_SECONDS", "LLM_TIMEOUT", "SELECTOR_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    b = run.live_backend("anthropic")
    arb: Any = b.arbiter
    sel: Any = b.selector
    try:
        assert (arb.timeout, arb.deadline_for(1200)) == (30, CALL_DEADLINE_CAP)
        assert (sel.timeout, sel.deadline_for(1200)) == (10, 30)
    finally:
        await b.aclose()
