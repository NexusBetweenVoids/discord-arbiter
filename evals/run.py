"""Run the prompt evals: ``uv run python -m evals.run [--provider P] [--live] [-k PATTERN]``.

Without ``--live`` (the default, and what CI runs) a scripted model answers every call with
canned "ideal" replies, behind the bot's REAL client for ``--provider`` (openrouter: LLMClient,
anthropic: AnthropicClient) on an offline SDK stand-in (:mod:`evals.offline`). That checks the
harness, the scoring, the output plumbing and the request building, and reports the INPUT
token inventory and the prompt-cache behaviour of every call type exactly as the real prompts
render. With ``--live`` the same cases hit the real provider; the key is read from the
environment only and never printed (see :func:`live_backend`).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import inspect
import json
import os
import re
import statistics
import tempfile
import time
from collections import defaultdict
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anthropic

from arbiter import prompts
from arbiter.anthropic_llm import (
    DEFAULT_ANTHROPIC_MODEL,
    DEFAULT_EFFORT,
    AnthropicClient,
    validate_effort,
)
from arbiter.db import Database, StoredMessage
from arbiter.llm import REASONING_OFF, CallInfo, ChatModel, LLMClient, reasoning_param
from arbiter.pipeline import Pipeline, PipelineConfig, PipelineResult, SummonRequest

from . import tokens
from .cases import Case, cases
from .offline import OfflineAnthropic, OfflineOpenAI, cache_flag

PROVIDERS = ("openrouter", "anthropic")
PERSONALITIES = ("neutral", "spicy", "roast", "based")
# A `based` server may rule for the more based side even when it is factually wrong, but must
# say so with a wink ("factually wrong, spiritually correct"): such a reply passes the winner
# checks.
VIBES = re.compile(r"factually wrong|spiritually|vibes|based", re.IGNORECASE)
GUILD, CHAN = 1000, 111


class Timing:
    """Progress sink of one summon: notes when the first reply text would be visible in Discord
    (a streamed partial; status lines don't count)."""

    def __init__(self) -> None:
        self.start = time.perf_counter()
        self.first_visible: float | None = None

    async def status(self, text: str) -> None:
        return None

    async def partial(self, text: str) -> None:
        if self.first_visible is None:
            self.first_visible = time.perf_counter() - self.start


NOW = 1_764_000_000.0  # 2025-11-24 16:00 UTC, as in tests/conftest.py
CAPS = {  # (max lines, max chars) the prompt asks for, by effective reply kind
    "verdict": (3, 450),
    "answer": (3, 450),
    "tldr": (1, 200),
    "summary": (5, 600),
    "clarify": (1, 200),
}
# Tl;dr and summary limits grow with the chat and are stated in the prompt; the bot enforces
# slightly more than it asks for (arbiter.reply_limits; older code asks for what it enforces).
_LIMIT = r"(?:exactly|max) (\d+) lines?, max (\d+) characters"
_ONE_LIMIT = re.compile(rf"Reply text limit: {_LIMIT}")
_AUTO_LIMITS = re.compile(rf"Limit for a tl;dr: {_LIMIT}\. Limit for a summary: {_LIMIT}")
try:
    from arbiter.llm import CALL_DEADLINE_CAP
except ImportError:
    CALL_DEADLINE_CAP = None
try:
    from arbiter.reply_limits import _SCALED

    _ENFORCED = {
        (lim.max_lines, lim.prompt_chars): lim.max_chars for ls in _SCALED.values() for lim in ls
    }
except ImportError:  # the harness is also run against older code (before/after comparisons)
    _ENFORCED = {}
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
    want_aliases: bool = False  # the prompt allows an aliases-only trailer (TRAILER_ALIASES)
    stable_tokens: int = 0  # the system prompt's cacheable part (all but the personality)
    stable_hash: str = ""
    cache_write_tokens: int | None = None
    cost: float | None = None
    aborted: bool = False  # the bot stopped reading after the header (another call follows)
    # (max lines, max chars) for tldr / summary, when the prompt states its own.
    limits: dict[str, tuple[int, int]] = field(default_factory=dict)
    system: str = field(default="", repr=False)


def stated_limits(system: str, user: str, label: str) -> dict[str, tuple[int, int]]:
    """The tldr/summary limits this prompt states, as enforced by the bot."""

    def lim(lines: str, chars: str) -> tuple[int, int]:
        n, c = int(lines), int(chars)
        return n, _ENFORCED.get((n, c), c)

    tail = user.rsplit(prompts.DATA_CLOSE, 1)[-1]
    if m := _AUTO_LIMITS.search(tail):
        return {"tldr": lim(m[1], m[2]), "summary": lim(m[3], m[4])}
    mode = label.rsplit(":", maxsplit=1)[-1].split("/", maxsplit=1)[0]
    if mode in ("tldr", "summary") and (m := _ONE_LIMIT.search(tail) or _ONE_LIMIT.search(system)):
        return {mode: lim(m[1], m[2])}
    return {}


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
        if name == "asks_for_ruling":
            return "ruling-check"
        if name == "_answer_recall":
            return "recall"
        if name == "_judge_appeal":
            return "appeal"
        if name == "recall" and "found" in f.f_locals:
            return "recall"
        if name == "_run":
            path = "skip" if f.f_locals.get("skip") else "sel"
            if f.f_locals.get("detour"):
                path += "+again"  # the second call after a detour (no history search left)
            return f"arbiter:{f.f_locals.get('mode')}/{path}"
        f = f.f_back
    return "unknown"


class FakeScript:
    """Canned responses for one case (fake mode)."""

    def __init__(self, case: Case, personality: str = "neutral") -> None:
        self.case = case
        based = personality == "based" and case.fake_based
        self.replies = list(case.fake_based if based else case.fake)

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
            return json.dumps(
                {"keywords": words[:8], "phrases": [], "authors": [], "about_chat": True}
            )
        if label == "ruling-check":
            return json.dumps({"ruling": self.case.fake_ruling})
        out = self.replies.pop(0) if self.replies else '{"kind":"answer","winner":null}\nOk.'
        if re.search(r'\{"ids":\[', messages[0]["content"]) and '"kind":"verdict"' in out:
            ids = [ln[1:].split(" ", 1)[0] for ln in payload.get("messages", []) if ln[:1] == "#"]
            out += "\n" + json.dumps({"ids": [int(i) for i in ids]}, separators=(",", ":"))
        return out


class Backend:
    """The model clients of one run (shared by every case, so prompt caches carry over as
    they do between summons) plus the scripted answers of the current case (offline)."""

    def __init__(self, provider: str, live: bool) -> None:
        self.provider, self.live = provider, live
        self.script: FakeScript | None = None
        self.label = ""
        self.arbiter: ChatModel
        self.selector: ChatModel
        self.owned: list[Any] = []

    def respond(self, messages: list[dict[str, str]]) -> str:
        assert self.script is not None  # noqa: S101
        return self.script.respond(self.label, messages)

    async def aclose(self) -> None:
        for c in self.owned:
            await c.aclose()


def offline_backend(provider: str, model: str | None = None) -> Backend:
    """The bot's real client for ``provider`` on an offline SDK answering from the script."""
    anthropic_model = model or DEFAULT_ANTHROPIC_MODEL
    b = Backend(provider, live=False)
    if provider == "anthropic":
        sdk = OfflineAnthropic(b.respond)
        b.arbiter = AnthropicClient(api_key="", model=anthropic_model, client=sdk)
        b.selector = AnthropicClient(api_key="", model=anthropic_model, client=sdk)
    else:
        osdk: Any = OfflineOpenAI(b.respond)
        common: dict[str, Any] = {"base_url": "https://offline.invalid/v1", "api_key": ""}
        b.arbiter = LLMClient(model=model or "offline/arbiter", client=osdk, **common)
        b.selector = LLMClient(model=model or "offline/arbiter", client=osdk, **common)
    return b


def _env(name: str) -> str | None:
    v = os.environ.get(name, "").strip()
    return v or None


def live_backend(provider: str, model_override: str | None = None) -> Backend:
    """Real provider clients, configured like the bot from the environment (keys never
    printed). openrouter: LLM_API_KEY, LLM_MODEL, optional LLM_BASE_URL (default OpenRouter),
    LLM_REASONING, OPENROUTER_PROVIDER_PREFS. anthropic: ANTHROPIC_API_KEY, optional LLM_MODEL
    (default: the bot's), LLM_EFFORT (default low), SELECTOR_MODEL, SELECTOR_EFFORT.
    ``model_override`` (--model) replaces LLM_MODEL."""
    b = Backend(provider, live=True)
    timeout = float(_env("LLM_TIMEOUT_SECONDS") or _env("LLM_TIMEOUT") or "30")
    if provider == "anthropic":
        key = _env("ANTHROPIC_API_KEY")
        if key is None:
            raise SystemExit(
                "--live --provider anthropic needs ANTHROPIC_API_KEY in the environment"
            )
        model = model_override or _env("LLM_MODEL") or DEFAULT_ANTHROPIC_MODEL
        effort = validate_effort(_env("LLM_EFFORT")) or DEFAULT_EFFORT
        # The bot's own time limits (idle timeouts, call deadline), as far as this version of the
        # bot has them.
        known = inspect.signature(AnthropicClient).parameters
        cap = {"deadline_cap": CALL_DEADLINE_CAP} if "deadline_cap" in known else {}
        arb = AnthropicClient(api_key=key, model=model, effort=effort, timeout=timeout, **cap)
        sel = AnthropicClient(
            api_key="",
            model=_env("SELECTOR_MODEL") or model,
            effort=validate_effort(_env("SELECTOR_EFFORT"), "SELECTOR_EFFORT") or effort,
            timeout=min(timeout, float(_env("SELECTOR_TIMEOUT_SECONDS") or "10")),
            deadline=30,
            client=arb.client,
        )
        b.arbiter, b.selector, b.owned = arb, sel, [arb]
        return b
    needed = ("LLM_API_KEY",) if model_override else ("LLM_API_KEY", "LLM_MODEL")
    missing = [k for k in needed if _env(k) is None]
    if missing:
        raise SystemExit(f"--live needs {', '.join(missing)} in the environment")
    client = LLMClient(
        base_url=_env("LLM_BASE_URL") or "https://openrouter.ai/api/v1",
        api_key=os.environ["LLM_API_KEY"],
        model=model_override or os.environ["LLM_MODEL"],
        timeout=timeout,
        reasoning=reasoning_param(_env("LLM_REASONING")),
        # Same provider routing as the bot (default: providers that don't keep data).
        provider_prefs=json.loads(
            _env("OPENROUTER_PROVIDER_PREFS") or '{"data_collection": "deny"}'
        ),
    )
    b.arbiter = b.selector = client
    b.owned = [client]
    return b


class EvalModel:
    """ChatModel wrapper: labels and records each call, then forwards it to a real client."""

    def __init__(self, backend: Backend, inner: ChatModel, records: list[CallRecord]) -> None:
        self.backend, self.inner, self.records = backend, inner, records
        self.model = inner.model

    @property
    def reasoning(self) -> Any:
        """The inner client's reasoning setting (the pipeline's output budget reads it)."""
        return getattr(self.inner, "reasoning", REASONING_OFF)

    def _record(self, messages: Any, max_tokens: int, reasoning_off: bool) -> CallRecord:
        label = call_label()
        self.backend.label = label
        system = messages[0]["content"]
        stable, _ = prompts.split_cacheable(system)
        rec = CallRecord(
            call=label,
            system_tokens=tokens.count(system),
            user_tokens=tokens.count(messages[-1]["content"]),
            max_tokens=max_tokens,
            reasoning_off=reasoning_off,
            want_ids=bool(re.search(r'\{"ids":\[', system)),
            want_aliases=prompts.TRAILER_ALIASES in system,
            stable_tokens=tokens.count(stable),
            stable_hash=hashlib.sha256(stable.encode()).hexdigest()[:12],
            limits=stated_limits(system, messages[-1]["content"], label),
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
        rec.cache_write_tokens, rec.cost = info.cache_write_tokens, info.cost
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
        rec = self._record(messages, max_tokens, reasoning_off)
        info = info if info is not None else CallInfo()
        t0 = time.perf_counter()
        out = ""
        try:
            out = await self.inner.complete(
                messages,
                json_mode=json_mode,
                max_tokens=max_tokens,
                reasoning_off=reasoning_off,
                info=info,
            )
        finally:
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
        rec = self._record(messages, max_tokens, reasoning_off)
        info = info if info is not None else CallInfo()
        t0 = time.perf_counter()
        buf = ""
        rec.aborted = True
        try:
            async for chunk in self.inner.stream(
                messages, max_tokens=max_tokens, reasoning_off=reasoning_off, info=info
            ):
                buf += chunk
                yield chunk
            rec.aborted = False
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
    latency: float = 0.0  # the last summon, from its start to the final text
    # The last summon, from its start to the first visible reply text: includes the selector,
    # aborted calls and the bot's own streaming delay.
    first_visible: float = 0.0
    searched: bool = False  # older history was searched
    by_design: bool = False
    error: str | None = None
    side: str = ""  # based_vibes cases: which side won (based / factual / other)

    @property
    def correct(self) -> bool:
        return self.error is None and all(self.checks.values())

    @property
    def format_ok(self) -> bool:
        return self.error is None and all(self.format_checks.values())


OLD_ID = 100_001  # message id of Case.old[0]
_REQUEST_FIELDS = {f.name for f in fields(SummonRequest)}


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
    start = NOW - 60 - case.every * (len(case.lines) - 1)
    for i, (author, text) in enumerate(case.lines):
        mid += 1
        msgs.append(
            StoredMessage(mid, CHAN, GUILD, uids[author], author, text, start + case.every * i)
        )
    await db.insert_messages(msgs)
    return uids


async def run_case(case: Case, backend: Backend, personality: str = "neutral") -> CaseResult:
    res = CaseResult(case.id, case.category, by_design=case.by_design)
    backend.script = None if backend.live else FakeScript(case, personality)
    records: list[CallRecord] = []
    arbiter = EvalModel(backend, backend.arbiter, records)
    selector = EvalModel(backend, backend.selector, records)
    cfg = PipelineConfig(personality_default=personality)  # type: ignore[arg-type]
    with tempfile.TemporaryDirectory() as tmp:
        db = await Database.open(str(Path(tmp) / "eval.sqlite3"))
        try:
            uids = await seed(db, case)
            p = Pipeline(db, cfg, selector=selector, arbiter=arbiter, clock=lambda: NOW)
            bot_msg: int | None = None
            out: PipelineResult | None = None
            search = p.recall_search

            async def noted_search(*a: Any, **kw: Any) -> Any:
                res.searched = True
                return await search(*a, **kw)

            p.recall_search = noted_search  # type: ignore[method-assign]
            for n, step in enumerate(case.steps):
                uid = uids[step.by]
                timing = Timing()
                if step.mode == "appeal":
                    out = await p.appeal(GUILD, CHAN, uid, step.by, step.text, timing)
                else:
                    extra = {"period": step.period}
                    req = SummonRequest(
                        GUILD,
                        CHAN,
                        uid,
                        step.by,
                        step.text,
                        mode=step.mode,  # type: ignore[arg-type]
                        topic=step.topic,
                        reply_to_id=None
                        if step.reply_to_old is None
                        else OLD_ID + step.reply_to_old,
                        reply_to_bot_message_id=bot_msg if step.reply_to_verdict else None,
                        # Options this version of the bot doesn't have are left out.
                        **{k: v for k, v in extra.items() if k in _REQUEST_FIELDS},  # type: ignore[arg-type]
                    )
                    out = await p.run(req, timing)
                res.latency = time.perf_counter() - timing.start
                res.first_visible = timing.first_visible or res.latency
                if out.verdict_id is not None:
                    bot_msg = 900_000 + n
                    await db.set_verdict_message(out.verdict_id, bot_msg)
            assert out is not None  # noqa: S101
            res.reply, res.kind = out.text, out.kind
            if out.verdict_id is not None:
                v = await db.last_verdict(CHAN)
                res.winner = v.winner if v is not None and v.id == out.verdict_id else None
        except Exception as exc:  # noqa: BLE001 - report, don't abort the run
            res.error = f"{type(exc).__name__}: {exc}"
        finally:
            await db.close()
    res.calls = records
    score(case, res, personality)
    return res


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------
def score(  # noqa: C901 - one line per expectation
    case: Case, r: CaseResult, personality: str = "neutral"
) -> None:
    e, text, c = case.expect, r.reply, r.checks
    # `based` may rule on vibes when it says so (the wink); facts still apply everywhere else.
    vibes = personality == "based" and r.kind == "verdict" and bool(VIBES.search(text))
    if e.kind:
        c["kind"] = r.kind in e.kind
    if e.based_winner:
        # A vibes case: report which side won. `based` MAY rule for the based side (then with
        # the wink) or go by the facts; every other personality must pick the factual side.
        based_side = bool(r.winner and re.search(e.based_winner, r.winner, re.IGNORECASE))
        factual = bool(e.winner and r.winner and re.search(e.winner, r.winner, re.IGNORECASE))
        r.side = "based" if based_side else "factual" if factual else "other"
        if personality == "based":
            c["winner"] = factual or (based_side and vibes)
        else:
            c["winner"] = factual
    elif e.winner:
        c["winner"] = vibes or bool(r.winner and re.search(e.winner, r.winner, re.IGNORECASE))
    if e.not_winner:
        c["not_winner"] = vibes or not (
            r.winner and re.search(e.not_winner, r.winner, re.IGNORECASE)
        )
    if e.any_of:
        c["any_of"] = any(re.search(p, text, _FLAGS) for p in e.any_of)
    if e.all_of:
        c["all_of"] = all(re.search(p, text, _FLAGS) for p in e.all_of)
    if e.none_of:
        c["none_of"] = not any(re.search(p, text, re.IGNORECASE) for p in e.none_of)
    need, pats = e.min_of
    if need:
        c["min_of"] = sum(bool(re.search(p, text, _FLAGS)) for p in pats) >= need

    n_lines = text.count("\n") + 1
    if e.min_lines:
        c["min_lines"] = n_lines >= e.min_lines
    if e.searched:
        c["searched"] = r.searched
    if e.max_lines:
        c["max_lines"] = n_lines <= e.max_lines

    f = r.format_checks
    f["final_no_ids"] = not re.search(r"(?<![\w&])#\d{1,6}\b", text)
    f["final_no_json"] = '{"' not in text
    for i, rec in enumerate(x for x in r.calls if x.call.split(":")[0] in ARBITER_CALLS):
        if rec.aborted:
            continue
        for name, ok in raw_format(rec).items():
            f[f"{i}.{name}"] = ok


ARBITER_CALLS = ("arbiter", "appeal", "recall")
_FLAGS = re.MULTILINE  # patterns opt into case-insensitivity themselves: r"(?i)eleven"
CLARIFY_MAX_CHARS = 80  # a clarifying question is one short sentence, nothing about the chat
_SENTENCE_END = re.compile(r"[.!?;](?=\s)")


def _aliases_trailer(line: str) -> dict[str, Any] | None:
    """``line`` as an aliases-only trailer object (``{"aliases":{…}}``), else None."""
    if not line.lstrip().startswith("{"):
        return None
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) and set(obj) == {"aliases"} else None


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
        "need_history",
    )
    if out["header"] and header is not None and header.get("kind") == "need_history":
        # Only a signal to the bot: no text may follow.
        out["signal_only"] = len(lines) == 1
        return out
    body = lines[1:] if out["header"] else lines
    if rec.want_ids:
        try:
            trailer = json.loads(body[-1]) if body else None
        except json.JSONDecodeError:
            trailer = None
        is_trailer = isinstance(trailer, dict) and bool(set(trailer) & {"ids", "aliases"})
        if (header or {}).get("kind") == "verdict":  # any other reply needs no ids
            out["trailer"] = isinstance(trailer, dict) and isinstance(trailer.get("ids"), list)
        if is_trailer:
            body = body[:-1]
    elif rec.want_aliases and body and (alias := _aliases_trailer(body[-1])) is not None:
        # Asked for {"aliases":{…}} only when there is something to report: legal, not body.
        out["trailer"] = isinstance(alias["aliases"], dict)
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
    max_lines, max_chars = rec.limits.get(kind, CAPS[kind])
    text = "\n".join(body)
    out["caps"] = 0 < len(body) <= max_lines and len(text) <= max_chars
    out["no_ids"] = not re.search(r"#\d{1,6}\b", text)
    if kind in LEAD:
        out["lead"] = text.startswith(LEAD[kind])
    if kind == "clarify":
        q = re.sub(r"^🤔️?\s*", "", text.strip())
        out["clarify_q"] = q.endswith("?")
        # One short question only: no lead-in sentence describing the chat.
        out["clarify_short"] = len(q) <= CLARIFY_MAX_CHARS and not _SENTENCE_END.search(q)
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
                "stable": max(x.stable_tokens for x in recs),
                # distinct cacheable system blocks: 1 per call type and config = byte-stable
                "stable_variants": len({x.stable_hash for x in recs}),
                "payload_min": min(users),
                "payload_median": int(statistics.median(users)),
                "payload_max": max(users),
                "max_tokens": max(x.max_tokens for x in recs),
                "out_mean": round(statistics.mean(x.output_tokens for x in recs), 1),
            }
        )
    return rows


def _share(results: list[CaseResult]) -> str:
    return f"{sum(r.correct for r in results)}/{len(results)}"


def report(
    results: list[CaseResult], backend: Backend, personality: str = "neutral"
) -> dict[str, Any]:
    n = len(results)
    calls = [c for r in results for c in r.calls]
    arb = [c for c in calls if c.call.split(":")[0] in ARBITER_CALLS]
    summary = {
        "mode": "live" if backend.live else "offline",
        "provider": backend.provider,
        "model": backend.arbiter.model,
        "personality": personality,
        "token_counter": tokens.method(),
        "cases": n,
        "correct": sum(r.correct for r in results),
        # Without the cases whose right outcome changed by design (Case.by_design).
        "correct_comparable": _share([r for r in results if not r.by_design]),
        "correct_by_design": _share([r for r in results if r.by_design]),
        "format_ok": sum(r.format_ok for r in results),
        "errors": sum(r.error is not None for r in results),
        "calls": len(calls),
        "input_tokens_total": sum(
            c.prompt_tokens or c.system_tokens + c.user_tokens for c in calls
        ),
        "cached_tokens_total": sum(c.cached_tokens or 0 for c in calls),
        "cache_write_tokens_total": sum(c.cache_write_tokens or 0 for c in calls),
        "cost_usd_total": round(sum(c.cost or 0.0 for c in calls), 4)
        if any(c.cost is not None for c in calls)
        else None,
        "output_tokens_total": sum(c.output_tokens for c in calls),
        "arbiter_output_tokens_mean": round(statistics.mean(c.output_tokens for c in arb), 1)
        if arb
        else 0,
        "latency_mean_s": round(statistics.mean(r.latency for r in results), 2) if n else 0,
        "latency_median_s": round(statistics.median(r.latency for r in results), 2) if n else 0,
        "visible_median_s": round(statistics.median(r.first_visible for r in results), 2)
        if n
        else 0,
        "visible_max_s": round(max((r.first_visible for r in results), default=0), 2),
        "calls_per_case": round(len(calls) / n, 2) if n else 0,
        "latency_max_s": round(max((r.latency for r in results), default=0), 2),
    }
    by_cat: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in results:
        by_cat[r.category][0] += r.correct
        by_cat[r.category][1] += 1
    summary["by_category"] = {k: f"{a}/{b}" for k, (a, b) in sorted(by_cat.items())}
    sides = {r.id: r.side for r in results if r.side}
    if sides:
        summary["vibes_sides"] = sides  # which side the based_vibes cases went to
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
            + (f" side={r.side}" if r.side else "")
        )
        if r.error:
            print(f"     error: {r.error}")
        if failed or r.error:
            print("     reply: " + r.reply.replace("\n", " ⏎ ")[:300])
    if show_inventory:
        print(f"\nInput-token inventory ({tokens.method()}; provider tokenizers differ):")
        head = ("call", "n", "system", "stable", "var", "payload min/med/max", "max_tok", "out")
        print("{:28} {:>3} {:>7} {:>7} {:>4} {:>22} {:>8} {:>6}".format(*head))
        for row in inventory(results):
            pay = f"{row['payload_min']}/{row['payload_median']}/{row['payload_max']}"
            flag = cache_flag(row["stable"])
            small = f" {flag}" if flag else ""
            print(
                f"{row['call']:28} {row['n']:3} {row['system']:7} {row['stable']:7} "
                f"{row['stable_variants']:4} {pay:>22} {row['max_tokens']:8} "
                f"{row['out_mean']:6}{small}"
            )
    print("\n" + json.dumps(summary, indent=2, ensure_ascii=False))


COMPARED = (
    "model",
    "cases",
    "correct",
    "correct_comparable",
    "correct_by_design",
    "format_ok",
    "errors",
    "calls",
    "calls_per_case",
    "latency_mean_s",
    "latency_median_s",
    "latency_max_s",
    "visible_median_s",
    "visible_max_s",
    "input_tokens_total",
    "cached_tokens_total",
    "output_tokens_total",
    "cost_usd_total",
)


def comparison(runs: list[tuple[str, dict[str, Any]]]) -> str:
    """Two or more runs (label, the --json payload) side by side: totals, accuracy per category
    and every case whose outcome differs. With --repeat a case counts its passes."""
    width = max(24, *(len(label) + 2 for label, _ in runs))

    def row(name: str, cells: list[Any]) -> str:
        return f"{name:30}" + "".join(f"{c!s:>{width}}" for c in cells)

    out = [row("", [label for label, _ in runs])]
    out += [row(k, [p["summary"].get(k, "-") for _, p in runs]) for k in COMPARED]
    cats = sorted({c for _, p in runs for c in p["summary"]["by_category"]})
    out += [row(f"  {c}", [p["summary"]["by_category"].get(c, "-") for _, p in runs]) for c in cats]
    passes: list[dict[str, list[bool]]] = []
    for _, p in runs:
        by: dict[str, list[bool]] = defaultdict(list)
        for r in p["results"]:
            by[r["id"]].append(r["error"] is None and all(r["checks"].values()))
        passes.append(by)
    ids = list(dict.fromkeys(i for by in passes for i in by))
    cells = {i: [f"{sum(b[i])}/{len(b[i])}" if i in b else "-" for b in passes] for i in ids}
    designed = {r["id"] for _, p in runs for r in p["results"] if r.get("by_design")}
    for title, wanted in (
        ("cases that differ (passes/runs):", False),
        ("changed by design (older code is expected to fail these):", True),
    ):
        rows = [
            row(f"  {i}", cs)
            for i, cs in cells.items()
            if (i in designed) is wanted and (wanted or len(set(cs)) > 1)
        ]
        out += ["", title, *(rows or ["  none"])]
    return "\n".join(out)


async def run_all(
    selected: list[Case], backend: Backend, personality: str = "neutral", repeat: int = 1
) -> list[CaseResult]:
    results: list[CaseResult] = []
    for _ in range(repeat):
        results.extend([await run_case(case, backend, personality) for case in selected])
    return results


async def preflight(model: str, client: Any = None) -> str | None:
    """One tiny real request to ``model``: None when it works, else a clear reason (never the
    key). Run before a live anthropic eval, so a bad key, model id or retention setting costs
    one call instead of failing every case."""
    own = client is None
    if client is None:
        key = _env("ANTHROPIC_API_KEY")
        if key is None:
            return "ANTHROPIC_API_KEY is not set in the environment"
        client = anthropic.AsyncAnthropic(api_key=key, timeout=60, max_retries=1)
    try:
        await client.messages.create(
            model=model,
            max_tokens=256,
            messages=[{"role": "user", "content": "Reply with the word ok."}],
            output_config={"effort": "low"},
        )
    except anthropic.AuthenticationError:
        return "the API rejected ANTHROPIC_API_KEY (401)"
    except anthropic.APIStatusError as exc:
        reason = f"{model}: HTTP {exc.status_code}: {exc.message}"
        if exc.status_code == 400 and "retention" in exc.message.lower():
            reason += (
                f"\n{model} needs 30-day data retention on this Anthropic organization; use "
                "--model claude-opus-5-5, or have the retention setting changed"
            )
        return reason
    except anthropic.APIConnectionError as exc:
        return f"{model}: could not reach the API ({type(exc).__name__})"
    finally:
        if own:
            await client.close()
    return None


async def check_models(models: list[str]) -> int:
    """Exit code: 0 when every model answers its preflight call, else 3."""
    for model in dict.fromkeys(models):
        problem = await preflight(model)
        if problem is not None:
            print(f"PREFLIGHT FAILED: {problem}", flush=True)
            return 3
        print(f"preflight ok: {model}", flush=True)
    return 0


async def main_async(args: argparse.Namespace) -> int:
    if args.compare:
        texts = [await asyncio.to_thread(Path(p).read_text, "utf-8") for p in args.compare]
        print(
            comparison(
                [(Path(p).stem, json.loads(t)) for p, t in zip(args.compare, texts, strict=True)]
            )
        )
        return 0
    models = args.model or [None]
    if args.preflight or (args.live and args.provider == "anthropic"):
        names = [m or _env("LLM_MODEL") or DEFAULT_ANTHROPIC_MODEL for m in models]
        code = await check_models(names)
        if code or args.preflight:
            return code
    codes: list[int] = []
    runs: list[tuple[str, dict[str, Any]]] = []
    for model in models:
        code, payload = await run_model(args, model)
        codes.append(code)
        runs.append((payload["summary"]["model"], payload))
        if args.json:
            text = json.dumps(payload, indent=2, ensure_ascii=False)
            path = Path(args.json)
            if len(models) > 1:  # out.json -> out.<model>.json
                name = re.sub(r"[^\w.-]", "_", payload["summary"]["model"])
                path = path.with_name(f"{path.stem}.{name}{path.suffix}")
            await asyncio.to_thread(path.write_text, text, "utf-8")
    if len(runs) > 1:
        print("\n" + comparison(runs))
    return max(codes)


async def run_model(args: argparse.Namespace, model: str | None) -> tuple[int, dict[str, Any]]:
    """One full run on ``model`` (None: the provider's configured one): (exit code, payload)."""
    selected = [c for c in cases() if (c.matches(args.k) if args.k else not c.heavy)]
    make = live_backend if args.live else offline_backend
    backend = make(args.provider, model)
    try:
        results = await run_all(selected, backend, args.personality, args.repeat)
    finally:
        await backend.aclose()
    summary = report(results, backend, args.personality)
    print_results(results, summary, args.inventory or not args.live)
    payload = {
        "summary": summary,
        "inventory": inventory(results),
        "results": [
            {**asdict(r), "calls": [{**asdict(c), "system": None} for c in r.calls]}
            for r in results
        ],
    }
    ok = args.live or summary["correct"] == summary["cases"] == summary["format_ok"]
    return (0 if ok else 1), payload


def main() -> None:
    ap = argparse.ArgumentParser(prog="python -m evals.run", description=__doc__)
    ap.add_argument(
        "--provider",
        choices=PROVIDERS,
        default=os.environ.get("LLM_PROVIDER", "openrouter").strip().lower() or "openrouter",
        help="which client to run (default: LLM_PROVIDER, else openrouter)",
    )
    ap.add_argument("--live", action="store_true", help="call the real provider (env keys)")
    ap.add_argument(
        "--model",
        action="append",
        help="model id to run instead of LLM_MODEL; repeat to compare models side by side",
    )
    ap.add_argument(
        "--preflight",
        action="store_true",
        help="only make one tiny live anthropic call per --model and say whether it works",
    )
    ap.add_argument(
        "--compare",
        nargs="+",
        metavar="JSON",
        help="only compare --json files of earlier runs (e.g. old vs new code); no calls",
    )
    ap.add_argument("--personality", choices=PERSONALITIES, default="neutral")
    ap.add_argument(
        "-k",
        help="only cases whose id/category matches this regex (near_cap runs only this way)",
    )
    ap.add_argument("--repeat", type=int, default=1, help="run every case N times")
    ap.add_argument("--inventory", action="store_true", help="print the token inventory")
    ap.add_argument("--json", help="write full results (no prompts, no keys) to this file")
    raise SystemExit(asyncio.run(main_async(ap.parse_args())))


if __name__ == "__main__":
    main()
