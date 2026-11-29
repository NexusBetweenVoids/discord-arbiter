"""Offline checks of the long-conversation fixtures used by the live tests: every context must
be past both selector-skip thresholds, or the live scenarios would silently test the skip path."""

from __future__ import annotations

from arbiter.pipeline import PipelineConfig
from tests.integration.test_long_conversations import compose, estimate_window_tokens, load_script


def test_fixture_scripts_parse() -> None:
    for name in ("filler", "filler_long", "interleaved", "gap_debate", "deep_debate", "nickname"):
        lines = load_script(name)
        assert lines, name
        assert all(ln.speaker[0].isupper() and " " not in ln.speaker for ln in lines), name
    kb = load_script("gap_debate")
    assert {ln.section for ln in kb} == {"part1", "part2"}


def test_long_contexts_pass_selector_thresholds() -> None:
    cfg = PipelineConfig()
    for name, lines in compose().items():
        assert len(lines) > cfg.selector_skip_messages, name
        # 5% margin: the live window also renders day separators and real ids/times.
        assert estimate_window_tokens(lines) > cfg.selector_skip_tokens * 1.05, name
        assert estimate_window_tokens(lines) < cfg.max_context_tokens, name
