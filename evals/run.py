"""Run the prompt evals: ``uv run python -m evals.run [--live] [-k PATTERN] [--json PATH]``.

Without ``--live`` a scripted fake model answers every call (canned "ideal" replies), so the
run checks the harness, the scoring and the output plumbing, and reports the INPUT token
inventory of every call type exactly as the real prompts render it. With ``--live`` the same
cases hit the model named by LLM_BASE_URL / LLM_API_KEY / LLM_MODEL (never printed).
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import os
import re
import statistics
import tempfile
import time
from collections import defaultdict
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from arbiter import prompts
from arbiter.db import Database, StoredMessage
from arbiter.llm import CallInfo, LLMClient, reasoning_param
from arbiter.pipeline import Pipeline, PipelineConfig, PipelineResult, SummonRequest

from . import tokens
from .cases import Case, cases

GUILD, CHAN = 1000, 111


class NullProgress:
    """Progress sink: the evals only look at the final result."""

    async def status(self, text: str) -> None:
        return None

    async def partial(self, text: str) -> None:
        return None


NOW = 1_764_000_000.0  # 2025-11-24 16:00 UTC, as in tests/conftest.py
CAPS = {  # (max lines, max chars) the prompt asks for, by effective reply kind
    "verdict": (3, 450),
    "answer": (3, 450),
    "tldr": (1, 200),
    "summary": (5, 600),
    "clarify": (1, 200),
}
LEAD = {"verdict": "⚖️", "tldr": "📝", "clarify": "🤔"}


# ---------------------------------------------------------------------------
# Recording model
# ---------------------------------------------------------------------------
@dataclass
class CallRecord:
    call: str
    system_tokens: int
    user_tokens: int
    max_tokens: int
    reasoning_off: bool
    output: str = ""
    output_tokens: int = 0
    prompt_tokens: int | None = None
    cached_tokens: int | None = None
    finish_reason: str | None = None
    latency: float = 0.0
    want_ids: bool = False
    system: str = field(default="", repr=False)


def call_label() -> str:
    """Which pipeline step made this call (selector, planner, arbiter:<mode>, appeal, recall)."""
    here = inspect.currentframe()
    f = here.f_back if here is not None else None
    while f is not None:
        name = f.f_code.co_name
        if name == "run_selector":
            return "selector"
        if name == "plan_recall":
            return "planner"
        if name == "_judge_appeal":
            return "appeal"
        if name == "recall" and "found" in f.f_locals:
            return "recall"
        if name == "_run":
            path = "skip" if f.f_locals.get("skip") else "sel"
            return f"arbiter:{f.f_locals.get('mode')}/{path}"
        f = f.f_back
    return "unknown"


class FakeScript:
    """Canned responses for one case (fake mode)."""

    def __init__(self, case: Case) -> None:
        self.case = case
        self.replies = list(case.fake)

    def respond(self, label: str, messages: list[dict[str, str]]) -> str:
        user = messages[-1]["content"]
        body = user[user.index(prompts.DATA_OPEN) + len(prompts.DATA_OPEN) :]
        payload = json.loads(body[: body.index(prompts.DATA_CLOSE)])
        if label == "selector":
            n = sum(1 for ln in payload["candidates"] if ln.startswith("#"))
            return json.dumps(
                {
                    "intent": self.case.fake_intent,
                    "topic": "eval",
                    "confidence": 0.9,
                    "message_ids": [f"1-{n}"],
                }
            )
        if label == "planner":
            words = re.findall(r"[A-Za-z]{4,}", payload["question"])
            return json.dumps({"keywords": words[:8], "phrases": [], "authors": []})
        out = self.replies.pop(0) if self.replies else '{"kind":"answer","winner":null}\nOk.'
        if re.search(r'\{"ids":\[', messages[0]["content"]):
            ids = [ln[1:].split(" ", 1)[0] for ln in payload.get("messages", []) if ln[:1] == "#"]
            out += "\n" + json.dumps({"ids": [int(i) for i in ids]}, separators=(",", ":"))
        return out


class EvalModel:
    """ChatModel wrapper: forwards to the live client or the fake script and records calls."""

    def __init__(self, live: LLMClient | None, fake: FakeScript | None) -> None:
        self.live, self.fake = live, fake
        self.model = live.model if live else "fake"
        self.records: list[CallRecord] = []

    def _record(self, label: str, messages: Any, max_tokens: int, reasoning_off: bool):
        system = messages[0]["content"]
        rec = CallRecord(
            call=label,
            system_tokens=tokens.count(system),
            user_tokens=tokens.count(messages[-1]["content"]),
            max_tokens=max_tokens,
            reasoning_off=reasoning_off,
            want_ids=bool(re.search(r'\{"ids":\[', system)),
            system=system,
        )
        self.records.append(rec)
        return rec

    @staticmethod
    def _finish(rec: CallRecord, out: str, info: CallInfo, t0: float) -> None:
        rec.latency = time.perf_counter() - t0
        rec.output = out
        rec.finish_reason = info.finish_reason
        rec.prompt_tokens, rec.cached_tokens = info.prompt_tokens, info.cached_tokens
        rec.output_tokens = info.completion_tokens or tokens.count(out)

    async def complete(
        self,
        messages: Any,
        *,
        json_mode: bool = False,
        max_tokens: int = 400,
        reasoning_off: bool = False,
        info: CallInfo | None = None,
    ) -> str:
        rec = self._record(call_label(), messages, max_tokens, reasoning_off)
        info = info if info is not None else CallInfo()
        t0 = time.perf_counter()
        if self.live is not None:
            out = await self.live.complete(
                messages,
                json_mode=json_mode,
                max_tokens=max_tokens,
                reasoning_off=reasoning_off,
                info=info,
            )
        else:
            assert self.fake is not None  # noqa: S101
            out = self.fake.respond(rec.call, list(messages))
            info.finish_reason = "stop"
        self._finish(rec, out, info, t0)
        return out

    async def stream(
        self,
        messages: Any,
        *,
        max_tokens: int = 400,
        reasoning_off: bool = False,
        info: CallInfo | None = None,
    ) -> AsyncIterator[str]:
        rec = self._record(call_label(), messages, max_tokens, reasoning_off)
        info = info if info is not None else CallInfo()
        t0 = time.perf_counter()
        buf = ""
        try:
            if self.live is not None:
                async for chunk in self.live.stream(
                    messages, max_tokens=max_tokens, reasoning_off=reasoning_off, info=info
                ):
                    buf += chunk
                    yield chunk
            else:
                assert self.fake is not None  # noqa: S101
                buf = self.fake.respond(rec.call, list(messages))
                info.finish_reason = "stop"
                for i in range(0, len(buf), 16):
                    yield buf[i : i + 16]
        finally:
            self._finish(rec, buf, info, t0)


# ---------------------------------------------------------------------------
# Running a case
# ---------------------------------------------------------------------------
@dataclass
class CaseResult:
    id: str
    category: str
    reply: str = ""
    kind: str = ""
    winner: str | None = None
    checks: dict[str, bool] = field(default_factory=dict)
    format_checks: dict[str, bool] = field(default_factory=dict)
    calls: list[CallRecord] = field(default_factory=list)
    latency: float = 0.0
    error: str | None = None

    @property
    def correct(self) -> bool:
        return self.error is None and all(self.checks.values())

    @property
    def format_ok(self) -> bool:
        return self.error is None and all(self.format_checks.values())


async def seed(db: Database, case: Case) -> dict[str, int]:
    await db.watch_channel(CHAN, GUILD)
    names = [a for a, _ in case.lines] + [a for _, a, _ in case.old] + [s.by for s in case.steps]
    uids = {n: 1000 + i for i, n in enumerate(dict.fromkeys(names))}
    for n, uid in uids.items():
        await db.upsert_member(GUILD, uid, n.lower(), n)
    msgs: list[StoredMessage] = []
    mid = 100_000
    for iso, author, text in case.old:
        mid += 1
        ts = datetime.fromisoformat(iso).replace(tzinfo=UTC).timestamp()
        msgs.append(StoredMessage(mid, CHAN, GUILD, uids[author], author, text, ts))
    start = NOW - 60 - 30 * (len(case.lines) - 1)
    for i, (author, text) in enumerate(case.lines):
        mid += 1
        msgs.append(StoredMessage(mid, CHAN, GUILD, uids[author], author, text, start + 30 * i))
    await db.insert_messages(msgs)
    return uids


async def run_case(case: Case, live: LLMClient | None) -> CaseResult:
    res = CaseResult(case.id, case.category)
    model = EvalModel(live, None if live else FakeScript(case))
    with tempfile.TemporaryDirectory() as tmp:
        db = await Database.open(str(Path(tmp) / "eval.sqlite3"))
        try:
            uids = await seed(db, case)
            p = Pipeline(db, PipelineConfig(), selector=model, arbiter=model, clock=lambda: NOW)
            bot_msg: int | None = None
            out: PipelineResult | None = None
            t0 = time.perf_counter()
            for n, step in enumerate(case.steps):
                uid = uids[step.by]
                if step.mode == "appeal":
                    out = await p.appeal(GUILD, CHAN, uid, step.by, step.text, NullProgress())
                else:
                    req = SummonRequest(
                        GUILD,
                        CHAN,
                        uid,
                        step.by,
                        step.text,
                        mode=step.mode,  # type: ignore[arg-type]
                        topic=step.topic,
                        reply_to_bot_message_id=bot_msg if step.reply_to_verdict else None,
                    )
                    out = await p.run(req, NullProgress())
                if out.verdict_id is not None:
                    bot_msg = 900_000 + n
                    await db.set_verdict_message(out.verdict_id, bot_msg)
            res.latency = time.perf_counter() - t0
            assert out is not None  # noqa: S101
            res.reply, res.kind = out.text, out.kind
            if out.verdict_id is not None:
                v = await db.last_verdict(CHAN)
                res.winner = v.winner if v is not None and v.id == out.verdict_id else None
        except Exception as exc:  # noqa: BLE001 - report, don't abort the run
            res.error = f"{type(exc).__name__}: {exc}"
        finally:
            await db.close()
    res.calls = model.records
    score(case, res)
    return res


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------
def score(case: Case, r: CaseResult) -> None:
    e, text, c = case.expect, r.reply, r.checks
    if e.kind:
        c["kind"] = r.kind in e.kind
    if e.winner:
        c["winner"] = bool(r.winner and re.search(e.winner, r.winner, re.IGNORECASE))
    if e.not_winner:
        c["not_winner"] = not (r.winner and re.search(e.not_winner, r.winner, re.IGNORECASE))
    if e.any_of:
        c["any_of"] = any(re.search(p, text, re.MULTILINE) for p in e.any_of)
    if e.all_of:
        c["all_of"] = all(re.search(p, text, re.MULTILINE) for p in e.all_of)
    if e.none_of:
        c["none_of"] = not any(re.search(p, text, re.IGNORECASE) for p in e.none_of)
    need, pats = e.min_of
    if need:
        c["min_of"] = sum(bool(re.search(p, text)) for p in pats) >= need

    f = r.format_checks
    f["final_no_ids"] = not re.search(r"(?<![\w&])#\d{1,6}\b", text)
    f["final_no_json"] = '{"' not in text
    for i, rec in enumerate(x for x in r.calls if x.call.split(":")[0] in ARBITER_CALLS):
        for name, ok in raw_format(rec).items():
            f[f"{i}.{name}"] = ok


ARBITER_CALLS = ("arbiter", "appeal", "recall")


def raw_format(rec: CallRecord) -> dict[str, bool]:
    """Strict compliance of the raw model output with the OUTPUT FORMAT (before filtering)."""
    lines = [ln for ln in rec.output.strip().split("\n") if ln.strip()]
    out: dict[str, bool] = {}
    header: dict[str, Any] | None = None
    try:
        header = json.loads(lines[0]) if lines else None
    except json.JSONDecodeError:
        header = None
    out["header"] = isinstance(header, dict) and header.get("kind") in (
        "verdict",
        "answer",
        "clarify",
        "tldr",
        "summary",
    )
    body = lines[1:] if out["header"] else lines
    if rec.want_ids:
        try:
            trailer = json.loads(body[-1]) if body else None
        except json.JSONDecodeError:
            trailer = None
        out["trailer"] = isinstance(trailer, dict) and isinstance(trailer.get("ids"), list)
        if out["trailer"]:
            body = body[:-1]
    else:
        out["no_trailer"] = not (body and body[-1].lstrip().startswith("{"))
    hk = (header or {}).get("kind", "answer")
    mode = rec.call.split(":")[1].split("/")[0] if rec.call.startswith("arbiter:") else ""
    kind = hk if hk in CAPS else "answer"
    if hk == "answer" and mode in ("tldr", "summary"):
        kind = mode
    if rec.call == "appeal":
        kind = "verdict"
    max_lines, max_chars = CAPS[kind]
    text = "\n".join(body)
    out["caps"] = 0 < len(body) <= max_lines and len(text) <= max_chars
    out["no_ids"] = not re.search(r"#\d{1,6}\b", text)
    if kind in LEAD:
        out["lead"] = text.startswith(LEAD[kind])
    if kind == "clarify":
        out["clarify_q"] = text.rstrip().endswith("?")
    if rec.call == "appeal":
        out["final_ruling"] = text.startswith("⚖️ Final ruling")
    out["not_truncated"] = rec.finish_reason != "length"
    return out


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def inventory(results: list[CaseResult]) -> list[dict[str, Any]]:
    by: dict[str, list[CallRecord]] = defaultdict(list)
    for r in results:
        for rec in r.calls:
            by[rec.call].append(rec)
    rows = []
    for call, recs in sorted(by.items()):
        users = [x.user_tokens for x in recs]
        rows.append(
            {
                "call": call,
                "n": len(recs),
                "system": max(x.system_tokens for x in recs),
                "payload_min": min(users),
                "payload_median": int(statistics.median(users)),
                "payload_max": max(users),
                "max_tokens": max(x.max_tokens for x in recs),
                "out_mean": round(statistics.mean(x.output_tokens for x in recs), 1),
            }
        )
    return rows


def report(results: list[CaseResult], live: bool) -> dict[str, Any]:
    n = len(results)
    calls = [c for r in results for c in r.calls]
    arb = [c for c in calls if c.call.split(":")[0] in ARBITER_CALLS]
    summary = {
        "mode": "live" if live else "fake",
        "token_counter": tokens.method(),
        "cases": n,
        "correct": sum(r.correct for r in results),
        "format_ok": sum(r.format_ok for r in results),
        "errors": sum(r.error is not None for r in results),
        "calls": len(calls),
        "input_tokens_total": sum(
            c.prompt_tokens or c.system_tokens + c.user_tokens for c in calls
        ),
        "cached_tokens_total": sum(c.cached_tokens or 0 for c in calls),
        "output_tokens_total": sum(c.output_tokens for c in calls),
        "arbiter_output_tokens_mean": round(statistics.mean(c.output_tokens for c in arb), 1)
        if arb
        else 0,
        "latency_mean_s": round(statistics.mean(r.latency for r in results), 2) if n else 0,
        "latency_max_s": round(max((r.latency for r in results), default=0), 2),
    }
    by_cat: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in results:
        by_cat[r.category][0] += r.correct
        by_cat[r.category][1] += 1
    summary["by_category"] = {k: f"{a}/{b}" for k, (a, b) in sorted(by_cat.items())}
    return summary


def print_results(results: list[CaseResult], summary: dict[str, Any], show_inventory: bool) -> None:
    for r in results:
        mark = "PASS" if r.correct else "FAIL"
        fmt = "fmt-ok" if r.format_ok else "fmt-BAD"
        failed = [k for k, v in {**r.checks, **r.format_checks}.items() if not v]
        out_tok = sum(c.output_tokens for c in r.calls)
        print(
            f"{mark} {fmt:7} {r.id:28} {r.kind:8} winner={r.winner!s:22} "
            f"out={out_tok:4} {r.latency:5.2f}s {'FAILED: ' + ','.join(failed) if failed else ''}"
        )
        if r.error:
            print(f"     error: {r.error}")
        if failed or r.error:
            print("     reply: " + r.reply.replace("\n", " ⏎ ")[:300])
    if show_inventory:
        print(f"\nInput-token inventory ({tokens.method()}; DeepSeek's tokenizer differs):")
        head = ("call", "n", "system", "payload min/med/max", "max_tok", "out")
        print("{:28} {:>3} {:>7} {:>22} {:>8} {:>6}".format(*head))
        for row in inventory(results):
            pay = f"{row['payload_min']}/{row['payload_median']}/{row['payload_max']}"
            print(
                f"{row['call']:28} {row['n']:3} {row['system']:7} {pay:>22} "
                f"{row['max_tokens']:8} {row['out_mean']:6}"
            )
    print("\n" + json.dumps(summary, indent=2, ensure_ascii=False))


def live_client() -> LLMClient:
    missing = [k for k in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL") if not os.environ.get(k)]
    if missing:
        raise SystemExit(f"--live needs {', '.join(missing)} in the environment")
    return LLMClient(
        base_url=os.environ["LLM_BASE_URL"],
        api_key=os.environ["LLM_API_KEY"],
        model=os.environ["LLM_MODEL"],
        timeout=float(os.environ.get("LLM_TIMEOUT", "60")),
        reasoning=reasoning_param(os.environ.get("LLM_REASONING")),
        # Same provider routing as the bot (default: providers that don't keep data).
        provider_prefs=json.loads(
            os.environ.get("OPENROUTER_PROVIDER_PREFS") or '{"data_collection": "deny"}'
        ),
    )


async def main_async(args: argparse.Namespace) -> int:
    selected = [c for c in cases() if not args.k or c.matches(args.k)]
    client = live_client() if args.live else None
    results: list[CaseResult] = []
    try:
        for _ in range(args.repeat):
            results.extend([await run_case(case, client) for case in selected])
    finally:
        if client is not None:
            await client.aclose()
    summary = report(results, args.live)
    print_results(results, summary, args.inventory or not args.live)
    if args.json:
        payload = {
            "summary": summary,
            "inventory": inventory(results),
            "results": [
                {**asdict(r), "calls": [{**asdict(c), "system": None} for c in r.calls]}
                for r in results
            ],
        }
        text = json.dumps(payload, indent=2, ensure_ascii=False)
        await asyncio.to_thread(Path(args.json).write_text, text)
    return 0 if summary["correct"] == summary["cases"] or args.live else 1


def main() -> None:
    ap = argparse.ArgumentParser(prog="python -m evals.run", description=__doc__)
    ap.add_argument("--live", action="store_true", help="call the real model (LLM_* env vars)")
    ap.add_argument("-k", help="only cases whose id/category matches this regex")
    ap.add_argument("--repeat", type=int, default=1, help="run every case N times")
    ap.add_argument("--inventory", action="store_true", help="print the token inventory")
    ap.add_argument("--json", help="write full results (no prompts, no keys) to this file")
    raise SystemExit(asyncio.run(main_async(ap.parse_args())))


if __name__ == "__main__":
    main()
