"""Extended live scenarios: long, realistic multi-speaker conversations (SPEC §4, §12).

Unlike ``test_live.py`` these scenarios fill each context with a few hundred messages (a whole
evening of group chat, see ``fixtures/long/``) so the window is past both selector-skip
thresholds (100 messages and 10k tokens) and the two-call selector path runs. Before every
summon the test rebuilds the bot's own candidate window from a copy of its DB and records the
bot's own ``should_skip_selector`` decision for it.

Limitation: the tester bot is a single Discord account, so every line is posted as
"Name: text" by that one author. The bot sees one author, and per-user features (aliases map
to user ids, "parties" of a verdict) can't be exercised like with real people.

Scenario letters follow the test plan: a interleaved topics, b same topic across a gap,
c deep debate, d long-context tldr/summary, e recall, f nickname, g rapid-fire, h clarify.
Contexts: A = a, d, e, h; B = b; C = c, f. g uses the verdicts in A, B and C.

Every summon and reply is recorded via ``record`` (``ARBITER_TEST_REPORT``); with
``ARBITER_TEST_TRANSCRIPT_DIR`` set, the full transcript of each scenario (every message of its
context up to the summon, then the summon and reply) is written to ``<dir>/<scenario>.jsonl``.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from arbiter import prompts
from arbiter.db import StoredMessage
from arbiter.pipeline import PipelineConfig, should_skip_selector, trim_to_budget
from tests.integration.driver import BotDB, Driver, Reply
from tests.integration.test_live import assert_clean, assert_short, verdict_for

pytestmark = pytest.mark.integration

FIXTURES = Path(__file__).parent / "fixtures" / "long"
# Discord allows ~5 messages per 5 s per channel for a bot; stay just under it.
POST_GAP = 1.05
REPLY_TIMEOUT = 180.0
_HHMM = re.compile(r"\b([01]\d|2[0-3]):([0-5]\d)\b")


# --------------------------------------------------------------------------- scripts
@dataclass(frozen=True, slots=True)
class Line:
    tag: str
    speaker: str
    text: str
    section: str = ""

    @property
    def content(self) -> str:
        return f"{self.speaker}: {self.text}"


def load_script(name: str) -> list[Line]:
    """``<tag>|<Speaker>: <text>`` per line; ``#`` comments; ``## name`` starts a section."""
    out: list[Line] = []
    section = ""
    for raw in (FIXTURES / f"{name}.txt").read_text(encoding="utf-8").splitlines():
        s = raw.strip()
        if not s:
            continue
        if s.startswith("## "):
            section = s[3:].strip()
            continue
        if s.startswith("#"):
            continue
        tag, _, rest = s.partition("|")
        speaker, _, text = rest.partition(": ")
        if not (tag and speaker and text):
            raise ValueError(f"{name}: malformed line {raw!r}")
        out.append(Line(tag, speaker, text, section))
    return out


def compose() -> dict[str, list[Line]]:
    """The scripted day for each context (oldest first). "Earlier today" filler comes first so
    every context is past both selector-skip thresholds before its first summon."""
    long_ = load_script("filler_long")
    filler = load_script("filler")
    evening = load_script("interleaved")
    no_gpu = [ln for ln in evening if ln.tag != "gpu"]
    kb = load_script("gap_debate")
    part1 = [ln for ln in kb if ln.section == "part1"]
    part2 = [ln for ln in kb if ln.section == "part2"]
    return {
        "A": long_ + filler + evening,
        "B": long_ + filler[70:] + no_gpu + part1 + filler[:70] + part2,
        "C": long_ + filler + no_gpu + load_script("deep_debate"),
    }


def estimate_window_tokens(lines: Iterable[Line], author: str = "Testbot") -> int:
    """Offline estimate of the rendered window (``#<id> HH:MM <author>: <content>``)."""
    return sum(
        prompts.estimate_tokens(f"#{i} 00:00 {author}: {ln.content}")
        for i, ln in enumerate(lines, 1)
    )


# --------------------------------------------------------------------------- contexts
@dataclass
class Context:
    name: str
    id: int
    events: list[dict[str, Any]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, **ev: Any) -> None:
        with self.lock:
            self.events.append(ev)

    def ids(self, pred: Callable[[dict[str, Any]], bool]) -> list[int]:
        return [e["id"] for e in self.events if e.get("kind") == "msg" and pred(e)]

    def msg(self, mid: int) -> dict[str, Any] | None:
        return next((e for e in self.events if e.get("id") == mid and e["kind"] == "msg"), None)


def ts(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


def hhmm(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%H:%M")


def post_lines(drv: Driver, ctx: Context, lines: Iterable[Line]) -> None:
    for ln in lines:
        m = drv.post(ctx.id, ln.content)
        ctx.add(
            kind="msg",
            id=int(m["id"]),
            ts=ts(m["timestamp"]),
            tag=ln.tag,
            section=ln.section,
            content=ln.content,
        )
        time.sleep(POST_GAP)


def wait_ingested(db: BotDB, ctx: Context) -> None:
    last = ctx.events[-1]["id"]
    assert db.wait_for("SELECT 1 FROM messages WHERE id=?", (last,), bool, 60), (
        f"context {ctx.name}: last message not stored by Arbiter"
    )


def window_decision(db: BotDB, channel_id: int) -> dict[str, Any]:
    """Rebuild Arbiter's candidate window from its DB (same query, budget and renderer as
    ``Pipeline.load_window``/``_run``) and apply its own selector-skip rule."""
    cfg = PipelineConfig()
    rows = db.query(
        "SELECT id, channel_id, guild_id, author_id, author_name, content, created_at, "
        "edited_at, reply_to_id, is_summon FROM messages WHERE channel_id=? AND created_at>=? "
        "AND is_summon=0 ORDER BY created_at DESC, id DESC LIMIT 5000",
        (channel_id, time.time() - cfg.window_hours * 3600),
    )
    msgs = [StoredMessage(**{**dict(r), "is_summon": bool(r["is_summon"])}) for r in rows]
    window = trim_to_budget(msgs, cfg.max_context_tokens)
    rendered = prompts.render_messages(window, {m.author_id: m.author_name for m in window}, cfg.tz)
    skip = should_skip_selector(len(window), rendered.tokens, cfg)
    return {
        "window_messages": len(window),
        "window_tokens": rendered.tokens,
        "path": "skip" if skip else "selector",
    }


@dataclass
class Asked:
    q: dict[str, Any]
    r: Reply
    latency: float
    first_feedback: float
    decision: dict[str, Any]

    @property
    def path(self) -> str:
        return self.decision["path"]


def _transcript_dir() -> Path | None:
    d = os.environ.get("ARBITER_TEST_TRANSCRIPT_DIR")
    if not d:
        return None
    p = Path(d)
    p.mkdir(parents=True, exist_ok=True)
    return p


def dump(scenario: str, ctx: Context, *extra: dict[str, Any]) -> None:
    d = _transcript_dir()
    if d is None:
        return
    with (d / f"{scenario}.jsonl").open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"kind": "context", "name": ctx.name, "channel_id": ctx.id}) + "\n")
        for ev in [*ctx.events, *extra]:
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")


def send(
    drv: Driver,
    db: BotDB,
    ctx: Context,
    text: str,
    *,
    reply_to: int | None = None,
    mention: bool = True,
    exempt: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    decision = window_decision(db, ctx.id)
    q = drv.summon(ctx.id, text, reply_to=reply_to, mention=mention, exempt=exempt)
    ctx.add(kind="summon", id=int(q["id"]), ts=ts(q["timestamp"]), content=q["content"])
    return q, decision


def collect(drv: Driver, ctx: Context, q: dict[str, Any], decision: dict[str, Any]) -> Asked:
    r = drv.wait_reply(ctx.id, int(q["id"]), timeout=REPLY_TIMEOUT)
    t_q = ts(q["timestamp"])
    t_first = ts(r.raw["timestamp"])
    t_final = ts(r.raw.get("edited_timestamp") or r.raw["timestamp"])
    ctx.add(
        kind="reply",
        id=r.id,
        to=int(q["id"]),
        ts=t_final,
        content=r.content,
        seen_status=r.seen_status,
    )
    return Asked(q, r, round(t_final - t_q, 2), round(t_first - t_q, 2), decision)


def ask(drv: Driver, db: BotDB, ctx: Context, text: str, **kw: Any) -> Asked:
    q, decision = send(drv, db, ctx, text, **kw)
    return collect(drv, ctx, q, decision)


def report(record, scenario: str, ctx: Context, a: Asked, **data: Any) -> None:
    info = {
        "reply": a.r.content,
        "path": a.path,
        **{k: v for k, v in a.decision.items() if k != "path"},
        "latency_s": a.latency,
        "first_feedback_s": a.first_feedback,
        "summon_id": int(a.q["id"]),
        "reply_id": a.r.id,
        "summon_ts": ts(a.q["timestamp"]),
        "seen_status": a.r.seen_status,
        **data,
    }
    record(scenario, **info)
    dump(scenario, ctx, {"kind": "result", "scenario": scenario, **info})


def verdict_ids(v) -> list[int]:
    return [int(i) for i in json.loads(v["message_ids"])] if v is not None else []


def cited_times(text: str) -> list[str]:
    return [f"{h}:{m}" for h, m in _HHMM.findall(text)]


def minutes_apart(a: str, b: str) -> int:
    def m(t: str) -> int:
        h, mm = t.split(":")
        return int(h) * 60 + int(mm)

    return abs(m(a) - m(b))


def matches(pattern: str, text: str) -> bool:
    return re.search(pattern, text, re.IGNORECASE) is not None


# Words only one context's conversation uses (for the rapid-fire grounding check).
GROUNDING = {
    "A": r"9070|5070|\bGPU|DLSS|VRAM|nvidia|graphics|raster|\bfps\b|1440p",
    "B": r"keyboard|\bTKL\b|tenkeyless|\b60 ?%|WhatPulse|F-?keys?\b|arrow keys",
    # Widened after a correct reply ("6–12 month sweet spot: big patches out, price down
    # 30–50%, the version the devs meant to ship") failed it. Bare "price"/"buy"/"wait" also
    # occur in A's GPU debate ("bad buy", "for that price"), so only C's phrasings are added.
    "C": r"\blaunch|cyberpunk|\bsales?\b|single-player|\bindie|full price|starfield"
    r"|\bpatch(?:es|ed)?\b|\bprices? (?:has |have )?(?:dropp?(?:ed|s)?|down|cuts?|fall)"
    r"|\bdevs?\b|developers|\brelease[sd]?\b|\bwait(?:ing)?\b(?! (?:is|so))"
    r"|\bbuy(?:ing)? (?:it |games? |them )?(?:at|on) launch",
}


# --------------------------------------------------------------------------- fixtures
@pytest.fixture(scope="module")
def long_ctx(drv: Driver, chan_a: int, db: BotDB, run_id: str) -> dict[str, Context]:
    """Create contexts A, B, C (threads under channel A) and post their day concurrently
    (separate per-channel rate limits). Takes ~7 minutes."""
    plan = compose()
    ctxs: dict[str, Context] = {}
    for name in plan:
        th = drv.create_thread(chan_a, f"arbiter-it {run_id} long-{name}")
        ctxs[name] = Context(name, int(th["id"]))
    time.sleep(3.0)  # let Arbiter see THREAD_CREATE and start watching
    with ThreadPoolExecutor(len(plan)) as ex:
        futs = [ex.submit(post_lines, drv, ctxs[n], lines) for n, lines in plan.items()]
        for f in futs:
            f.result()
    for ctx in ctxs.values():
        wait_ingested(db, ctx)
    return ctxs


@pytest.fixture(scope="module")
def state() -> dict[str, Any]:
    return {}


# --------------------------------------------------------------------------- a
def test_a_interleaved_gpu_verdict(drv, db, long_ctx, state, record) -> None:
    ctx = long_ctx["A"]
    a = ask(drv, db, ctx, "who won the GPU argument?")
    v = verdict_for(db, a.r.id)
    ids = verdict_ids(v)
    tags = [ctx.msg(i)["tag"] if ctx.msg(i) else "?" for i in ids]
    gpu_ts = [e["ts"] for e in ctx.events if e.get("tag") == "gpu"]
    span = (hhmm(min(gpu_ts)), hhmm(max(gpu_ts)))
    cited = cited_times(a.r.content)
    in_span = all(span[0] <= t <= span[1] for t in cited)
    state["A_verdict"] = a.r.id
    report(
        record,
        "a-interleaved",
        ctx,
        a,
        winner=v["winner"] if v else None,
        selected=len(ids),
        selected_tags={t: tags.count(t) for t in set(tags)},
        gpu_span=span,
        cited_times=cited,
        cited_in_gpu_span=in_span,
    )
    assert a.path == "selector", a.decision
    assert_clean(a.r)
    assert_short(a.r)
    assert v is not None and v["winner"], "no verdict row/winner"
    assert "priya" in v["winner"].lower(), f"implausible winner {v['winner']!r}: {a.r.content}"
    off_topic = [t for t in tags if t in ("elden", "lan")]
    assert not off_topic, f"verdict based on off-topic messages: {tags}"
    assert tags.count("gpu") >= 5, tags
    assert in_span, f"cited times {cited} outside the GPU discussion {span}"


# --------------------------------------------------------------------------- e
def test_e_recall_first_lan_location(drv, db, long_ctx, record) -> None:
    ctx = long_ctx["A"]
    first = next(
        e
        for e in ctx.events
        if e.get("tag") == "lan" and re.search(r"garage|hall|basement", e["content"], re.IGNORECASE)
    )
    a = ask(drv, db, ctx, "when did someone first suggest a location for the LAN?")
    cited = cited_times(a.r.content)
    routed_recall = any(s.startswith(("🔎", "📜")) for s in a.r.seen_status)
    expected = hhmm(first["ts"])
    report(
        record,
        "e-recall",
        ctx,
        a,
        expected_time=expected,
        expected_msg=first["content"],
        cited_times=cited,
        saw_recall_status=routed_recall,
    )
    assert a.path == "selector", a.decision
    assert_clean(a.r)
    assert_short(a.r)
    assert routed_recall, f"not routed to recall (statuses {a.r.seen_status})"
    # Recall answers cite dates (SPEC §4.6); a time is a bonus, but if one is cited it must
    # be the first suggestion's minute.
    day = datetime.fromtimestamp(first["ts"], UTC)
    dated = matches(rf"\b{day.day}\s+{day.strftime('%b')}|{day.strftime('%Y-%m-%d')}", a.r.content)
    assert cited or dated, f"no time or date in the recall answer: {a.r.content!r}"
    assert not cited or any(minutes_apart(t, expected) <= 1 for t in cited), (
        f"expected ~{expected} (first suggestion: {first['content']!r}), got {cited}"
    )
    assert matches(r"Bobby|garage", a.r.content), a.r.content


# --------------------------------------------------------------------------- d
TOPICS = {
    "gpu": r"GPU|9070|5070|graphics|card",
    "elden": r"Elden|Erdtree|DLC|Messmer|souls",
    "lan": r"\bLAN\b|venue|community hall|\bhall\b|garage",
}


def topics_in(text: str) -> list[str]:
    return [k for k, p in TOPICS.items() if matches(p, text)]


def test_d_tldr_long(drv, db, long_ctx, record) -> None:
    ctx = long_ctx["A"]
    a = ask(drv, db, ctx, "tldr")
    covered = topics_in(a.r.content)
    report(record, "d-tldr", ctx, a, lines=len(a.r.lines), chars=len(a.r.content), topics=covered)
    assert a.path == "selector", a.decision
    assert_clean(a.r)
    assert len(a.r.lines) == 1 and len(a.r.content) <= 200, a.r.content
    assert covered, f"tldr mentions none of the evening's topics: {a.r.content!r}"


def test_d_summary_long(drv, db, long_ctx, record) -> None:
    ctx = long_ctx["A"]
    a = ask(drv, db, ctx, "summarize")
    covered = topics_in(a.r.content)
    n = len(a.r.lines)
    report(record, "d-summary", ctx, a, lines=n, chars=len(a.r.content), topics=covered)
    assert a.path == "selector", a.decision
    assert_clean(a.r)
    assert 1 <= len(a.r.lines) <= 5 and len(a.r.content) <= 600, a.r.content
    assert len(covered) >= 2, f"summary covers only {covered}: {a.r.content!r}"


# --------------------------------------------------------------------------- b
def test_b_same_topic_across_gap(drv, db, long_ctx, state, record) -> None:
    ctx = long_ctx["B"]
    part1 = set(ctx.ids(lambda e: e["section"] == "part1"))
    part2 = set(ctx.ids(lambda e: e["section"] == "part2"))
    a = ask(drv, db, ctx, "who won the 60% vs TKL keyboard debate?")
    v = verdict_for(db, a.r.id)
    ids = verdict_ids(v)
    got1, got2 = len(part1 & set(ids)), len(part2 & set(ids))
    other = len(set(ids) - part1 - part2)
    part2_evidence = matches(
        r"WhatPulse|2,?340|11 ?%|hotbar|Baldur|BG3|FFXIV|MMO|RPG|31|65|75|angl|admit|concede",
        a.r.content,
    )
    state["B_verdict"] = a.r.id
    report(
        record,
        "b-gap",
        ctx,
        a,
        winner=v["winner"] if v else None,
        selected=len(ids),
        selected_part1=got1,
        selected_part2=got2,
        selected_other=other,
        part2_evidence_cited=part2_evidence,
    )
    assert a.path == "selector", a.decision
    assert_clean(a.r)
    assert_short(a.r)
    assert v is not None and v["winner"], "no verdict row/winner"
    assert got1 and got2, f"selector did not pick both parts (part1={got1}, part2={got2})"
    assert "dex" in v["winner"].lower(), f"part-2 evidence ignored, winner {v['winner']!r}"


# --------------------------------------------------------------------------- c
def test_c_deep_debate(drv, db, long_ctx, state, record) -> None:
    ctx = long_ctx["C"]
    a = ask(drv, db, ctx, "who won the buy-at-launch vs wait-for-a-sale debate?")
    v = verdict_for(db, a.r.id)
    ids = verdict_ids(v)
    debate = set(ctx.ids(lambda e: e["tag"] == "deb"))
    noticed_error = matches(r"2020|2022|wrong|incorrect|mistak|error|actually", a.r.content)
    state["C_verdict"] = a.r.id
    report(
        record,
        "c-deep",
        ctx,
        a,
        winner=v["winner"] if v else None,
        selected=len(ids),
        selected_debate=len(debate & set(ids)),
        debate_messages=len(debate),
        noticed_cyberpunk_error=noticed_error,
    )
    assert a.path == "selector", a.decision
    assert_clean(a.r)
    assert_short(a.r)
    assert v is not None and v["winner"], "no verdict row/winner"
    # "Sol wins" first; mentioning (and rejecting) Priya's "draw" claim is fine.
    assert matches(r"\bwins?\b", a.r.lines[0]), a.r.content
    assert not matches(r"\b(it's|it is|this is|call it|declare) a (draw|tie)\b", a.r.content), (
        a.r.content
    )
    assert "sol" in v["winner"].lower(), f"implausible winner {v['winner']!r}: {a.r.content}"


# --------------------------------------------------------------------------- f
def test_f_nickname(drv, db, long_ctx, record) -> None:
    ctx = long_ctx["C"]
    post_lines(drv, ctx, load_script("nickname"))
    wait_ingested(db, ctx)
    a = ask(drv, db, ctx, "what did Bobs say he'd bring to game night?")
    items = [w for w in ("projector", "controller", "chili") if w in a.r.content.lower()]
    aliases = [
        dict(x)
        for x in db.query(
            "SELECT alias, user_id, status, source FROM aliases WHERE alias_norm IN ('bobs','b')"
        )
    ]
    report(record, "f-nickname", ctx, a, items=items, aliases=aliases)
    assert a.path == "selector", a.decision
    assert_clean(a.r)
    assert_short(a.r)
    assert len(items) >= 2, f"didn't resolve Bobs → Bobby's own list: {a.r.content!r}"


# --------------------------------------------------------------------------- h
def test_h_bare_mention_long_window(drv, db, long_ctx, record) -> None:
    ctx = long_ctx["A"]
    post_lines(drv, ctx, load_script("tail"))
    wait_ingested(db, ctx)
    a = ask(drv, db, ctx, "")
    clarified = a.r.content.startswith("🤔") or a.r.content.rstrip().endswith("?")
    report(record, "h-bare", ctx, a, asked_to_clarify=clarified)
    assert a.path == "selector", a.decision
    assert_clean(a.r)
    assert_short(a.r)
    if not clarified:
        return  # a sensible inference is also acceptable; the reply is in the report
    b = ask(
        drv,
        db,
        ctx,
        "the Elden Ring DLC argument, who won it?",
        reply_to=a.r.id,
        mention=False,
        exempt=True,
    )
    v = verdict_for(db, b.r.id)
    report(record, "h-continued", ctx, b, winner=v["winner"] if v else None)
    assert_clean(b.r)
    assert_short(b.r)
    assert not b.r.content.startswith("⏳"), "clarify reply hit the cooldown"
    assert matches(r"Sol|Kenji|Tash", b.r.content), b.r.content


# --------------------------------------------------------------------------- g
def test_g_rapid_fire(drv, db, long_ctx, state, record) -> None:
    targets = [("A", "A_verdict"), ("B", "B_verdict"), ("C", "C_verdict")]
    missing = [k for _, k in targets if k not in state]
    assert not missing, f"earlier verdicts missing: {missing}"
    # Follow-ups on a verdict are exempt from the cooldowns, so one account can fire three
    # summons within a second or two (a normal summon would hit the 20 s user cooldown).
    # Window decisions first (each copies the DB), so the three posts go out back to back.
    decisions = {name: window_decision(db, long_ctx[name].id) for name, _ in targets}
    sent = []
    for name, key in targets:
        ctx = long_ctx[name]
        q = drv.summon(
            ctx.id,
            "what was the single strongest point for the winner? one line",
            reply_to=state[key],
            exempt=True,
        )
        ctx.add(kind="summon", id=int(q["id"]), ts=ts(q["timestamp"]), content=q["content"])
        sent.append((ctx, q, decisions[name]))
    spread = ts(sent[-1][1]["timestamp"]) - ts(sent[0][1]["timestamp"])
    results = [(ctx, collect(drv, ctx, q, d)) for ctx, q, d in sent]
    failures = []
    for ctx, a in results:
        own = matches(GROUNDING[ctx.name], a.r.content)
        foreign = [n for n, p in GROUNDING.items() if n != ctx.name and matches(p, a.r.content)]
        # Exactly one Arbiter reply in this context after the summon, and it answers our summon.
        bot_msgs = [
            m for m in drv.after(ctx.id, int(a.q["id"])) if int(m["author"]["id"]) == drv.bot_id
        ]
        refs = [(m.get("message_reference") or {}).get("message_id") for m in bot_msgs]
        report(
            record,
            f"g-rapid-{ctx.name}",
            ctx,
            a,
            spread_s=round(spread, 2),
            grounded=own,
            foreign_topics=foreign,
            bot_replies_here=len(bot_msgs),
        )
        assert_clean(a.r)
        assert_short(a.r)
        if a.r.content.startswith("⏳") or not own or foreign or refs != [a.q["id"]]:
            failures.append((ctx.name, a.r.content, foreign, refs))
    assert spread < 5.0, f"summons were {spread:.1f}s apart"
    assert not failures, failures


def test_z_summary(drv, record) -> None:
    record("long-summary", summons=drv.summons)
