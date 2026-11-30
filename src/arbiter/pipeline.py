"""The AI pipeline (SPEC §4): candidate window -> selector -> arbiter -> filter.

Everything here is Discord-free and testable with fake LLMs.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, ValidationError, field_validator

from arbiter import messages as msg
from arbiter import prompts, telemetry
from arbiter.aliases import AliasFeedback, AliasStore, normalize, parse_alias_feedback
from arbiter.db import Database, StoredMessage, VerdictRecord, message_set_key
from arbiter.llm import CallInfo, ChatModel, LLMError, http_status
from arbiter.output import LIMITS_BY_KIND, extract_urls, filter_output

log = logging.getLogger(__name__)

CLARIFY_TTL_SECONDS = 300
CLARIFY_MAX_PENDING = 1000  # hard bound on open clarifying questions (oldest dropped first)
# Model budgets. Our output filter enforces the visible length (≤600 chars), so these only need
# to be generous enough that reasoning tokens / a JSON header never truncate an answer.
ARBITER_MAX_TOKENS = 1200
SUMMARY_MAX_TOKENS = 1600
ALIAS_HEADER_TOKENS = 300
SELECTOR_MAX_TOKENS = 4000
RECALL_PLANNER_MAX_TOKENS = 800
RETRY_BUDGET_FACTOR = 2
LOW_CONFIDENCE = 0.5
CLARIFY_DEFAULT = msg.CLARIFY_DEFAULT
ALREADY_RULED = msg.ALREADY_RULED


# ---------------------------------------------------------------------------
# Config, requests, results
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class PipelineConfig:
    window_hours: float = 24
    max_context_tokens: int = 30000
    selector_skip_messages: int = 100
    selector_skip_tokens: int = 10000
    verdict_cache_minutes: float = 10
    recall_max_tokens: int = 15000
    tz: ZoneInfo = field(default_factory=lambda: ZoneInfo("UTC"))
    summary_gap_minutes: float = 45
    summary_min_messages: int = 30
    # Partial edits start this long after the first visible reply token, then at most every
    # interval (SPEC §3.4); the progress editor additionally spaces Discord edits.
    stream_after_seconds: float = 1.0
    stream_interval_seconds: float = 1.5


Mode = Literal["ask", "tldr", "summary", "recall"]


@dataclass(slots=True)
class SummonRequest:
    guild_id: int
    channel_id: int
    user_id: int
    user_name: str
    text: str
    mode: Mode = "ask"
    topic: str | None = None
    reply_to_id: int | None = None
    reply_to_bot_message_id: int | None = None
    clarified: bool = False


@dataclass(slots=True)
class PipelineResult:
    text: str
    kind: str  # verdict | answer | clarify | cached | error | info
    verdict_id: int | None = None
    selected_ids: list[int] = field(default_factory=list)
    selector_skipped: bool | None = None


class Progress(Protocol):
    async def status(self, text: str) -> None: ...

    async def partial(self, text: str) -> None: ...


class NullProgress:
    async def status(self, text: str) -> None:  # pragma: no cover - trivial
        return None

    async def partial(self, text: str) -> None:  # pragma: no cover - trivial
        return None


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------
def should_skip_selector(n_messages: int, n_tokens: int, cfg: PipelineConfig) -> bool:
    """SPEC §4.2: skip call 1 only when the window is small by messages AND by tokens.

    The selector runs as soon as EITHER limit is exceeded: more than ``selector_skip_messages``
    (100) messages OR more than ``selector_skip_tokens`` (10k) tokens. A window within both
    limits is sent whole to the arbiter."""
    return n_messages <= cfg.selector_skip_messages and n_tokens <= cfg.selector_skip_tokens


_TLDR_WORDS = re.compile(r"(?i)(?<![\w;])(?:tl;?dr)(?![\w;])")
_SUMMARY_WORDS = re.compile(r"(?i)\b(?:summari[sz]e[sd]?|summary|recap)\b")


def keyword_intent(text: str) -> Literal["tldr", "summary"] | None:
    """Cheap local intent check on the summon text (no AI): "tldr"/"tl;dr" -> tldr,
    "summarize"/"summarise"/"summary"/"recap" -> summary. tldr wins if both appear."""
    if _TLDR_WORDS.search(text):
        return "tldr"
    if _SUMMARY_WORDS.search(text):
        return "summary"
    return None


# Arbiter header kinds that pick tighter/other output caps in auto mode.
HEADER_LIMIT_KINDS = ("tldr", "summary")


def latest_bursts(
    window: Sequence[StoredMessage], *, gap_seconds: float, min_messages: int
) -> list[StoredMessage]:
    """Chronological ``window`` -> its most recent conversation burst(s): newest messages back
    to the first gap > ``gap_seconds`` once at least ``min_messages`` are collected."""
    msgs = list(window)
    if not msgs:
        return []
    start = len(msgs) - 1
    while start > 0:
        gap = msgs[start].created_at - msgs[start - 1].created_at
        if gap > gap_seconds and len(msgs) - start >= min_messages:
            break
        start -= 1
    return msgs[start:]


def message_tokens(m: StoredMessage) -> int:
    return prompts.estimate_tokens(m.content) + 6


def trim_to_budget(newest_first: Sequence[StoredMessage], budget: int) -> list[StoredMessage]:
    """Keep newest messages until the token budget is used; return chronological order."""
    out: list[StoredMessage] = []
    used = 0
    for m in newest_first:
        t = message_tokens(m)
        if out and used + t > budget:
            break
        out.append(m)
        used += t
    out.reverse()
    return out


# Cache-friendly windows (prompt prefix reuse between summons): the window start only moves in
# coarse steps, so the oldest messages — and with them every short id, which counts from the
# window start — stay the same between summons a few minutes apart.
WINDOW_STEP_SECONDS = 1800  # the time cutoff is snapped up to a 30-minute boundary
BUDGET_STEP_SECONDS = 300  # a token-budget cut is snapped up to a 5-minute boundary …
BUDGET_STEP_MIN_KEEP = 0.75  # … unless that would drop more than a quarter of the budget


def window_since(now: float, hours: float, step: float = WINDOW_STEP_SECONDS) -> float:
    """Start of the candidate window: ``hours`` back, snapped UP to a ``step`` boundary (the
    window is never longer than ``hours``)."""
    return math.ceil((now - hours * 3600) / step) * step


def trim_to_budget_stable(
    newest_first: Sequence[StoredMessage],
    budget: int,
    *,
    step: float = BUDGET_STEP_SECONDS,
    min_keep: float = BUDGET_STEP_MIN_KEEP,
) -> list[StoredMessage]:
    """:func:`trim_to_budget`, but when the budget cuts the window its start is moved up to the
    next ``step`` boundary, so it doesn't creep forward with every new message. Always a
    suffix of the exact trim (never over budget); falls back to the exact trim when the
    snapped window would keep less than ``min_keep`` of its tokens."""
    kept = trim_to_budget(newest_first, budget)
    if not kept or len(kept) == len(newest_first):
        return kept
    cut = math.ceil(kept[0].created_at / step) * step
    start = next((i for i, m in enumerate(kept) if m.created_at >= cut), None)
    if not start:  # None: nothing after the boundary; 0: already on it
        return kept
    stable = kept[start:]
    total = sum(message_tokens(m) for m in kept)
    if sum(message_tokens(m) for m in stable) < min_keep * total:
        return kept
    return stable


class EditThrottle:
    """Stream edits only once generation has run ``first_after`` s, then at most every
    ``interval`` s (SPEC §3.4)."""

    def __init__(self, start: float, first_after: float = 2.0, interval: float = 1.5) -> None:
        self.start = start
        self.first_after = first_after
        self.interval = interval
        self.last: float | None = None
        self.edits = 0

    def ready(self, now: float) -> bool:
        if now - self.start < self.first_after:
            return False
        if self.last is not None and now - self.last < self.interval:
            return False
        self.last = now
        self.edits += 1
        return True


class SelectorOutput(BaseModel):
    intent: Literal["verdict", "question", "tldr", "summary", "recall", "unclear"]
    topic: str = ""
    confidence: float = 0.5
    message_ids: list[str] = Field(default_factory=list, max_length=5000)
    aliases: AliasFeedback = Field(default_factory=AliasFeedback)

    @field_validator("aliases", mode="before")
    @classmethod
    def _aliases(cls, v: Any) -> AliasFeedback:
        # Alias slips must never cost us the intent or message ids.
        return v if isinstance(v, AliasFeedback) else parse_alias_feedback(v)

    @field_validator("topic", mode="before")
    @classmethod
    def _topic(cls, v: Any) -> str:
        return str(v or "")[:200]

    @field_validator("confidence", mode="before")
    @classmethod
    def _conf(cls, v: Any) -> float:
        try:
            f = float(v)
        except (TypeError, ValueError):
            return 0.0
        return min(1.0, max(0.0, f))

    @field_validator("message_ids", mode="before")
    @classmethod
    def _ids(cls, v: Any) -> list[str]:
        if not isinstance(v, list):
            raise ValueError("message_ids must be a list")
        return [str(x).strip().lstrip("#") for x in v if isinstance(x, str | int)]


class SelectorError(ValueError):
    """Unusable selector output. ``reason`` is a short, content-free description for logs."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


_FENCE_ANY = re.compile(r"```(?:json|JSON)?")


def extract_json_object(raw: str) -> dict[str, Any]:
    """Parse the first JSON object in a model response. Tolerates code fences anywhere,
    chatter before it and trailing text after it (raw_decode from each '{' in turn)."""
    s = _FENCE_ANY.sub("", raw).strip()
    if not s:
        raise SelectorError("parse: empty response")
    pos = s.find("{")
    if pos < 0:
        raise SelectorError("parse: no JSON object in response")
    last: json.JSONDecodeError | None = None
    for _ in range(8):  # a few candidates only; never quadratic on big outputs
        try:
            obj, _end = _DECODER.raw_decode(s, pos)
        except json.JSONDecodeError as exc:
            last = exc
            pos = s.find("{", pos + 1)
            if pos < 0:
                break
            continue
        if isinstance(obj, dict):
            return obj
        pos = s.find("{", pos + 1)
        if pos < 0:
            break
    detail = f"{last.msg} at char {last.pos}" if last else "no object"
    raise SelectorError(f"parse: invalid JSON ({detail})")


def _validation_reason(exc: ValidationError) -> str:
    parts = [
        f"{'.'.join(str(x) for x in e.get('loc', ())) or '<root>'}: {e.get('type')}"
        for e in exc.errors()[:5]
    ]
    return "validation: " + "; ".join(parts)


def parse_selector_output(raw: str) -> SelectorOutput:
    try:
        return SelectorOutput.model_validate(extract_json_object(raw))
    except ValidationError as exc:
        raise SelectorError(_validation_reason(exc)) from exc


def failure_reason(exc: BaseException) -> str:
    """Short reason for a failed model call or unusable output; never contains chat text."""
    if isinstance(exc, SelectorError):
        return exc.reason
    if isinstance(exc, LLMError):
        status = http_status(exc)
        cause = exc.__cause__
        if status is not None:
            return f"HTTP {status}"
        if cause is not None and "Timeout" in type(cause).__name__:
            return "timeout"
        return f"llm: {type(cause).__name__ if cause else exc.user_message}"
    return type(exc).__name__


MAX_SELECTED_IDS = 5000
_ID_RANGE = re.compile(r"^#?\s*(\d{1,7})\s*(?:-|–|—|\.\.)\s*#?\s*(\d{1,7})$")


def validate_ids(ids: Iterable[Any], short_to_id: Mapping[str, int]) -> list[int]:
    """Map short ids back to message ids; ids not in the candidate set are dropped.

    An inclusive range "a-b" (selector output) expands to every candidate id in it. Ranges
    are clamped to the candidate set's numeric ids, and the whole expansion is capped at
    ``MAX_SELECTED_IDS``."""
    out: list[int] = []
    seen: set[int] = set()
    numeric = [int(k) for k in short_to_id if k.isdigit()]
    lo, hi = min(numeric, default=0), max(numeric, default=-1)

    def add(sid: str) -> None:
        real = short_to_id.get(sid)
        if real is not None and real not in seen:
            seen.add(real)
            out.append(real)

    for raw in ids:
        if len(out) >= MAX_SELECTED_IDS:
            break
        sid = str(raw).strip().lstrip("#").strip()
        m = _ID_RANGE.match(sid)
        if m is None:
            add(sid)
            continue
        a, b = sorted((int(m.group(1)), int(m.group(2))))
        for n in range(max(a, lo), min(b, hi) + 1):
            if len(out) >= MAX_SELECTED_IDS:
                break
            add(str(n))
    return out


def trailer_id_list(raw: Any) -> list[str]:
    """The model's trailer ``ids`` as a list of id strings: a list (its str/int items), or a
    single id / range ("3", 3, "3-7"); anything else (float, bool, object) is ignored."""
    if isinstance(raw, list):
        return [str(i) for i in raw if isinstance(i, str | int) and not isinstance(i, bool)]
    if isinstance(raw, str | int) and not isinstance(raw, bool):
        return [str(raw)]
    return []


_FENCE_OPEN = re.compile(r"^```(?:json)?[ \t]*\n?")
_DECODER = json.JSONDecoder()


def _strip_fence(s: str) -> str:
    return _FENCE_OPEN.sub("", s, count=1) if s.startswith("```") else s


def _drop_jsonish_prefix(text: str) -> str:
    """Last resort for a broken header: drop leading lines that look like JSON/fences."""
    lines = text.strip().split("\n")
    while lines and (not lines[0].strip() or lines[0].strip()[0] in '{}"[]`'):
        lines.pop(0)
    return "\n".join(lines).strip()


def parse_header(text: str) -> tuple[dict[str, Any] | None, str]:
    """Split the arbiter's leading JSON header (one line or pretty-printed over several,
    optionally fenced) from the reply body. A header is never returned as body text."""
    s = _strip_fence(text.lstrip())
    if not s.startswith("{"):
        return None, text.strip()
    try:
        header, end = _DECODER.raw_decode(s)
    except json.JSONDecodeError:
        return None, _drop_jsonish_prefix(s)
    rest = re.sub(r"^\s*```[ \t]*", "", s[end:])
    if not isinstance(header, dict):
        return None, rest.strip()
    return header, rest.strip()


TRAILER_KEYS = frozenset({"ids", "aliases"})
# Start of a trailer object anywhere in the text (also pretty-printed: "{\n  \"ids\"").
_TRAILER_OPEN = re.compile(r'\{\s*"(?:ids|aliases)"')
_FENCE_LINE = re.compile(r"^[ \t]*```(?:json|JSON)?[ \t]*$")
_PARTIAL_OPENERS = ('{"ids"', '{"aliases"')


def _line_bounds(text: str, start: int, end: int) -> tuple[int, int, bool]:
    """Widen [start, end) to whole lines when the object stands on lines of its own
    (third value: whether it does)."""
    ls = text.rfind("\n", 0, start) + 1
    le = text.find("\n", end)
    le = len(text) if le < 0 else le
    if text[ls:start].strip() or text[end:le].strip():
        return start, end, False  # shares a line with reply text: cut only the object
    return ls, min(le + 1, len(text)), True


def _is_opening_fence(text: str, line_start: int) -> bool:
    """The line ending just before ``line_start`` is a fence that OPENS a block (an odd
    number of fence lines up to and including it)."""
    prev_end = line_start - 1
    if prev_end < 0:
        return False
    prev_start = text.rfind("\n", 0, prev_end) + 1
    if not _FENCE_LINE.match(text[prev_start:prev_end]):
        return False
    fences = sum(1 for ln in text[:prev_end].split("\n") if _FENCE_LINE.match(ln))
    return fences % 2 == 1


def _split_trailer(body: str) -> tuple[dict[str, Any] | None, str, bool]:
    """(trailer, body without it, a dangling/cut-off trailer was dropped).

    Every ``{"ids"…`` / ``{"aliases"…`` object is removed wherever it sits (own line, end of
    a line, mid-body) and its ids/aliases are collected; an undecodable one (cut off by
    max_tokens) is dropped with everything after it. A fence is removed only when it opened
    the trailer (and its closing fence right after it).

    ``aliases`` count only from the LAST trailer object (and not at all when a cut-off one
    follows it): an object earlier in the body may be the model quoting a chat message that
    forged one, and alias feedback writes to the database."""
    trailer: dict[str, Any] = {}
    last_aliases: Any = None
    out: list[str] = []
    pos = 0
    dangling = False
    while True:
        m = _TRAILER_OPEN.search(body, pos)
        if m is None:
            out.append(body[pos:])
            break
        start = m.start()
        try:
            obj, end = _DECODER.raw_decode(body, start)
        except json.JSONDecodeError:
            obj, end = None, -1
        if not isinstance(obj, dict):
            cut = start
            ls = body.rfind("\n", 0, start) + 1
            if not body[ls:start].strip() and _is_opening_fence(body, ls):
                cut = body.rfind("\n", 0, ls - 1) + 1
            out.append(body[pos:cut])
            dangling = True
            break
        if "ids" in obj:
            trailer["ids"] = obj["ids"]
        last_aliases = obj.get("aliases")
        cut_start, cut_end, own_line = _line_bounds(body, start, end)
        if own_line and _is_opening_fence(body, cut_start):
            fence_start = body.rfind("\n", 0, cut_start - 1) + 1
            nl = body.find("\n", cut_end)
            closing = body[cut_end : len(body) if nl < 0 else nl]
            cut_start = fence_start  # the fence opened the trailer
            if _FENCE_LINE.match(closing):
                cut_end = len(body) if nl < 0 else nl + 1
        out.append(body[pos:cut_start])
        pos = cut_end
    if last_aliases is not None and not dangling:
        trailer["aliases"] = last_aliases
    text = "".join(out)
    # Cutting one object out can join the text around it into another ('{{"ids":1}"ids":2}'):
    # such an assembled object is never a real trailer, but it mustn't reach the channel.
    while _TRAILER_OPEN.search(text):
        _, text, cut_off = _split_trailer(text)
        dangling = dangling or cut_off
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return (trailer or None), text, dangling


def split_trailer(body: str) -> tuple[dict[str, Any] | None, str]:
    """Split the arbiter's trailing JSON (``{"ids":[…],"aliases":{…}}``; own line, end of a
    line, fenced or pretty-printed) from the reply body. Trailer objects anywhere in the body
    are cut out and a cut-off one is dropped, so none ever reaches the channel."""
    trailer, text, _ = _split_trailer(body)
    return trailer, text


def visible_partial(body: str) -> str:
    """Body text safe to show while streaming: no trailer (complete or still arriving)."""
    text = split_trailer(body)[1]
    # An object that may become a trailer: the text after the last "{" is (a prefix of)
    # '{"ids"' / '{"aliases"'.
    last = text.rfind("{")
    if last >= 0:
        tail = re.sub(r"\s+", "", text[last:])
        if any(o.startswith(tail) or tail.startswith(o) for o in _PARTIAL_OPENERS):
            text = text[:last]
    # A pretty-printed or fenced block whose closing "}" hasn't arrived yet.
    lines = text.split("\n")
    for idx in range(len(lines) - 1, -1, -1):
        stripped = lines[idx].strip()
        if stripped == "{" or stripped.startswith("`"):  # "`" may be a fence still arriving
            if not any(ln.strip().startswith("}") for ln in lines[idx + 1 :]):
                text = "\n".join(lines[:idx])
            break
    return text.rstrip()


def merge_trailer(
    header: dict[str, Any] | None, trailer: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Header fields first; ids/aliases from the trailer (new format) win over the same
    fields in the header (old single-header format, still accepted)."""
    if not trailer:
        return header
    merged = dict(header or {})
    merged.update({k: v for k, v in trailer.items() if k in TRAILER_KEYS})
    return merged


def header_state(buf: str) -> str:
    """'pending' while the stream may still be inside a leading JSON header, 'complete' once
    the header object has fully arrived, 'none' if the reply has no header."""
    s = buf.lstrip()
    if not s:
        return "pending"
    if s.startswith("`"):
        if len(s) < 8 and "\n" not in s:
            return "pending"
        s = _strip_fence(s)
        if not s:
            return "pending"
    if not s.startswith("{"):
        return "none"
    try:
        _DECODER.raw_decode(s)
    except json.JSONDecodeError:
        return "pending"
    return "complete"


_SENTENCE_END = re.compile(r"[.!?…](?:[\"'”’)\]]*)(?=\s|$)")


def trim_to_sentence(text: str) -> str:
    """Cut a length-truncated reply back to its last complete sentence (never post a
    fragment). Without any sentence end, mark the cut with an ellipsis instead."""
    t = text.rstrip()
    if not t:
        return t
    ends = list(_SENTENCE_END.finditer(t))
    if ends:
        return t[: ends[-1].end()].rstrip()
    return t.rstrip(" ,;:—–-") + "…"


def clarify_question(text: str) -> str:
    """A clarify reply is ONE line that is just the question (SPEC §4.5): keep everything up
    to and including the first '?', or fall back to the fixed question."""
    t = " ".join(text.split())
    q = t.find("?")
    if q < 0:
        return CLARIFY_DEFAULT
    question = t[: q + 1].strip()
    question = re.sub(r"^(?:🤔\ufe0f?\s*)+", "", question).strip()
    if len(question) < 3 or len(question) > 190:
        return CLARIFY_DEFAULT
    return f"🤔 {question}"


def mark_already_ruled(text: str) -> str:
    lines = text.split("\n")
    if ALREADY_RULED.strip() not in lines[0]:
        lines[0] = lines[0].rstrip() + ALREADY_RULED
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Clarify flow (SPEC §4.5)
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class PendingClarify:
    channel_id: int
    user_id: int
    bot_message_id: int
    original_text: str
    expires_at: float


class ClarifyRegistry:
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._pending: dict[int, PendingClarify] = {}

    def register(self, channel_id: int, user_id: int, bot_message_id: int, text: str) -> None:
        self._gc()
        while len(self._pending) >= CLARIFY_MAX_PENDING:
            self._pending.pop(next(iter(self._pending)))  # insertion order: oldest first
        self._pending[bot_message_id] = PendingClarify(
            channel_id, user_id, bot_message_id, text, self.clock() + CLARIFY_TTL_SECONDS
        )

    def __len__(self) -> int:
        return len(self._pending)

    def peek(self, channel_id: int, user_id: int, reply_to_id: int | None) -> PendingClarify | None:
        if reply_to_id is None:
            return None
        p = self._pending.get(reply_to_id)
        if p is None or p.channel_id != channel_id or p.user_id != user_id:
            return None
        if self.clock() > p.expires_at:
            self._pending.pop(reply_to_id, None)
            return None
        return p

    def consume(
        self, channel_id: int, user_id: int, reply_to_id: int | None
    ) -> PendingClarify | None:
        p = self.peek(channel_id, user_id, reply_to_id)
        if p is not None:
            self._pending.pop(p.bot_message_id, None)
        return p

    def _gc(self) -> None:
        now = self.clock()
        for k in [k for k, v in self._pending.items() if v.expires_at < now]:
            del self._pending[k]


class KeyedLocks:
    """One asyncio.Lock per key, dropped again when nobody holds or waits for it: a plain
    ``defaultdict(asyncio.Lock)`` keeps one lock per channel ever summoned in, forever."""

    def __init__(self) -> None:
        self._locks: dict[int, tuple[asyncio.Lock, int]] = {}

    def __len__(self) -> int:
        return len(self._locks)

    @contextlib.asynccontextmanager
    async def hold(self, key: int) -> AsyncIterator[None]:
        lock, users = self._locks.get(key, (None, 0))
        if lock is None:
            lock = asyncio.Lock()
        self._locks[key] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            lock_now, users_now = self._locks[key]
            if users_now <= 1:
                del self._locks[key]
            else:
                self._locks[key] = (lock_now, users_now - 1)


def continue_clarified(original: str, reply: str) -> str:
    original = original.strip()
    return f"{original} — clarification: {reply.strip()}" if original else reply.strip()


# ---------------------------------------------------------------------------
# Recall (SPEC §4.6)
# ---------------------------------------------------------------------------
class RecallPlan(BaseModel):
    keywords: list[str] = Field(default_factory=list)
    phrases: list[str] = Field(default_factory=list)
    date_from: str | None = None
    date_to: str | None = None
    authors: list[str] = Field(default_factory=list)

    @field_validator("keywords", "phrases", "authors", mode="before")
    @classmethod
    def _strs(cls, v: Any) -> list[str]:
        if v is None:
            return []
        if not isinstance(v, list):
            raise ValueError("expected a list")
        return [str(x)[:60] for x in v if isinstance(x, str | int) and str(x).strip()][:16]

    @field_validator("date_from", "date_to", mode="before")
    @classmethod
    def _date(cls, v: Any) -> str | None:
        if v in (None, "", "null"):
            return None
        try:
            datetime.strptime(str(v)[:10], "%Y-%m-%d")
        except ValueError:
            return None
        return str(v)[:10]


_FTS_STRIP = re.compile(r"[^\w\s'\-]", re.UNICODE)
_QUERY_STOP = frozenset(
    """a an the and or but of in on at to for with about from by is are was were be been did do
    does what who whom when where why how which that this these those we us our you your they
    them their he she it his her its i me my first last time ever argue argued argument
    mention mentioned talk talked say said discuss discussed happen happened someone anyone
    somebody anybody everyone people suggest suggested""".split()
)

_RECALL_FIRST = re.compile(
    r"(?i)\b(?:when\s+(?:did|was|were)\b.{0,40}?\bfirst|who\s+(?:first|was\s+the\s+first)"
    r"|first\s+(?:time|mention(?:ed)?|brought\s+up|said|suggested))\b"
)
_RECALL_LAST = re.compile(
    r"(?i)\b(?:when\s+was\s+the\s+last\s+time|last\s+time\s+(?:we|someone|anyone|\w+)\b"
    r"|did\s+(?:anyone|anybody|someone|we|\w+)\s+ever|(?:has|have)\s+(?:anyone|anybody|we)\s+"
    r"ever|ever\s+(?:said|mentioned|talked|argued))"
)


_REJUDGE = re.compile(
    r"(?i)\b(?:re-?judge|re-?rule|rule\s+again|judge\s+(?:it|this|that)?\s*again|reconsider"
    r"|re-?evaluate|who\s+(?:won|wins|is\s+right|was\s+right)|are\s+you\s+sure"
    r"|(?:that's|thats|that\s+is)\s+wrong|change\s+(?:your|the)\s+(?:verdict|ruling|mind))"
)


def rejudge_hint(text: str) -> bool:
    """Does a follow-up on a verdict ask for a new ruling (vs. a question about it)?"""
    return bool(_REJUDGE.search(text))


def recall_hint(text: str) -> Literal["first", "last"] | None:
    """Cheap local hint (no AI) that a question is about the channel's past: "first" for
    when-did-someone-first / who-first questions, "last" for last-time / did-anyone-ever."""
    if _RECALL_FIRST.search(text):
        return "first"
    if _RECALL_LAST.search(text):
        return "last"
    return None


def fts_term(term: str, *, prefix: bool) -> str | None:
    t = _FTS_STRIP.sub(" ", term).strip()
    t = re.sub(r"\s+", " ", t)
    if not t or len(t) < 2:
        return None
    quoted = '"' + t.replace('"', '""') + '"'
    return quoted + ("*" if prefix and " " not in t else "")


def build_fts_query(keywords: Iterable[str], phrases: Iterable[str] = ()) -> str | None:
    """Build a safe FTS5 MATCH expression: quoted terms OR-ed together (no user operators)."""
    terms: list[str] = []
    for k in keywords:
        q = fts_term(k, prefix=True)
        if q and q not in terms:
            terms.append(q)
    for p in phrases:
        q = fts_term(p, prefix=False)
        if q and q not in terms:
            terms.append(q)
    return " OR ".join(terms[:24]) or None


def fallback_keywords(query: str) -> list[str]:
    words = re.findall(r"[\w'\-]{3,}", query.lower())
    return [w for w in words if w not in _QUERY_STOP and not w.isdigit()][:8]


def keyword_hits(content: str, keywords: Iterable[str]) -> int:
    words = re.findall(r"[\w'\-]+", content.casefold())
    return sum(1 for k in keywords if any(w.startswith(k.casefold()) for w in words))


def resolve_people(
    names: Iterable[str],
    members: Mapping[int, tuple[str, str]],
    aliases: Mapping[int, Iterable[str]],
) -> set[int]:
    wanted = {normalize(n) for n in names if n}
    out: set[int] = set()
    for uid, (username, display) in members.items():
        cands = {normalize(username), normalize(display)} | {
            normalize(a) for a in aliases.get(uid, [])
        }
        if wanted & cands:
            out.add(uid)
    return out


def expand_aliases(
    keywords: Iterable[str],
    members: Mapping[int, tuple[str, str]],
    aliases: Mapping[int, Iterable[str]],
) -> list[str]:
    """If a keyword is someone's name or alias, also search their other names."""
    out = list(dict.fromkeys(keywords))
    norm_kw = {normalize(k) for k in out}
    for uid, (username, display) in members.items():
        names = [display, username, *aliases.get(uid, [])]
        if norm_kw & {normalize(n) for n in names if n}:
            for n in names:
                if n and n not in out:
                    out.append(n)
    return out


def format_import_count(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M".replace(".0M", "M")
    if n >= 10_000:
        return f"{n // 1000}k"
    if n >= 1000:
        return f"{n / 1000:.1f}k".replace(".0k", "k")
    return str(n)


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------
HeaderHook = Callable[[dict[str, Any]], Awaitable[str | None]]


class Pipeline:
    def __init__(
        self,
        db: Database,
        cfg: PipelineConfig,
        *,
        selector: ChatModel,
        arbiter: ChatModel,
        aliases: AliasStore | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.db = db
        self.cfg = cfg
        self.selector = selector
        self.arbiter = arbiter
        self.aliases = aliases or AliasStore(db)
        self.clock = clock
        self.monotonic = monotonic
        self.clarify = ClarifyRegistry(clock)
        self._appeal_locks = KeyedLocks()
        self._verdict_locks = KeyedLocks()

    # ----------------------------------------------------------------- shared helpers
    async def load_window(self, channel_id: int) -> list[StoredMessage]:
        since = window_since(self.clock(), self.cfg.window_hours)
        newest_first = await self.db.get_window(channel_id, since)
        return trim_to_budget_stable(newest_first, self.cfg.max_context_tokens)

    async def display_names(self, guild_id: int, msgs: Iterable[StoredMessage]) -> dict[int, str]:
        msgs = list(msgs)
        names = {m.author_id: m.author_name for m in msgs}
        members = await self.db.get_members(guild_id, names.keys())
        for uid, (username, display) in members.items():
            names[uid] = display or username or names.get(uid, "unknown")
        return names

    async def _generate(
        self,
        system: str,
        user: str,
        progress: Progress,
        *,
        limits_kind: str,
        allowed_urls: set[str],
        names: Mapping[int, str],
        on_header: HeaderHook | None = None,
        max_tokens: int = ARBITER_MAX_TOKENS,
        honour_header_kind: bool = False,
        internal_ids: Iterable[str] = (),
    ) -> tuple[dict[str, Any] | None, str, str | None]:
        """Stream the arbiter. Returns (header, filtered body, early_result_from_hook).

        With ``honour_header_kind`` (auto mode), a header kind of tldr/summary switches the
        output caps to that kind's limits (SPEC §3.3). An empty or length-truncated reply is
        retried once with reasoning off and twice the budget; a reply that is still cut off
        is trimmed back to its last complete sentence."""
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        internal_ids = set(internal_ids)
        base_limits = LIMITS_BY_KIND.get(limits_kind, LIMITS_BY_KIND["answer"])

        def effective(h: dict[str, Any] | None) -> str:
            hk = (h or {}).get("kind")
            if hk == "clarify":
                return "clarify"
            if honour_header_kind and hk in HEADER_LIMIT_KINDS:
                return str(hk)
            return limits_kind

        def finish(body: str, h: dict[str, Any] | None) -> str:
            return filter_output(
                body,
                LIMITS_BY_KIND.get(effective(h), base_limits),
                allowed_urls=allowed_urls,
                names=names,
                internal_ids=internal_ids,
                final=True,
            )

        async def attempt(
            budget: int, reasoning_off: bool
        ) -> tuple[dict[str, Any] | None, str, str | None, CallInfo, bool]:
            info = CallInfo()
            throttle: EditThrottle | None = None  # starts with the first visible body token
            buf = ""
            header: dict[str, Any] | None = None
            header_done = False
            limits = base_limits
            gen = self.arbiter.stream(
                messages, max_tokens=budget, reasoning_off=reasoning_off, info=info
            )
            try:
                async for chunk in gen:
                    buf += chunk
                    if not header_done:
                        state = header_state(buf)
                        if state == "pending":
                            continue
                        header_done = True
                        header = parse_header(buf)[0] if state == "complete" else None
                        limits = LIMITS_BY_KIND.get(effective(header), limits)
                        if header is not None and on_header is not None:
                            early = await on_header(header)
                            if early is not None:
                                return header, "", early, info, False
                    now = self.monotonic()
                    if throttle is None:
                        if not visible_partial(parse_header(buf)[1]):
                            continue
                        throttle = EditThrottle(
                            now, self.cfg.stream_after_seconds, self.cfg.stream_interval_seconds
                        )
                    if throttle.ready(now):
                        body = visible_partial(parse_header(buf)[1])
                        partial = filter_output(
                            body,
                            limits,
                            allowed_urls=allowed_urls,
                            names=names,
                            internal_ids=internal_ids,
                            final=True,
                        )
                        if partial:
                            await progress.partial(partial + " ▌")
            finally:
                aclose = getattr(gen, "aclose", None)
                if aclose is not None:
                    await aclose()
            header, body = parse_header(buf)
            trailer, body, dangling = _split_trailer(body)
            header = merge_trailer(header, trailer)
            if header is not None and not header_done and on_header is not None:
                early = await on_header(header)  # header incl. trailer aliases, if any
                if early is not None:
                    return header, "", early, info, dangling
            return header, body, None, info, dangling

        header, body, early, info, dangling = await attempt(max_tokens, False)
        if early is not None:
            return header, "", early
        if info.truncated and dangling and finish(body, header):
            # Cut off inside the trailer: the reply itself is complete; only ids/aliases
            # were lost. No retry, no sentence trimming.
            log.debug("arbiter reply cut off in its trailer; keeping the complete body")
            return header, finish(body, header), None
        if info.truncated or not finish(body, header):
            log.warning(
                "arbiter reply %s (reasoning_tokens=%s); retrying once with reasoning off",
                "truncated" if info.truncated else "empty",
                info.reasoning_tokens,
            )
            header, body, early, info, dangling = await attempt(
                max_tokens * RETRY_BUDGET_FACTOR, True
            )
            if early is not None:
                return header, "", early
        if info.truncated and not dangling:
            body = trim_to_sentence(body)
        return header, finish(body, header), None

    async def find_cached_verdict(
        self, channel_id: int, ids: Iterable[int]
    ) -> VerdictRecord | None:
        """Verdict for exactly this message set in this channel within the cache window."""
        ids = list(ids)
        if not ids:
            return None
        since = self.clock() - self.cfg.verdict_cache_minutes * 60
        return await self.db.cached_verdict(channel_id, message_set_key(ids), since)

    def latest_conversation(self, window: Sequence[StoredMessage]) -> list[StoredMessage]:
        """The current / most recent discussion for tldr & summary (SPEC §3.3): walk back from
        the newest message and stop at a quiet gap longer than ``summary_gap_minutes``, but
        always keep at least ``summary_min_messages`` (the window is already token-capped)."""
        return latest_bursts(
            window,
            gap_seconds=self.cfg.summary_gap_minutes * 60,
            min_messages=self.cfg.summary_min_messages,
        )

    # ----------------------------------------------------------------- recall routing
    async def should_recall(self, req: SummonRequest, window: Sequence[StoredMessage]) -> bool:
        """Skip path (no selector): route a question about the past to recall (SPEC §4.6)
        only when older history has a match the window can't answer from. Local FTS only.

        "first" questions go to recall when anything older matches (the first time may predate
        the window); "last time" / "ever" questions stay on the window when it has a match."""
        kind = recall_hint(req.text)
        if kind is None:
            return False
        kws = fallback_keywords(req.text)
        match = build_fts_query(kws)
        if not match:
            return False
        need = min(2, len(kws))
        w_start = window[0].created_at if window else self.clock()

        async def hits(**span: float) -> bool:
            found = await self.db.search_fts(req.channel_id, match, limit=10, **span)
            return any(keyword_hits(m.content, kws) >= need for m in found)

        if not await hits(end=w_start):
            return False
        return kind == "first" or not await hits(start=w_start)

    # ----------------------------------------------------------------- aliases
    async def alias_context(
        self, req: SummonRequest, window: Sequence[StoredMessage]
    ) -> tuple[dict[int, str], list[dict[str, str]]]:
        """User keys (u1, u2 …) for the summoner + window authors, and the candidate aliases
        the AI should confirm or reject (SPEC §3.7)."""
        user_ids = list(dict.fromkeys([req.user_id, *(m.author_id for m in window)]))
        user_keys = {uid: f"u{i}" for i, uid in enumerate(user_ids, start=1)}
        cands = await self.aliases.candidates_for(req.guild_id, user_ids)
        return user_keys, [
            {"alias": prompts.escape_name(r["alias"]), "user": user_keys[r["user_id"]]}
            for r in cands
            if r["user_id"] in user_keys
        ]

    async def apply_alias_feedback(
        self,
        req: SummonRequest,
        raw: Any,
        user_keys: Mapping[int, str],
        short_to_id: Mapping[str, int],
        window: Sequence[StoredMessage],
        names: Mapping[int, str],
    ) -> None:
        """Lenient: malformed feedback is dropped, and failures never break a summon."""
        try:
            fb = raw if isinstance(raw, AliasFeedback) else parse_alias_feedback(raw)
            if not (fb.confirm or fb.reject or fb.new or fb.abuse):
                return
            members = await self.db.get_members(req.guild_id, user_keys.keys())
            known: dict[int, list[str]] = {uid: [u, d] for uid, (u, d) in members.items()}
            for uid, n in names.items():
                known.setdefault(uid, []).append(n)
            stats = await self.aliases.apply_ai(
                req.guild_id,
                fb,
                allowed_users={v: k for k, v in user_keys.items()},
                allowed_messages=short_to_id,
                message_authors={m.id: m.author_id for m in window},
                known_names=known,
            )
            if any(stats.values()):
                log.debug("alias feedback applied: %s", stats)
        except Exception:  # alias bookkeeping must never break a summon
            log.exception("failed to apply alias feedback")

    # ----------------------------------------------------------------- selector
    async def run_selector(
        self,
        req: SummonRequest,
        window: Sequence[StoredMessage],
        rendered: prompts.RenderedWindow,
        names: Mapping[int, str],
        replied: StoredMessage | None,
        *,
        prev: VerdictRecord | None = None,
    ) -> tuple[SelectorOutput, list[int]]:
        user_keys, cand_aliases = await self.alias_context(req, window)
        confirmed = await self.aliases.injectable(req.guild_id, user_keys.keys())
        all_names = dict(names)
        all_names.setdefault(req.user_id, req.user_name)
        # Stable content first (the window changes least between summons), per-summon fields
        # last: lets providers with prompt caching reuse the long prefix.
        payload = {
            "candidates": rendered.lines,
            "nearby": [ln for ln in rendered.lines if ln.startswith("#")][-5:],
            "people": prompts.people_block(user_keys, all_names, confirmed),
            "candidate_aliases": cand_aliases,
            "replied_to": _replied_line(replied, rendered),
            "summon": {
                "by": prompts.escape_name(req.user_name),
                "text": prompts.escape_untrusted(req.text, 600),
                "command": req.mode,
                "topic": prompts.escape_untrusted(req.topic or "", 200) or None,
            },
        }
        if prev is not None:
            # Follow-up on a verdict whose messages are gone/unknown: describe the ruling so
            # the selector picks that same dispute, not just the most recent discussion.
            payload["previous_verdict"] = {
                "question": prompts.escape_untrusted(prev.question, 300),
                "winner": prompts.escape_name(prev.winner) if prev.winner else None,
                "verdict": prompts.escape_untrusted(prev.answer, 300),
            }
        messages = [
            {"role": "system", "content": prompts.SELECTOR_SYSTEM},
            {"role": "user", "content": prompts.data_block(payload)},
        ]
        out: SelectorOutput | None = None
        for attempt in (1, 2):
            info = CallInfo()
            try:
                raw = await self.selector.complete(
                    messages,
                    json_mode=True,
                    max_tokens=SELECTOR_MAX_TOKENS,
                    reasoning_off=attempt > 1,
                    info=info,
                )
                out = parse_selector_output(raw)
                break
            except (LLMError, SelectorError) as exc:
                reason = failure_reason(exc)
                if info.truncated:
                    reason += " (finish_reason=length)"
                log.warning("selector attempt %d/2 failed: %s", attempt, reason)
                if isinstance(exc, SelectorError):
                    # Shape only: the raw output quotes chat content (never logged).
                    log.debug("selector raw output: %d chars", len(raw))
                if attempt == 2:
                    raise
        assert out is not None  # noqa: S101 - loop either breaks with output or raises
        ids = validate_ids(out.message_ids, rendered.short_to_id)
        await self.apply_alias_feedback(
            req, out.aliases, user_keys, rendered.short_to_id, window, all_names
        )
        return out, ids

    # ----------------------------------------------------------------- main entry
    async def run(self, req: SummonRequest, progress: Progress) -> PipelineResult:
        ev = telemetry.current()
        ev.kind = {"tldr": "tldr", "summary": "summary", "recall": "recall"}.get(
            req.mode, "question"
        )
        try:
            if req.mode == "recall":
                ev.path = "direct"
                return await self.recall(req, progress, query=req.text)
            return await self._run(req, progress)
        except LLMError as exc:
            ev.error(exc.kind)
            return PipelineResult(exc.user_message, "error")

    async def _run(self, req: SummonRequest, progress: Progress) -> PipelineResult:
        ev = telemetry.current()
        watched = await self.db.get_watched(req.channel_id)
        verdicts_enabled = watched.verdicts_enabled if watched else True
        window = await self.load_window(req.channel_id)

        prev_verdict: VerdictRecord | None = None
        if req.reply_to_bot_message_id is not None:
            prev_verdict = await self.db.verdict_by_bot_message(
                req.channel_id, req.reply_to_bot_message_id
            )
        replied: StoredMessage | None = None
        if req.reply_to_id is not None:
            replied = await self.db.get_message(req.channel_id, req.reply_to_id)
        # The previous verdict's messages that still exist in this channel (deleted messages
        # are gone from the table; ids from other channels are dropped).
        prev_msgs: list[StoredMessage] = []
        if prev_verdict is not None:
            prev_msgs = await self.db.get_messages_by_ids(req.channel_id, prev_verdict.message_ids)

        # Follow-ups on a verdict and clarify continuations are new questions about a ruling:
        # they never get the "(already ruled)" cache (SPEC §4.4 cache is for re-asks only).
        no_cache = prev_verdict is not None or req.clarified
        # A follow-up that isn't asking for a re-judgement ("why?", "strongest point?") is
        # answered as a question: answer limits, no new verdict row.
        follow_up_question = (
            prev_verdict is not None and req.mode == "ask" and not rejudge_hint(req.text)
        )

        if not window and prev_verdict is None and req.mode in ("tldr", "summary"):
            hours = int(self.cfg.window_hours)
            ev.refuse("empty_window")
            return PipelineResult(msg.nothing_to_summarise(hours), "info")

        await progress.status(msg.reading(len(window)))
        names = await self.display_names(req.guild_id, window)
        names.setdefault(req.user_id, req.user_name)
        rendered = prompts.render_messages(window, names, self.cfg.tz)
        skip = should_skip_selector(len(window), rendered.tokens, self.cfg)
        ev.window_msgs, ev.window_tokens = len(window), rendered.tokens

        mode = "auto" if req.mode == "ask" else req.mode
        # Explicit "tldr"/"summarize" wording picks the mode (and so its caps) without AI;
        # in the skip path this is the only intent signal before the arbiter call.
        kw_mode = keyword_intent(req.text) if req.mode == "ask" else None
        # A tldr/summary without a topic covers ALL topics of the most recent conversation
        # (latest_conversation: back to a quiet gap, capped at MAX_CONTEXT_TOKENS), so the
        # selector, which picks one topic, is not needed (its alias duties move to the arbiter
        # header as in the skip path). With a topic, the selector narrows the full window.
        if (req.mode in ("tldr", "summary") or kw_mode is not None) and not req.topic:
            skip = True
        if skip and kw_mode is not None:
            mode = kw_mode
        selected: list[StoredMessage] = list(window)
        topic = req.topic
        if mode in ("tldr", "summary") and not req.topic:
            selected = self.latest_conversation(window)
        ev.path = "skip" if skip else "selector"
        if skip and mode == "auto" and await self.should_recall(req, window):
            return await self.recall(req, progress, query=req.text)
        # A re-judge of / follow-up on a verdict is about THAT dispute. The selector can't see
        # which verdict is being replied to (the bot's replies aren't stored) and would pick the
        # most recent discussion, so reuse the verdict's own messages (+ later replies to them).
        short_ids: dict[int, str] = dict(rendered.id_to_short)
        pinned = not skip and req.mode == "ask" and bool(prev_msgs)
        if pinned:
            assert prev_verdict is not None  # noqa: S101 - prev_msgs implies prev_verdict
            selected = continue_dispute(prev_msgs, window, after=prev_verdict.created_at)
            mode = "question" if follow_up_question else "verdict"
            ev.path = "rejudge"
            if mode == "verdict" and not verdicts_enabled:
                ev.refuse("verdicts_off")
                return PipelineResult(msg.VERDICTS_OFF, "info")
            # Messages older than the window: names, and short ids that don't clash with it.
            extra = [m for m in selected if m.id not in short_ids]
            for uid, n in (await self.display_names(req.guild_id, extra)).items():
                names.setdefault(uid, n)
            for i, m in enumerate(extra, start=len(window) + 1):
                short_ids[m.id] = str(i)
        if not skip and not pinned:
            t_sel = self.monotonic()
            try:
                sel, ids = await self.run_selector(
                    req, window, rendered, names, replied, prev=prev_verdict
                )
            except (LLMError, SelectorError) as exc:
                ev.selector_ms = round((self.monotonic() - t_sel) * 1000)
                log.warning(
                    "selector failed after retry (%s); falling back to recent window",
                    failure_reason(exc),
                )
                sel, ids = None, []
                selected = trim_to_budget(list(reversed(window)), self.cfg.selector_skip_tokens)
                if kw_mode is not None:
                    mode = kw_mode
                elif req.mode == "ask" and await self.should_recall(req, window):
                    return await self.recall(req, progress, query=req.text)
            else:
                ev.selector_ms = round((self.monotonic() - t_sel) * 1000)
            if sel is not None:
                topic = topic or sel.topic or None
                if ids:
                    idset = set(ids)
                    selected = [m for m in window if m.id in idset]
                else:
                    selected = trim_to_budget(list(reversed(window)), self.cfg.selector_skip_tokens)
                if req.mode == "ask":
                    unsure = sel.intent == "unclear" or sel.confidence < LOW_CONFIDENCE
                    if unsure and kw_mode is not None:
                        # The words said tldr/summary even if the selector wasn't sure.
                        sel.intent, unsure = kw_mode, False
                    if unsure and not req.clarified:
                        return PipelineResult(CLARIFY_DEFAULT, "clarify", selector_skipped=False)
                    if sel.intent == "recall":
                        return await self.recall(req, progress, query=req.text)
                    mode = {
                        "verdict": "verdict",
                        "question": "question",
                        "tldr": "tldr",
                        "summary": "summary",
                    }.get(sel.intent, "auto")
                    if mode in ("tldr", "summary") and not req.topic:
                        # every topic of the latest conversation, not just one
                        selected, topic = self.latest_conversation(window), None
                    if mode == "verdict" and not verdicts_enabled:
                        ev.refuse("verdicts_off")
                        return PipelineResult(msg.VERDICTS_OFF, "info")
                    if mode == "verdict" and not no_cache:
                        cached = await self.find_cached_verdict(
                            req.channel_id, [m.id for m in selected]
                        )
                        if cached is not None:
                            return PipelineResult(
                                mark_already_ruled(cached.answer),
                                "cached",
                                verdict_id=cached.id,
                                selected_ids=cached.message_ids,
                                selector_skipped=False,
                            )

        if follow_up_question and mode in ("auto", "verdict"):
            mode = "question"
        ev.kind = (
            "follow-up"
            if follow_up_question
            else {"auto": "question", "question": "question"}.get(mode, mode)
        )

        # Previous verdict (summon replying to an Arbiter verdict): include it + its messages.
        prev_payload = None
        if prev_verdict is not None:
            still_there = {m.id for m in prev_msgs}
            prev_payload = {
                "verdict": prompts.escape_untrusted(prev_verdict.answer, 600),
                "based_on": [
                    _snapshot_line(s, self.cfg.tz)
                    for s in prev_verdict.snapshot
                    if s["id"] in still_there
                ],
            }

        sel_rendered = prompts.render_messages(selected, names, self.cfg.tz, short_ids=short_ids)
        user_keys_names = {m.author_id: names.get(m.author_id, m.author_name) for m in selected}
        confirmed = await self.aliases.injectable(req.guild_id, user_keys_names.keys())
        # Stable content first (messages, people), per-summon fields last (prompt caching).
        payload: dict[str, Any] = {
            "messages": sel_rendered.lines,
            "span": sel_rendered.span or None,
            "people": prompts.people_block(
                {uid: prompts.escape_name(n) for uid, n in user_keys_names.items()},
                names,
                confirmed,
            ),
            "alias_review": None,  # skip path only (filled below); ahead of per-summon fields
            "previous_verdict": prev_payload,
            "replied_to": _replied_line(replied, rendered),
            "topic": prompts.escape_untrusted(topic or "", 200) or None,
            "summoner": prompts.escape_name(req.user_name),
            "request": prompts.escape_untrusted(req.text, 600) or "(no text: infer what is wanted)",
        }
        if not selected and prev_payload is None:
            payload["messages"] = []
            payload["note"] = f"No stored messages in the last {int(self.cfg.window_hours)} h."

        # Selector skipped: the arbiter carries the selector's alias duties in its header
        # (SPEC §3.7, no extra AI call).
        alias_keys: dict[int, str] = {}
        if not skip:
            del payload["alias_review"]
        else:
            alias_keys, cand_aliases = await self.alias_context(req, window)
            payload["alias_review"] = {
                "members": [
                    f"{k}: {prompts.escape_name(names.get(uid, 'unknown'))}"
                    for uid, k in alias_keys.items()
                ],
                "candidate_aliases": cand_aliases,
            }

        # Trailer ids are only used on the skip path (verdict basis); with the selector the
        # selection is the basis, so the model needn't spend output tokens on them.
        system = prompts.arbiter_system(mode, verdicts_enabled=verdicts_enabled, want_ids=skip)
        if skip:
            system += "\n\n" + prompts.ARBITER_ALIAS_DUTIES
        user = prompts.data_block(payload) + "\nReply now, following the OUTPUT FORMAT."
        allowed_urls = extract_urls(m.content for m in selected)
        if replied is not None:
            allowed_urls |= extract_urls([replied.content])
        limits_kind = {"tldr": "tldr", "summary": "summary", "question": "answer"}.get(
            mode, "verdict"
        )

        if not skip:
            # Skip path: "Reading N messages" was just posted and the reply streams within
            # moments, so a second status edit would only use up the edit rate limit.
            await progress.status(msg.DELIBERATING)

        cache_hit: dict[str, VerdictRecord] = {}

        # Cache key: the exact message set — the selected messages, or the whole window when
        # the selector was skipped (never the model-controlled header ids).
        cache_ids = [m.id for m in selected]

        async def on_header(header: dict[str, Any]) -> str | None:
            if header.get("kind") != "verdict" or not skip or not verdicts_enabled or no_cache:
                return None
            cached = await self.find_cached_verdict(req.channel_id, cache_ids)
            if cached is None:
                return None
            cache_hit["v"] = cached
            return mark_already_ruled(cached.answer)

        header, body, early = await self._generate(
            system,
            user,
            progress,
            limits_kind=limits_kind,
            allowed_urls=allowed_urls,
            names=names,
            on_header=on_header,
            max_tokens=(SUMMARY_MAX_TOKENS if mode == "summary" else ARBITER_MAX_TOKENS)
            + (ALIAS_HEADER_TOKENS if skip else 0),
            honour_header_kind=mode == "auto",
            internal_ids=short_ids.values(),
        )
        if skip and header is not None and "aliases" in header:
            await self.apply_alias_feedback(
                req, header.get("aliases"), alias_keys, rendered.short_to_id, window, names
            )
        if early is not None:
            v = cache_hit["v"]
            return PipelineResult(
                early, "cached", verdict_id=v.id, selected_ids=v.message_ids, selector_skipped=skip
            )

        kind = (header or {}).get("kind") or ("verdict" if mode == "verdict" else "answer")
        if kind in HEADER_LIMIT_KINDS:
            kind = "answer"
        if kind == "clarify":
            if req.clarified:
                kind = "answer"
            else:
                return PipelineResult(clarify_question(body), "clarify", selector_skipped=skip)
        if not body:
            ev.error("no_answer")
            return PipelineResult(msg.NO_ANSWER, "error")

        if (
            mode in ("tldr", "summary")
            or kind != "verdict"
            or not verdicts_enabled
            or follow_up_question
        ):
            return PipelineResult(
                body, "answer", selected_ids=[m.id for m in selected], selector_skipped=skip
            )

        # Verdict: decide which messages it was based on and snapshot them.
        based_ids = [m.id for m in selected]
        if skip and header and header.get("ids"):
            hdr_ids = validate_ids(trailer_id_list(header["ids"]), sel_rendered.short_to_id)
            if hdr_ids:
                based_ids = hdr_ids
        based = [m for m in selected if m.id in set(based_ids)]
        async with self._verdict_locks.hold(req.channel_id):
            # A concurrent summon on the same message set may have ruled while this one was
            # generating: return its verdict instead of a re-roll (SPEC §4.4, no re-rolls).
            if not no_cache:
                ruled = await self.find_cached_verdict(req.channel_id, cache_ids)
                if ruled is not None:
                    return PipelineResult(
                        mark_already_ruled(ruled.answer),
                        "cached",
                        verdict_id=ruled.id,
                        selected_ids=ruled.message_ids,
                        selector_skipped=skip,
                    )
            verdict_id = await self.db.insert_verdict(
                VerdictRecord(
                    id=0,
                    guild_id=req.guild_id,
                    channel_id=req.channel_id,
                    kind="verdict",
                    message_ids=based_ids,
                    question=req.text[:500],
                    answer=body,
                    winner=str(header.get("winner"))[:100]
                    if header and header.get("winner")
                    else None,
                    parties=sorted({m.author_id for m in based}),
                    snapshot=[_snapshot(m, names) for m in based],
                    created_at=self.clock(),
                    cache_key=message_set_key(cache_ids),
                )
            )
        return PipelineResult(
            body, "verdict", verdict_id=verdict_id, selected_ids=based_ids, selector_skipped=skip
        )

    # ----------------------------------------------------------------- appeal
    async def appeal(
        self,
        guild_id: int,
        channel_id: int,
        user_id: int,
        user_name: str,
        argument: str,
        progress: Progress,
    ) -> PipelineResult:
        # One appeal at a time per channel: the first ruling is final, so a concurrent appeal
        # by the other party must see it instead of producing a second, contradicting one.
        ev = telemetry.current()
        ev.kind, ev.path = "appeal", "direct"
        async with self._appeal_locks.hold(channel_id):
            return await self._appeal(guild_id, channel_id, user_id, user_name, argument, progress)

    async def _appeal(
        self,
        guild_id: int,
        channel_id: int,
        user_id: int,
        user_name: str,
        argument: str,
        progress: Progress,
    ) -> PipelineResult:
        ev = telemetry.current()
        watched = await self.db.get_watched(channel_id)
        if watched is not None and not watched.verdicts_enabled:
            ev.refuse("verdicts_off")
            return PipelineResult(msg.VERDICTS_OFF, "info")
        # The newest original verdict (an appeal ruling written later must not hide a verdict
        # made while that appeal was being judged).
        last = await self.db.last_verdict(channel_id, kind="verdict")
        if last is None:
            ev.refuse("no_verdict")
            return PipelineResult(msg.APPEAL_NO_VERDICT, "info")
        if last.final or await self.db.has_appeal_ruling(last.id):
            ev.refuse("appeal_final")
            return PipelineResult(msg.APPEAL_FINAL, "info")
        if user_id not in last.parties:
            ev.refuse("not_party")
            return PipelineResult(msg.APPEAL_NOT_PARTY, "info")
        if not await self.db.record_appeal(last.id, user_id):
            ev.refuse("already_appealed")
            return PipelineResult(msg.APPEAL_ALREADY, "info")
        try:
            return await self._judge_appeal(
                guild_id, channel_id, user_id, user_name, argument, progress, last
            )
        except BaseException:
            # Unexpected error or cancellation (shutdown): the party keeps their one appeal.
            await self.db.release_appeal(last.id, user_id)
            raise

    async def _judge_appeal(
        self,
        guild_id: int,
        channel_id: int,
        user_id: int,
        user_name: str,
        argument: str,
        progress: Progress,
        last: VerdictRecord,
    ) -> PipelineResult:
        try:
            existing = {
                m.id for m in await self.db.get_messages_by_ids(channel_id, last.message_ids)
            }
            snap = [s for s in last.snapshot if s["id"] in existing]  # deleted msgs never reach AI
            telemetry.current().window_msgs = len(snap)
            await progress.status(msg.re_reading(len(snap)))
            payload = {
                "appellant": prompts.escape_name(user_name),
                "appeal_argument": prompts.escape_untrusted(argument or "(no argument given)", 800),
                "original_verdict": prompts.escape_untrusted(last.answer, 600),
                "original_question": prompts.escape_untrusted(last.question, 300),
                "messages": [_snapshot_line(s, self.cfg.tz) for s in snap],
            }
            await progress.status(msg.RECONSIDERING)
            names = {s["author_id"]: s["author"] for s in snap}
            header, body, _ = await self._generate(
                prompts.arbiter_system("appeal", want_ids=False),
                prompts.data_block(payload) + "\nReply now, following the OUTPUT FORMAT.",
                progress,
                limits_kind="verdict",
                allowed_urls=extract_urls(s["text"] for s in snap),
                names=names,
            )
        except LLMError as exc:
            await self.db.release_appeal(last.id, user_id)
            telemetry.current().error(exc.kind)
            return PipelineResult(exc.user_message, "error")
        if not body:
            await self.db.release_appeal(last.id, user_id)
            telemetry.current().error("no_answer")
            return PipelineResult(msg.NO_RULING, "error")
        if "final" not in body.split("\n")[0].lower():
            body = "⚖️ Final ruling: " + body.removeprefix("⚖️").lstrip()
        # Re-apply the filter so the prefix can't push the reply past the caps.
        body = filter_output(
            body,
            LIMITS_BY_KIND["verdict"],
            allowed_urls=extract_urls(s["text"] for s in snap),
            names=names,
            final=True,
        )
        rid = await self.db.insert_verdict(
            VerdictRecord(
                id=0,
                guild_id=guild_id,
                channel_id=channel_id,
                kind="appeal",
                message_ids=last.message_ids,
                question=last.question,
                answer=body,
                winner=str(header.get("winner"))[:100] if header and header.get("winner") else None,
                parties=last.parties,
                snapshot=snap,
                created_at=self.clock(),
                appeal_of=last.id,
                final=True,
                cache_key=last.cache_key,
            )
        )
        await self.db.complete_appeal(last.id, user_id, rid)
        return PipelineResult(body, "verdict", verdict_id=rid, selected_ids=last.message_ids)

    # ----------------------------------------------------------------- recall
    async def plan_recall(
        self,
        query: str,
        members: Mapping[int, tuple[str, str]],
        aliases: Mapping[int, Iterable[str]],
    ) -> RecallPlan:
        alias_map = {
            prompts.escape_name(a): prompts.escape_name(members.get(uid, ("", "unknown"))[1])
            for uid, al in aliases.items()
            for a in al
        }
        payload = {
            "today": datetime.fromtimestamp(self.clock(), self.cfg.tz).strftime("%Y-%m-%d"),
            "question": prompts.escape_untrusted(query, 500),
            "members": sorted({prompts.escape_name(d or u) for u, d in members.values()}),
            "aliases": alias_map,
        }
        messages = [
            {"role": "system", "content": prompts.RECALL_PLANNER_SYSTEM},
            {"role": "user", "content": prompts.data_block(payload)},
        ]
        try:
            raw = await self.selector.complete(
                messages, json_mode=True, max_tokens=RECALL_PLANNER_MAX_TOKENS
            )
            return RecallPlan.model_validate(extract_json_object(raw))
        except (SelectorError, ValidationError, LLMError) as exc:
            # The planner fails fast (short timeout, no HTTP retries): a local keyword search
            # still answers most recall questions.
            log.warning("recall planner failed (%s); using keyword fallback", failure_reason(exc))
            return RecallPlan(keywords=fallback_keywords(query))

    async def channel_people(
        self, guild_id: int, channel_id: int
    ) -> tuple[dict[int, tuple[str, str]], dict[int, list[str]]]:
        """Names and aliases of people who posted in this channel only (not the whole guild)."""
        author_ids = await self.db.channel_author_ids(channel_id)
        members = await self.db.get_members(guild_id, author_ids)
        aliases = await self.aliases.injectable(guild_id, author_ids)
        return members, aliases

    def _date_ts(self, d: str | None) -> float | None:
        if not d:
            return None
        dt = datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=self.cfg.tz)
        return dt.timestamp()

    async def recall_search(
        self,
        channel_id: int,
        guild_id: int,
        plan: RecallPlan,
        people: tuple[dict[int, tuple[str, str]], dict[int, list[str]]] | None = None,
    ) -> list[StoredMessage]:
        """Local search (no AI): FTS5 hits with context, or busiest bursts. One channel only.
        ``people`` is :meth:`channel_people` when the caller already has it."""
        members, aliases = people or await self.channel_people(guild_id, channel_id)
        author_ids = sorted(resolve_people(plan.authors, members, aliases)) or None
        start, end = self._date_ts(plan.date_from), self._date_ts(plan.date_to)
        if start is not None and end is not None and end <= start:
            end = start + 86400
        keywords = expand_aliases(plan.keywords, members, aliases)
        match = build_fts_query(keywords, plan.phrases)
        collected: dict[int, StoredMessage] = {}
        budget = self.cfg.recall_max_tokens
        used = 0

        def add(msgs: Iterable[StoredMessage]) -> bool:
            nonlocal used
            for m in msgs:
                if m.id in collected:
                    continue
                t = message_tokens(m)
                if used + t > budget:
                    return False
                collected[m.id] = m
                used += t
            return True

        if match:
            hits = await self.db.search_fts(
                channel_id, match, start=start, end=end, author_ids=author_ids, limit=15
            )
            if not hits and author_ids:
                hits = await self.db.search_fts(channel_id, match, start=start, end=end, limit=15)
            for h in hits:
                if not add(await self.db.get_context_around(channel_id, h.id, before=3, after=3)):
                    break
        else:
            buckets = await self.db.busiest_buckets(
                channel_id, start=start, end=end, author_ids=author_ids, limit=3
            )
            for b_start, _n in buckets:
                if not add(await self.db.get_range(channel_id, b_start, b_start + 3600, limit=80)):
                    break
        return sorted(collected.values(), key=lambda m: (m.created_at, m.id))

    async def recall(self, req: SummonRequest, progress: Progress, *, query: str) -> PipelineResult:
        ev = telemetry.current()
        ev.kind = "recall"
        await progress.status(msg.SEARCHING_HISTORY)
        members, aliases = await self.channel_people(req.guild_id, req.channel_id)
        plan = await self.plan_recall(query, members, aliases)
        found = await self.recall_search(
            req.channel_id, req.guild_id, plan, people=(members, aliases)
        )
        ev.window_msgs = len(found)
        ev.window_tokens = sum(message_tokens(m) for m in found)
        if not found:
            return PipelineResult(msg.RECALL_NOTHING, "answer")
        await progress.status(msg.reading_old(len(found)))
        names = await self.display_names(req.guild_id, found)
        now = datetime.fromtimestamp(self.clock(), self.cfg.tz)
        rendered = prompts.render_messages(
            found, names, self.cfg.tz, with_dates=True, today=now.date()
        )
        payload = {
            "now": now.strftime("%a %Y-%m-%d %H:%M"),
            "timezone": str(self.cfg.tz),
            "summoner": prompts.escape_name(req.user_name),
            "question": prompts.escape_untrusted(query, 500),
            "excerpts": rendered.lines,
        }
        _, body, _ = await self._generate(
            prompts.arbiter_system("recall", want_ids=False),
            prompts.data_block(payload) + "\nReply now, following the OUTPUT FORMAT.",
            progress,
            limits_kind="recall",
            allowed_urls=extract_urls(m.content for m in found),
            names=names,
            internal_ids=rendered.short_to_id.keys(),
        )
        if not body:
            ev.error("no_answer")
            return PipelineResult(msg.NO_ANSWER, "error")
        return PipelineResult(body, "answer", selected_ids=[m.id for m in found])


# ---------------------------------------------------------------------------
def continue_dispute(
    base: Sequence[StoredMessage], window: Sequence[StoredMessage], *, after: float
) -> list[StoredMessage]:
    """A previous verdict's messages plus window messages posted after the verdict that reply
    (directly or through a chain) to them, in chronological order."""
    ids = {m.id for m in base}
    out = {m.id: m for m in base}
    for m in sorted(window, key=lambda m: (m.created_at, m.id)):
        if m.created_at > after and m.reply_to_id in ids:
            ids.add(m.id)
            out[m.id] = m
    return sorted(out.values(), key=lambda m: (m.created_at, m.id))


def _replied_line(replied: StoredMessage | None, rendered: prompts.RenderedWindow) -> str | None:
    if replied is None:
        return None
    sid = rendered.id_to_short.get(replied.id)
    prefix = f"#{sid} " if sid else ""
    name = prompts.escape_name(replied.author_name)
    return f"{prefix}{name}: {prompts.escape_untrusted(replied.content, 600)}"


def _snapshot(m: StoredMessage, names: Mapping[int, str]) -> dict[str, Any]:
    return {
        "id": m.id,
        "author_id": m.author_id,
        "author": names.get(m.author_id, m.author_name),
        "t": m.created_at,
        "text": m.content,
    }


def _snapshot_line(s: Mapping[str, Any], tz: ZoneInfo) -> str:
    stamp = datetime.fromtimestamp(float(s["t"]), tz).strftime("%d %b %H:%M")
    name = prompts.escape_name(str(s["author"]))
    return f"{stamp} {name}: {prompts.escape_untrusted(str(s['text']))}"


def import_notice(count: int, oldest_at: float | None, tz: ZoneInfo) -> str:
    if count == 0 or oldest_at is None:
        return msg.IMPORT_NOTHING
    year = datetime.fromtimestamp(oldest_at, tz).year
    return msg.imported(format_import_count(count), count, year)


__all__ = [
    "ClarifyRegistry",
    "EditThrottle",
    "Pipeline",
    "PipelineConfig",
    "PipelineResult",
    "RecallPlan",
    "SelectorOutput",
    "SummonRequest",
    "build_fts_query",
    "clarify_question",
    "import_notice",
    "keyword_intent",
    "recall_hint",
    "parse_header",
    "parse_selector_output",
    "should_skip_selector",
    "validate_ids",
]
