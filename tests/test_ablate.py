"""The verdict-thinking ablation tool (``python -m evals.ablate``), offline: the prompt variants
really reach the pipeline, are undone afterwards, and the run / report / cost plumbing works."""

from __future__ import annotations

import json

import pytest
from evals import ablate, pre24, run
from evals.cases import cases

from arbiter import prompts

JUDGING_MODES = ("auto", "verdict", "appeal")
OTHER_MODES = ("question", "tldr", "summary", "recall")


def _selected(*ids: str):
    return [c for c in cases() if c.id in ids]


def test_default_cases_exist_and_are_judging_cases():
    ids = {c.id for c in cases()}
    assert set(ablate.CASE_IDS) <= ids
    assert 10 <= len(ablate.CASE_IDS) <= 12
    assert all(c.fake_intent == "verdict" for c in _selected(*ablate.CASE_IDS))


def test_is_judging():
    assert ablate.is_judging("arbiter:auto/skip")
    assert ablate.is_judging("arbiter:verdict/sel")
    assert ablate.is_judging("appeal")
    for call in ("selector", "planner", "recall", "arbiter:question/skip", "arbiter:tldr/sel"):
        assert not ablate.is_judging(call)


@pytest.mark.parametrize("name", list(ablate.VARIANTS))
def test_every_variant_matches_todays_prompts_and_is_undone(name):
    before = {k: getattr(prompts, k) for k in ablate.PATCHABLE}
    neutral_other = {m: prompts.arbiter_system(m, want_ids=False) for m in OTHER_MODES}
    with ablate.applied(name):
        # Non-judging prompts never change (the ablation is about verdicts only).
        for m in OTHER_MODES:
            assert prompts.arbiter_system(m, want_ids=False) == neutral_other[m]
        stable, fragment = prompts.split_cacheable(
            prompts.with_personality(prompts.arbiter_system("auto"), "based")
        )
        assert fragment == prompts.PERSONALITY_FRAGMENTS["based"] and "PERSONALITY" not in stable
    assert {k: getattr(prompts, k) for k in ablate.PATCHABLE} == before


def test_applied_restores_on_error():
    before = prompts._VERDICT_RULES
    with pytest.raises(RuntimeError), ablate.applied("no_factcheck"):
        assert before != prompts._VERDICT_RULES
        raise RuntimeError
    assert prompts._VERDICT_RULES is before


def test_current_is_main_unchanged():
    got = ablate.judging_prompts("current", "based")
    assert got["verdict"] == prompts.with_personality(prompts.arbiter_system("verdict"), "based")


def test_no_factcheck_drops_the_clause_and_based_reference():
    for p in ablate.judging_prompts("current", "based").values():
        assert "Fact check:" in p and "and its fact check" in p
    for name in ("no_factcheck", "no_factcheck_no_losers"):
        for p in ablate.judging_prompts(name, "based").values():
            assert "Fact check" not in p and "fact check" not in p
            assert "Judge substance, not volume, repetition, popularity or who asked." in p
            assert (
                '"Judge\nsubstance, not volume, repetition, popularity or who asked" is relaxed'
                in p
            )


def test_no_losers_header_parses_without_losers():
    for name, has in (("current", True), ("no_losers", False), ("no_factcheck_no_losers", False)):
        rules = ablate.variant_state(name)["_VERDICT_RULES"]
        line = next(ln for ln in rules.splitlines() if '{"kind"' in ln)
        header = json.loads(line[line.index("{") : line.index("}") + 1])
        assert ("losers" in header) is has and header["kind"] == "verdict"
        assert ("losers" in rules) is has


def test_decide_fast_adds_one_rule():
    cur = ablate.variant_state("current")["_VERDICT_RULES"]
    fast = ablate.variant_state("decide_fast")["_VERDICT_RULES"]
    assert fast == cur + "\n" + ablate.DECIDE_FAST


@pytest.mark.parametrize("mode", JUDGING_MODES)
def test_pre24_judging_prompts_are_the_old_text(mode):
    old = {"auto": pre24.ARBITER_AUTO, "verdict": pre24.ARBITER_VERDICT}.get(
        mode, pre24.ARBITER_APPEAL
    )
    with ablate.applied("pre24_rules"):
        skip = prompts.arbiter_system(mode, want_ids=True, alias_duties=True)
        sel = prompts.arbiter_system(mode, want_ids=False)
        off = prompts.arbiter_system(
            mode, want_ids=False, alias_duties=True, verdicts_enabled=False
        )
    limit = prompts.limit_text(mode)
    assert skip == (
        old.replace("{limit}", limit).replace("{trailer}", prompts.TRAILER_IDS_ALIASES)
        + "\n\n"
        + prompts.ARBITER_ALIAS_DUTIES
    )
    assert sel == old.replace("{limit}", limit).replace("{trailer}", prompts.TRAILER_NONE)
    assert prompts.TRAILER_ALIASES in off
    assert (prompts.ARBITER_NO_VERDICTS in off) is (mode != "appeal")
    assert "losers" not in skip and "Fact check" not in skip and "{" + "limit}" not in skip
    with ablate.applied("pre24_rules"):
        ids_only = prompts.arbiter_system(mode, want_ids=True)
    assert prompts.TRAILER_IDS in ids_only


def test_pre24_based_paragraph():
    based = ablate.variant_state("pre24_rules")["PERSONALITY_FRAGMENTS"]["based"]
    assert based.endswith(pre24._PERSONALITY_BASED)
    assert prompts._PERSONALITY_BASED not in based


def test_edit_that_no_longer_matches_fails_loudly():
    with pytest.raises(ValueError, match="no longer matches"):
        ablate._replace("some prompt", "Fact check:", "")


async def test_variant_reaches_the_pipeline():
    backend = run.offline_backend("anthropic")
    case = _selected("pluto_vs_moon")[0]
    with ablate.applied("no_factcheck_no_losers"):
        res = await run.run_case(case, backend, "based")
    sent = [c.system for c in res.calls if ablate.is_judging(c.call)]
    res2 = await run.run_case(case, backend, "based")
    await backend.aclose()
    assert sent and all("Fact check" not in s and "losers" not in s for s in sent)
    assert all("Fact check" in c.system for c in res2.calls if ablate.is_judging(c.call))
    assert res.correct and res.format_ok


def test_judge_call_thinking():
    rec = run.CallRecord("arbiter:auto/skip", 0, 0, 600, False, output="x" * 40, output_tokens=300)
    j = ablate.judge_call(rec)
    assert j.billed == 300 and 0 < j.visible < 40
    assert j.thinking == j.thinking_est == 300 - j.visible
    rec.reasoning_tokens = 250
    assert ablate.judge_call(rec).thinking == 250
    assert ablate.judge_call(run.CallRecord("appeal", 0, 0, 1, False)).visible == 0


async def test_offline_matrix_report_and_payload(tmp_path):
    backend = run.offline_backend("anthropic")
    selected = _selected("pluto_vs_moon", "appeal_upheld", "based_goldfish")
    notes: list[str] = []
    runs, stopped = await ablate.run_matrix(
        selected,
        ["current", "no_factcheck", "pre24_rules"],
        ["neutral", "based"],
        2,
        backend,
        concurrency=3,  # offline runs stay sequential anyway
        on_block=lambda _runs, note: notes.append(note),
    )
    await backend.aclose()
    assert stopped is None and len(notes) == 2 * 2 * 3
    assert len(runs) == 2 * 2 * 3 * 3
    assert all(r.correct and r.format_ok for r in runs)
    appeal = next(r for r in runs if r.case == "appeal_upheld")
    assert [j.call for j in appeal.judge] == ["arbiter:auto/skip", "appeal"]
    rows = ablate.summarize(runs)
    assert [(r["personality"], r["variant"]) for r in rows][:3] == [
        ("neutral", "current"),
        ("neutral", "no_factcheck"),
        ("neutral", "pre24_rules"),
    ]
    row = rows[0]
    assert row["case_runs"] == 6 and row["judge_calls"] == 8
    assert row["correct_rate"] == row["format_ok_rate"] == 1.0
    assert row["cost_total_usd"] is not None and row["billed_out"]["n"] == 8
    text = ablate.table(rows)
    assert "no_factcheck" in text and "±" in text
    data = ablate.payload(runs, {"mode": "offline"})
    ablate.write_out(tmp_path, data)
    dumped = (tmp_path / "ablate.json").read_text("utf-8")
    assert "SECURITY RULES" not in dumped and "VERDICT RULES" not in dumped  # no prompts
    assert json.loads(dumped)["per_case"]
    assert (tmp_path / "ablate.txt").read_text("utf-8").startswith("variant")


def test_summarize_delta_vs_baseline():
    def mk(variant: str, case: str, thinking: int) -> ablate.Run:
        j = ablate.JudgeCall("arbiter:auto/skip", thinking + 50, 50, thinking, None, 1.0, "stop")
        return ablate.Run(
            variant=variant,
            personality="neutral",
            rep=1,
            case=case,
            category="x",
            correct=True,
            format_ok=True,
            error=None,
            kind="verdict",
            winner="A",
            side="",
            reply="",
            latency=1.0,
            cost=0.01,
            calls=1,
            judge=[j],
        )

    runs = [mk("current", "a", 100), mk("current", "b", 300), mk("no_losers", "a", 50)]
    runs += [mk("no_losers", "b", 150)]
    rows = {r["variant"]: r for r in ablate.summarize(runs)}
    assert rows["current"]["thinking_vs_baseline_pct"] == 0.0
    assert rows["no_losers"]["thinking_vs_baseline_pct"] == -50.0
    assert rows["no_losers"]["thinking"] == {"n": 2, "mean": 100.0, "stdev": 70.7, "sem": 50.0}
    assert ablate.stats([]) == {"n": 0, "mean": 0.0, "stdev": 0.0, "sem": 0.0}


async def test_max_cost_stops_between_blocks():
    backend = run.offline_backend("anthropic")
    runs, stopped = await ablate.run_matrix(
        _selected("pluto_vs_moon"), ["current", "no_losers"], ["neutral"], 3, backend, max_cost=1e-9
    )
    await backend.aclose()
    assert stopped is not None and "budget" in stopped and len(runs) == 1


async def test_max_cost_stops_between_repetitions():
    async def go(repeat: int, max_cost: float | None):
        backend = run.offline_backend("anthropic")  # fresh prompt cache each time
        try:
            return await ablate.run_matrix(
                _selected("pluto_vs_moon"),
                ["current", "no_losers"],
                ["neutral"],
                repeat,
                backend,
                max_cost=max_cost,
            )
        finally:
            await backend.aclose()

    one, _ = await go(1, None)
    runs, stopped = await go(5, ablate.spent(one) * 1.8)
    assert stopped is not None and "1 of 5 repetitions" in stopped and len(runs) == 2


async def test_dry_cost_estimate():
    backend = run.offline_backend("anthropic")
    selected = _selected("pluto_vs_moon", "appeal_upheld")
    results = [await run.run_case(c, backend, "neutral") for c in selected]
    await backend.aclose()
    runs = [ablate.to_run("current", "neutral", 1, r) for r in results]
    records = [c for r in results for c in r.calls]
    est = ablate.dry_cost(
        runs, records, repeat=3, judge_out=500, other_out=300, budget=1.0, concurrency=2
    )
    # 3 judging calls x 500 output tokens at $20/M is the floor of one repetition.
    assert est["calls_per_rep"] == 3 and est["cost_per_rep_usd"] > 3 * 500 * 20 / 1e6
    assert est["cost_total_usd"] == pytest.approx(est["cost_per_rep_usd"] * 3, abs=0.01)
    assert est["max_repeat_within_budget"] == int(1.0 // est["cost_per_rep_usd"])
    assert est["runtime_min_est"] > 0


def test_cli_offline_run_and_dry_cost(tmp_path, capsys):
    out = tmp_path / "out"
    args = ["--repeat", "1", "--cases", "pluto_vs_moon", "--variants", "no_losers"]
    with pytest.raises(SystemExit) as exc:
        ablate.main([*args, "--personalities", "neutral", "--out", str(out)])
    assert exc.value.code == 0
    data = json.loads((out / "ablate.json").read_text("utf-8"))
    assert list(data["meta"]["variants"]) == ["current", "no_losers"]  # baseline added
    assert data["meta"]["stopped_early"] is None and "partial" not in data["meta"]
    with pytest.raises(SystemExit) as exc:
        ablate.main([*args, "--dry-cost", "--max-cost", "0"])
    assert exc.value.code == 0
    assert "Live estimate" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="drop --live"):
        ablate.main(["--dry-cost", "--live"])
    with pytest.raises(SystemExit, match="unknown: nope"):
        ablate.main(["--variants", "nope"])
