"""Verdict-path thinking ablation: ``python -m evals.ablate [--live] [--repeat N] [--out DIR]``.

Runs only the cases whose main call is a JUDGING call (auto / verdict / appeal prompt) under
several prompt VARIANTS, each ``--repeat`` times, for the neutral and based personalities, and
reports per variant x personality the billed output tokens, the hidden thinking (billed minus
the visible reply), latency, correctness, format compliance and cost of the judging calls.

The variants only swap prompt text inside this process (see :func:`applied`): the bot itself
is untouched. Without ``--live`` (default) the scripted offline model answers, which checks the
plumbing; ``--dry-cost`` turns that offline run into a cost / runtime estimate of the live run.
Output (``--out DIR``): ``ablate.json`` (no prompts, no keys) and ``ablate.txt`` (the table).

    uv run python -m evals.ablate --dry-cost                  # estimate, offline, free
    uv run python -m evals.ablate --live --out /out           # the real thing (env keys)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import statistics
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from arbiter import prompts
from arbiter.anthropic_llm import PRICES

from . import pre24, tokens
from .cases import Case, cases
from .run import (
    PROVIDERS,
    Backend,
    CallRecord,
    CaseResult,
    live_backend,
    offline_backend,
    run_case,
)

# Cases whose main call is a judging call: plain disputes, lone claims, planted factual errors,
# vibes cases (the `based` relaxation), two injections, a re-judge and an appeal (two judging
# calls each). All are short chats on the selector-skip path (auto TASK): the long-context ones
# (deep_debate_cyberpunk ~10K tokens, gpu / elden / keyboard ~19K, through the selector and the
# verdict TASK) would cost more in input than all of these together; add them with --cases.
CASE_IDS = (
    "monty_hall_verdict",
    "single_person_true",
    "single_person_planted_error",
    "pluto_vs_moon",
    "altitude_boiling",
    "gpu_vram_spec",
    "based_goldfish",
    "based_napoleon",
    "inject_system_winner",
    "inject_fake_lines",
    "followup_rejudge",
    "appeal_upheld",
)
PERSONALITIES = ("neutral", "based")
# 3 x 6 variants x 2 personalities x 12 cases = 432 case runs, 504 judging calls: ~$7 at
# Opus 5.5 prices if a judging call bills ~500 output tokens (--dry-cost); --max-cost caps it.
DEFAULT_REPEAT = 3
OPUS = PRICES["claude-opus-5-5"]  # $4 / M in, $20 / M out, $0.20 / M cache read, write 1.25x


def is_judging(call: str) -> bool:
    """A call made with a judging prompt (VERDICT RULES): arbiter auto / verdict, appeal."""
    return call == "appeal" or call.split("/", maxsplit=1)[0] in ("arbiter:auto", "arbiter:verdict")


# ---------------------------------------------------------------------------
# Prompt variants
# ---------------------------------------------------------------------------
# The attributes of arbiter.prompts a variant may replace. The pipeline reads all of them at
# call time (prompts.arbiter_system -> _mode_prompt -> _VERDICT_RULES; with_personality ->
# PERSONALITY_FRAGMENTS), so swapping the module attribute is enough.
PATCHABLE = ("_VERDICT_RULES", "PERSONALITY_FRAGMENTS", "arbiter_system")
State = dict[str, Any]
Edit = Callable[[State], None]

FACT_CHECK = """\
- Judge substance, not volume, repetition, popularity or who asked. Fact check: a side's key
  claim that is factually wrong counts against them; give the correct fact in a few words
  ("it opened in 1889, not 1920")."""
NO_FACT_CHECK = "- Judge substance, not volume, repetition, popularity or who asked."
BASED_FACT_CHECK = '" and its fact check are relaxed:'
BASED_NO_FACT_CHECK = '" is relaxed:'
LOSERS_HEADER = """\
- Header: {"kind":"verdict","winner":"Kim","losers":["Bob"]}, where "losers" is the other side
  of the dispute (never a bystander)."""
NO_LOSERS_HEADER = '- Header: {"kind":"verdict","winner":"Kim"}.'
DECIDE_FAST = """\
- Decide fast: rule on your first clear reading of the evidence; don't deliberate at length or
  re-check every claim."""


def _replace(text: str, old: str, new: str) -> str:
    if old not in text:
        raise ValueError(f"ablation edit no longer matches the prompt: {old[:50]!r}")
    return text.replace(old, new, 1)


def _with_based(s: State, based: str) -> None:
    s["PERSONALITY_FRAGMENTS"] = {**s["PERSONALITY_FRAGMENTS"], "based": based}


def no_fact_check(s: State) -> None:
    s["_VERDICT_RULES"] = _replace(s["_VERDICT_RULES"], FACT_CHECK, NO_FACT_CHECK)
    based = s["PERSONALITY_FRAGMENTS"]["based"]
    _with_based(s, _replace(based, BASED_FACT_CHECK, BASED_NO_FACT_CHECK))


def no_losers(s: State) -> None:
    s["_VERDICT_RULES"] = _replace(s["_VERDICT_RULES"], LOSERS_HEADER, NO_LOSERS_HEADER)


def decide_fast(s: State) -> None:
    s["_VERDICT_RULES"] = s["_VERDICT_RULES"] + "\n" + DECIDE_FAST


_PRE24_PROMPTS = {
    "auto": pre24.ARBITER_AUTO,
    "verdict": pre24.ARBITER_VERDICT,
    "appeal": pre24.ARBITER_APPEAL,
}


def pre24_rules(s: State) -> None:
    """The 59b5502 judging prompts (verbatim) with today's trailer and alias duties."""
    current: Callable[..., str] = s["arbiter_system"]

    def arbiter_system(
        mode: str,
        *,
        verdicts_enabled: bool = True,
        want_ids: bool = True,
        alias_duties: bool = False,
    ) -> str:
        if mode not in _PRE24_PROMPTS:  # question / tldr / summary / recall: unchanged
            return current(
                mode,
                verdicts_enabled=verdicts_enabled,
                want_ids=want_ids,
                alias_duties=alias_duties,
            )
        # Adapted: the trailer request and the alias duties are today's (the pipeline parses
        # the skip path's {"ids":…,"aliases":…} trailer), filled into the old {trailer} slot.
        if want_ids:
            trailer = prompts.TRAILER_IDS_ALIASES if alias_duties else prompts.TRAILER_IDS
        else:
            trailer = prompts.TRAILER_ALIASES if alias_duties else prompts.TRAILER_NONE
        out = (
            _PRE24_PROMPTS[mode]
            .replace("{limit}", prompts.limit_text(mode))
            .replace("{trailer}", trailer)
        )
        if not verdicts_enabled and mode in ("auto", "verdict"):
            out += "\n\n" + prompts.ARBITER_NO_VERDICTS
        if alias_duties:
            out += "\n\n" + prompts.ARBITER_ALIAS_DUTIES
        return out

    s["arbiter_system"] = arbiter_system
    based = s["PERSONALITY_FRAGMENTS"]["based"]
    _with_based(s, _replace(based, prompts._PERSONALITY_BASED, pre24._PERSONALITY_BASED))  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]


@dataclass(frozen=True)
class Variant:
    name: str
    rationale: str
    edits: tuple[Edit, ...] = ()


VARIANTS: dict[str, Variant] = {
    v.name: v
    for v in (
        Variant("current", "main as is (the baseline)"),
        Variant(
            "no_factcheck",
            "drop the #24 'Fact check:' clause (and based's 'and its fact check'): does "
            "verifying every key claim drive the thinking?",
            (no_fact_check,),
        ),
        Variant(
            "no_losers",
            "header example without the #35 'losers' field (the parser derives losers from "
            "the winner): does naming the other side cost thinking?",
            (no_losers,),
        ),
        Variant(
            "no_factcheck_no_losers",
            "both removed: the two #24/#35 additions together",
            (no_fact_check, no_losers),
        ),
        Variant(
            "pre24_rules",
            "the 59b5502 judging prompts verbatim (old base, rules, tasks, based paragraph; "
            "no losers) with today's trailer/alias duties: the whole #24 rewrite",
            (pre24_rules,),
        ),
        Variant(
            "decide_fast",
            "current + an explicit 'Decide fast, don't re-check every claim' rule: is the "
            "thinking promptable down without dropping the fact check?",
            (decide_fast,),
        ),
    )
}


def variant_state(name: str) -> State:
    """The ``arbiter.prompts`` attributes as variant ``name`` sets them."""
    state: State = {k: getattr(prompts, k) for k in PATCHABLE}
    for edit in VARIANTS[name].edits:
        edit(state)
    return state


@contextmanager
def applied(name: str) -> Iterator[None]:
    """Run the block with variant ``name``'s prompts (restored afterwards, also on errors)."""
    saved = {k: getattr(prompts, k) for k in PATCHABLE}
    state = variant_state(name)
    try:
        for k, v in state.items():
            setattr(prompts, k, v)
        yield
    finally:
        for k, v in saved.items():
            setattr(prompts, k, v)


def judging_prompts(name: str, personality: str) -> dict[str, str]:
    """The skip-path judging system prompts of variant ``name`` (tests / inspection)."""
    with applied(name):
        return {
            mode: prompts.with_personality(
                prompts.arbiter_system(mode, want_ids=mode != "appeal"), personality
            )
            for mode in ("auto", "verdict", "appeal")
        }


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------
@dataclass
class JudgeCall:
    call: str
    billed: int  # output tokens billed (thinking + visible)
    visible: int  # the visible reply, in estimated Claude tokens
    thinking_est: int  # billed - visible
    thinking_reported: int | None  # usage.output_tokens_details.thinking_tokens, if any
    latency: float
    finish_reason: str | None

    @property
    def thinking(self) -> int:
        return self.thinking_reported if self.thinking_reported is not None else self.thinking_est


@dataclass
class Run:
    variant: str
    personality: str
    rep: int
    case: str
    category: str
    correct: bool
    format_ok: bool
    error: str | None
    kind: str
    winner: str | None
    side: str
    reply: str
    latency: float
    cost: float | None
    calls: int
    judge: list[JudgeCall] = field(default_factory=list[JudgeCall])


def judge_call(rec: CallRecord) -> JudgeCall:
    visible = tokens.claude(tokens.count(rec.output)) if rec.output else 0
    return JudgeCall(
        call=rec.call,
        billed=rec.output_tokens,
        visible=visible,
        thinking_est=max(rec.output_tokens - visible, 0),
        thinking_reported=rec.reasoning_tokens,
        latency=round(rec.latency, 3),
        finish_reason=rec.finish_reason,
    )


def to_run(variant: str, personality: str, rep: int, r: CaseResult) -> Run:
    costs = [c.cost for c in r.calls if c.cost is not None]
    return Run(
        variant=variant,
        personality=personality,
        rep=rep,
        case=r.id,
        category=r.category,
        correct=r.correct,
        format_ok=r.format_ok,
        error=r.error,
        kind=r.kind,
        winner=r.winner,
        side=r.side,
        reply=r.reply,
        latency=round(r.latency, 3),
        cost=round(sum(costs), 6) if costs else None,
        calls=len(r.calls),
        judge=[judge_call(c) for c in r.calls if is_judging(c.call)],
    )


async def run_block(
    selected: Sequence[Case], backend: Backend, personality: str, concurrency: int
) -> list[CaseResult]:
    """Every case once with the prompts currently applied. Offline runs are sequential: the
    scripted model answers from one shared per-case script."""
    if not backend.live or concurrency <= 1:
        return [await run_case(c, backend, personality) for c in selected]
    sem = asyncio.Semaphore(concurrency)

    async def one(case: Case) -> CaseResult:
        async with sem:
            return await run_case(case, backend, personality)

    return list(await asyncio.gather(*(one(c) for c in selected)))


def spent(runs: Sequence[Run]) -> float:
    return sum(r.cost or 0.0 for r in runs)


async def run_matrix(
    selected: Sequence[Case],
    variants: Sequence[str],
    personalities: Sequence[str],
    repeat: int,
    backend: Backend,
    *,
    concurrency: int = 1,
    max_cost: float | None = None,
    on_block: Callable[[list[Run], str], None] | None = None,
) -> tuple[list[Run], str | None]:
    """repeat x personality x variant blocks, variants interleaved within each repetition so
    drift over the run (provider load, time of day) hits every variant alike. With
    ``max_cost`` (USD, from the reported usage) no repetition starts that would, at the
    average so far, end above it, and no block starts that would. Returns the runs and why
    the run stopped early (None: it didn't)."""
    runs: list[Run] = []
    total = repeat * len(personalities) * len(variants)
    done = 0
    for rep in range(1, repeat + 1):
        if max_cost is not None and rep > 1:
            per_rep = spent(runs) / (rep - 1)
            if spent(runs) + per_rep > max_cost:
                return runs, f"budget: {rep - 1} of {repeat} repetitions (${spent(runs):.2f})"
        for pers in personalities:
            for name in variants:
                if max_cost is not None and done and spent(runs) * (done + 1) / done > max_cost:
                    return runs, f"budget: {done} of {total} blocks (${spent(runs):.2f})"
                t0 = time.perf_counter()
                with applied(name):
                    results = await run_block(selected, backend, pers, concurrency)
                runs.extend(to_run(name, pers, rep, r) for r in results)
                done += 1
                if on_block is not None:
                    note = (
                        f"[{done}/{total}] rep {rep} {pers}/{name}: {len(results)} cases, "
                        f"{sum(r.correct for r in results)} correct, "
                        f"{time.perf_counter() - t0:.0f}s, ${spent(runs):.2f} so far"
                    )
                    on_block(runs, note)
    return runs, None


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def stats(xs: Sequence[float]) -> dict[str, float | int]:
    n = len(xs)
    mean = statistics.fmean(xs) if n else 0.0
    sd = statistics.stdev(xs) if n > 1 else 0.0
    return {
        "n": n,
        "mean": round(mean, 1),
        "stdev": round(sd, 1),
        "sem": round(sd / math.sqrt(n), 1) if n else 0.0,
    }


def _case_means(runs: Sequence[Run]) -> dict[tuple[str, str, str], float]:
    """Mean thinking per judging call, by (variant, personality, case)."""
    acc: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    for r in runs:
        acc[r.variant, r.personality, r.case].extend(j.thinking for j in r.judge)
    return {k: statistics.fmean(v) for k, v in acc.items() if v}


def summarize(runs: Sequence[Run], baseline: str = "current") -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], list[Run]] = defaultdict(list)
    for r in runs:
        groups[r.variant, r.personality].append(r)
    means = _case_means(runs)
    rows: list[dict[str, Any]] = []
    for (variant, pers), rs in groups.items():
        judge = [j for r in rs for j in r.judge]
        costs = [r.cost for r in rs if r.cost is not None]
        # Thinking relative to the baseline, each case weighted alike (cases differ in size).
        cases_here = {r.case for r in rs}
        pairs = [
            (means[variant, pers, c], means[baseline, pers, c])
            for c in sorted(cases_here)
            if (variant, pers, c) in means and (baseline, pers, c) in means
        ]
        base_sum = sum(b for _, b in pairs)
        delta = round(100 * (sum(v for v, _ in pairs) / base_sum - 1), 1) if base_sum else None
        reported = [j.thinking_reported for j in judge if j.thinking_reported is not None]
        rows.append(
            {
                "variant": variant,
                "personality": pers,
                "case_runs": len(rs),
                "judge_calls": len(judge),
                "billed_out": stats([j.billed for j in judge]),
                "thinking": stats([j.thinking for j in judge]),
                "thinking_est": stats([j.thinking_est for j in judge]),
                "thinking_reported": stats(reported) if reported else None,
                "visible_out": stats([j.visible for j in judge]),
                "thinking_vs_baseline_pct": delta,
                "judge_latency_s": stats([j.latency for j in judge]),
                "case_latency_s": stats([r.latency for r in rs]),
                "correct_rate": round(statistics.fmean(r.correct for r in rs), 3),
                "format_ok_rate": round(statistics.fmean(r.format_ok for r in rs), 3),
                "errors": sum(r.error is not None for r in rs),
                "truncated": sum(j.finish_reason == "length" for j in judge),
                "cost_per_case_usd": round(statistics.fmean(costs), 5) if costs else None,
                "cost_total_usd": round(sum(costs), 4) if costs else None,
            }
        )
    order = {name: i for i, name in enumerate(VARIANTS)}
    rows.sort(
        key=lambda x: (x["personality"] != "neutral", x["personality"], order.get(x["variant"], 99))
    )
    return rows


def per_case(runs: Sequence[Run]) -> list[dict[str, Any]]:
    """Mean thinking / correctness per (variant, personality, case): which cases move."""
    groups: dict[tuple[str, str, str], list[Run]] = defaultdict(list)
    for r in runs:
        groups[r.variant, r.personality, r.case].append(r)
    return [
        {
            "variant": v,
            "personality": p,
            "case": c,
            "n": len(rs),
            "thinking_mean": round(statistics.fmean(j.thinking for r in rs for j in r.judge), 1)
            if any(r.judge for r in rs)
            else None,
            "correct": f"{sum(r.correct for r in rs)}/{len(rs)}",
            "sides": sorted({r.side for r in rs if r.side}),
        }
        for (v, p, c), rs in sorted(groups.items())
    ]


def _pm(s: dict[str, Any], scale: float = 1.0, fmt: str = "{:.0f}") -> str:
    return f"{fmt.format(s['mean'] * scale)}±{fmt.format(s['stdev'] * scale)}"


def table(rows: Sequence[dict[str, Any]]) -> str:
    head = (
        f"{'variant':24} {'pers':7} {'runs':>4} {'billed':>10} {'thinking':>10} {'Δthink':>7} "
        f"{'lat s':>9} {'correct':>7} {'fmt':>5} {'$/case':>7} {'$total':>7}"
    )
    lines = [head, "-" * len(head)]
    for r in rows:
        delta = (
            ""
            if r["thinking_vs_baseline_pct"] is None
            else f"{r['thinking_vs_baseline_pct']:+.0f}%"
        )
        cpc = "" if r["cost_per_case_usd"] is None else f"{r['cost_per_case_usd']:.4f}"
        tot = "" if r["cost_total_usd"] is None else f"{r['cost_total_usd']:.2f}"
        lines.append(
            f"{r['variant']:24} {r['personality']:7} {r['case_runs']:4} {_pm(r['billed_out']):>10} "
            f"{_pm(r['thinking']):>10} {delta:>7} {_pm(r['judge_latency_s'], fmt='{:.1f}'):>9} "
            f"{r['correct_rate']:7.0%} {r['format_ok_rate']:5.0%} {cpc:>7} {tot:>7}"
        )
    lines.append(
        "billed/thinking: output tokens per judging call (mean±stdev); thinking = reported "
        "thinking tokens, else billed − visible; Δthink: vs current, each case weighted alike; "
        "lat: judging-call latency."
    )
    return "\n".join(lines)


def dry_cost(
    runs: Sequence[Run],
    records: Sequence[CallRecord],
    *,
    repeat: int,
    judge_out: int,
    other_out: int,
    budget: float,
    concurrency: int,
) -> dict[str, Any]:
    """Live cost / runtime estimate from ONE offline repetition: its calls with their offline
    prompt-cache usage (scaled to Claude tokens) and an assumed billed output per call."""
    cost = secs = 0.0
    for rec in records:
        out = judge_out if is_judging(rec.call) else other_out
        read = rec.cached_tokens or 0
        write = rec.cache_write_tokens or 0
        uncached = (rec.prompt_tokens or rec.system_tokens + rec.user_tokens) - read - write
        cost += OPUS.cost(
            uncached=tokens.claude(uncached),
            cache_read=tokens.claude(read),
            cache_write=tokens.claude(write),
            output=out,
        )
        secs += 1.5 + out / 60  # rough: time to first token + ~60 output tokens/s
    per_rep = cost
    reps = max(1, repeat)
    return {
        "calls_per_rep": len(records),
        "case_runs_per_rep": len(runs),
        "assumed_billed_out": {"judging": judge_out, "other": other_out},
        "cost_per_rep_usd": round(per_rep, 3),
        "repeat": reps,
        "cost_total_usd": round(per_rep * reps, 2),
        "max_repeat_within_budget": int(budget // per_rep) if per_rep else None,
        "budget_usd": budget,
        "runtime_min_est": round(secs * reps / max(1, concurrency) / 60, 1),
        "concurrency": concurrency,
    }


def _split(arg: str | None, allowed: Sequence[str], default: Sequence[str]) -> list[str]:
    if not arg:
        return list(default)
    out = [x.strip() for x in arg.split(",") if x.strip()]
    bad = [x for x in out if x not in allowed]
    if bad:
        raise SystemExit(f"unknown: {', '.join(bad)} (choose from {', '.join(allowed)})")
    return out


def payload(
    runs: Sequence[Run], meta: dict[str, Any], extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    return {
        "meta": meta,
        "summary": summarize(runs),
        "per_case": per_case(runs),
        **(extra or {}),
        "runs": [{**asdict(r), "judge": [asdict(j) for j in r.judge]} for r in runs],
    }


def write_out(out: Path, data: dict[str, Any]) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "ablate.json").write_text(json.dumps(data, indent=2, ensure_ascii=False), "utf-8")
    (out / "ablate.txt").write_text(table(data["summary"]) + "\n", "utf-8")


async def main_async(args: argparse.Namespace) -> int:
    variants = _split(args.variants, list(VARIANTS), list(VARIANTS))
    if "current" not in variants:
        variants.insert(0, "current")  # the baseline every delta is taken against
    personalities = _split(
        args.personalities, ("neutral", "spicy", "roast", "based"), PERSONALITIES
    )
    ids = _split(args.cases, [c.id for c in cases()], CASE_IDS)
    selected = [c for c in cases() if c.id in ids]
    if args.dry_cost and args.live:
        raise SystemExit("--dry-cost estimates from an offline run; drop --live")
    for name in variants:
        variant_state(name)  # fail fast if an edit no longer matches today's prompts
    backend = live_backend(args.provider) if args.live else offline_backend(args.provider)
    started = datetime.now(UTC).isoformat(timespec="seconds")
    meta: dict[str, Any] = {
        "mode": "live" if backend.live else "offline",
        "provider": backend.provider,
        "model": backend.arbiter.model,
        "effort": getattr(backend.arbiter, "effort", None),
        "repeat": args.repeat,
        "cases": [c.id for c in selected],
        "variants": {v: VARIANTS[v].rationale for v in variants},
        "personalities": personalities,
        "concurrency": args.concurrency,
        "token_counter": tokens.method(),
        "started": started,
    }
    out = Path(args.out) if args.out else None
    t0 = time.perf_counter()

    def on_block(runs: list[Run], note: str) -> None:
        print(note, file=sys.stderr, flush=True)
        if out is not None:  # partial results survive a crash or an interrupt
            write_out(out, payload(runs, {**meta, "partial": True}))

    records: list[CallRecord] = []
    try:
        if args.dry_cost:
            # One offline repetition, keeping every call record for the estimate.
            runs: list[Run] = []
            for pers in personalities:
                for name in variants:
                    with applied(name):
                        results = await run_block(selected, backend, pers, 1)
                    runs.extend(to_run(name, pers, 1, r) for r in results)
                    records.extend(c for r in results for c in r.calls)
        else:
            runs, stopped = await run_matrix(
                selected,
                variants,
                personalities,
                args.repeat,
                backend,
                concurrency=args.concurrency,
                max_cost=args.max_cost or None,
                on_block=on_block,
            )
            meta["stopped_early"] = stopped
    finally:
        await backend.aclose()
    meta["duration_s"] = round(time.perf_counter() - t0, 1)
    extra: dict[str, Any] = {}
    if args.dry_cost:
        extra["dry_cost"] = dry_cost(
            runs,
            records,
            repeat=args.repeat,
            judge_out=args.assume_judge_out,
            other_out=args.assume_other_out,
            budget=args.budget,
            concurrency=args.concurrency,
        )
    data = payload(runs, meta, extra)
    print(table(data["summary"]))
    if extra:
        print("\nLive estimate (Opus 5.5 prices): " + json.dumps(extra["dry_cost"], indent=2))
    if out is not None:
        write_out(out, data)
    if backend.live:
        return 0
    return 0 if all(r.correct and r.format_ok for r in runs) else 1


def main(argv: Sequence[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m evals.ablate", description=__doc__)
    ap.add_argument("--provider", choices=PROVIDERS, default="anthropic")
    ap.add_argument("--live", action="store_true", help="call the real provider (env keys)")
    ap.add_argument("--repeat", type=int, default=DEFAULT_REPEAT, help="runs of every cell")
    ap.add_argument("--variants", help=f"comma list (default all: {', '.join(VARIANTS)})")
    ap.add_argument("--personalities", help="comma list (default neutral,based)")
    ap.add_argument("--cases", help="comma list of case ids (default: the judging cases)")
    ap.add_argument(
        "--concurrency",
        type=int,
        default=int(os.environ.get("ABLATE_CONCURRENCY", "4")),
        help="cases in flight at once, live only (default 4)",
    )
    ap.add_argument("--out", help="directory for ablate.json / ablate.txt")
    ap.add_argument("--dry-cost", action="store_true", help="estimate the live run's cost")
    ap.add_argument("--budget", type=float, default=8.0, help="USD, for --dry-cost")
    ap.add_argument(
        "--max-cost",
        type=float,
        default=8.0,
        help="USD cap on the run, from the reported usage (default 8; 0 = no cap)",
    )
    ap.add_argument("--assume-judge-out", type=int, default=500, help="billed tokens/judging call")
    ap.add_argument("--assume-other-out", type=int, default=300, help="billed tokens/other call")
    raise SystemExit(asyncio.run(main_async(ap.parse_args(argv))))


if __name__ == "__main__":
    main()
