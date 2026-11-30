"""The offline eval harness (``python -m evals.run``) in CI: every case through the real
Pipeline and the bot's real client for each provider, on an offline SDK (no network, no key).
Canned answers, so this checks plumbing, scoring and prompt-cache stability, not the model."""

from __future__ import annotations

import pytest
from evals import run
from evals.cases import cases
from evals.offline import ANTHROPIC_MIN_CACHE

from arbiter import prompts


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
    assert row["stable"] < ANTHROPIC_MIN_CACHE and row["stable_variants"] == 1
