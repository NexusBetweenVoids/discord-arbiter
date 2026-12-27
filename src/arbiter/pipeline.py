"""The AI pipeline (SPEC §4): candidate window -> selector -> arbiter -> filter.

Everything here is Discord-free and testable with fake LLMs.
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import logging
import re
import time
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from arbiter import evidence, parties, periods, personality, prompts, telemetry, verdict_extras
from arbiter import messages as msg
from arbiter.aliases import AliasFeedback, AliasStore, parse_alias_feedback
from arbiter.clarify import (
    CLARIFY_DEFAULT,
    CLARIFY_MAX_PENDING,
    CLARIFY_TTL_SECONDS,
    ClarifyRegistry,
    PendingClarify,
    clarify_question,
    continue_clarified,
)
from arbiter.db import Database, StoredMessage, VerdictRecord, message_set_key
from arbiter.llm import REASONING_OFF, CallInfo, ChatModel, LLMError
from arbiter.output import extract_urls, filter_output, limits_for, strip_scales
from arbiter.recall import (
    RecallPlan,
    build_fts_query,
    expand_aliases,
    fallback_keywords,
    fts_term,
    keyword_hits,
    recall_hint,
    rejudge_hint,
    resolve_people,
)
from arbiter.selector import (
    MAX_SELECTED_IDS,
    SelectorError,
    SelectorOutput,
    extract_json_object,
    failure_reason,
    parse_selector_output,
    validate_ids,
)
from arbiter.trailer import (
    CONTROL_KINDS,
    NEED_HISTORY,
    TRAILER_KEYS,
    header_state,
    mentions_control,
    merge_trailer,
    parse_header,
    split_control,
    split_trailer,
    split_trailer_detail,
    trailer_id_list,
    trim_to_sentence,
    visible_partial,
)
from arbiter.window import (
    BUDGET_STEP_MIN_KEEP,
    BUDGET_STEP_SECONDS,
    WINDOW_STEP_SECONDS,
    latest_bursts,
    merge_messages,
    message_tokens,
    question_scope,
    recent_slice,
    ruling_request,
    trim_to_budget,
    trim_to_budget_stable,
    window_since,
)

log = logging.getLogger(__name__)

# Model output budgets (max_tokens), sized from what each call may visibly produce: a ≤450-char
# reply is ~150 tokens, plus the JSON header; the skip path adds the trailer (ids as ranges,
# aliases). A tl;dr/summary budget follows its (scaled) character limit, see summary_budget.
# Reasoning tokens also count against max_tokens, so a client whose reasoning isn't off gets
# REASONING_ALLOWANCE on top (see output_budget). An empty or length-truncated reply is still
# retried once with reasoning off and twice the budget.
ARBITER_MAX_TOKENS = 600
SUMMARY_MIN_TOKENS = 800
ALIAS_HEADER_TOKENS = 300
SELECTOR_MAX_TOKENS = 2000
RECALL_PLANNER_MAX_TOKENS = 500
RULING_CHECK_MAX_TOKENS = 50
# One summon, however many AI calls it takes (each also has its own deadline), holds its channel
# at most this long.
SUMMON_DEADLINE_SECONDS = 120.0
# A verdict is stored with, and appealable by the authors of, at most this many messages.
VERDICT_BASIS_MAX = 200
# A message replied to that is outside the window is added with this many messages before and
# after it.
REPLY_CONTEXT_MESSAGES = 10
# The fewest estimated tokens a message can count for (window.message_tokens): bounds how many
# rows can fit a token budget, so the row limit never cuts a period silently.
MIN_MESSAGE_TOKENS = 7
REASONING_ALLOWANCE = 1000
RETRY_BUDGET_FACTOR = 2
LOW_CONFIDENCE = 0.5
ALREADY_RULED = msg.ALREADY_RULED
# Verdict snapshots (appeals, follow-ups): a deleted message is kept (marked deleted) unless
# its author re-posted a near-duplicate this close in time — a typo fix (owner decision
# 2026-11-30, open question 12).
TYPO_FIX_SECONDS = 120.0
TYPO_FIX_SIMILARITY = 0.8
SNAPSHOT_MARKERS_NOTE = (
    'Lines marked "(edited)" show the current text of a message edited after the verdict; '
    '"(deleted)" marks a message its author has deleted since.'
)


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
    summary_gap_minutes: float = 90
    summary_min_messages: int = 30
    # Token ceiling for tl;drs and summaries (a period of several days needs more than
    # max_context_tokens).
    summary_max_tokens: int = 120000
    # Extra question caps (config.py): by default larger than any window. A question gets at most
    # the newest QUESTION_MAX_MSGS / QUESTION_MAX_TOKENS of it, and one that looks standalone
    # (window.question_scope) only the newest QUESTION_TONE_MSGS.
    question_max_msgs: int = 100000
    question_max_tokens: int = 1000000
    question_tone_msgs: int = 100000
    # Overall limit of a summon (0 = none).
    summon_deadline_seconds: float = SUMMON_DEADLINE_SECONDS
    # Partial edits start this long after the first visible reply token, then at most every
    # interval (SPEC §3.4); the progress editor additionally spaces Discord edits.
    stream_after_seconds: float = 1.0
    stream_interval_seconds: float = 1.5
    # EVIDENCE_LINKS: the arbiter names the deciding message (short id, hidden header) and a
    # code-built jump link to it is appended to the verdict (arbiter.evidence).
    evidence_links: bool = False
    # VERDICT_BUTTONS: the arbiter adds a short hidden "why" to its verdict header, stored for
    # the "Why?" button (verdict_extras).
    verdict_reason: bool = False
    # PERSONALITY_DEFAULT: the tone for servers that never ran `/arbiter personality`.
    personality_default: personality.Personality = "neutral"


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
    # The summoner lacks Read Message History here: the model only sees their own messages
    # plus the one they replied to / reacted on (open question 10).
    history_restricted: bool = False
    # The summon itself is a request for a ruling, whatever its text (a ⚖️ reaction).
    ruling: bool = False
    # tldr/summary: a value of periods.CHOICES; None or "auto" = the current discussion.
    period: str | None = None


@dataclass(slots=True)
class PipelineResult:
    text: str
    kind: str  # verdict | answer | clarify | cached | error | info
    verdict_id: int | None = None
    selected_ids: list[int] = field(default_factory=list[int])
    selector_skipped: bool | None = None


class Progress(Protocol):
    async def status(self, text: str) -> None: ...

    async def partial(self, text: str) -> None: ...


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------
def reasoning_on(model: ChatModel) -> bool:
    """Whether a call on ``model`` may spend reasoning tokens. A ResilientChat (round 12) is
    checked through its primary and fallback clients: either one may answer the call."""
    targets: list[Any] = (
        [getattr(model, "primary", None), getattr(model, "fallback", None)]
        if hasattr(model, "primary")
        else [model]
    )
    return any(
        t is not None and getattr(t, "reasoning", REASONING_OFF) != REASONING_OFF for t in targets
    )


def output_budget(model: ChatModel, visible: int) -> int:
    """``visible`` output tokens, plus room for reasoning unless the client has it off."""
    return visible + REASONING_ALLOWANCE if reasoning_on(model) else visible


def should_skip_selector(n_messages: int, n_tokens: int, cfg: PipelineConfig) -> bool:
    """SPEC §4.2: skip call 1 only when the window is small by messages AND by tokens.

    The selector runs as soon as EITHER limit is exceeded: more than ``selector_skip_messages``
    (100) messages OR more than ``selector_skip_tokens`` (10k) tokens. A window within both
    limits is sent whole to the arbiter."""
    return n_messages <= cfg.selector_skip_messages and n_tokens <= cfg.selector_skip_tokens


_TLDR_WORDS = re.compile(r"(?i)(?<![\w;])(?:tl;?dr)(?![\w;])")
_SUMMARY_WORDS = re.compile(r"(?i)\b(?:summari[sz]e[sd]?|summary|recap)\b")
# "what's today's summary?", "do the recap again", "does anyone have the tl;dr?" ask for one ...
_NOUN = r"(?:tl;?dr|summary|recap)\b"
_WANTS_A_SUMMARY = re.compile(
    r"(?i)^\W*(?:(?:what|where)(?:['’]?s|\s+is|\s+was)|do|how\s+about"
    r"|(?:does|do|did|has)\s+(?:any|some)(?:one|body)\s+(?:have|got))"
    r"\s+(?:the|a|your|(?:today|yesterday|(?:this|last)\s+\w+)['’]?s)\s+(?:\w+\s+)?"
    # ... unless what follows is about one that exists: "Kim posted", "notes mention", "about?".
    # "about the boiler" or "of what Kim said" is what the summary should cover.
    rf"{_NOUN}(?!\s+(?:about|like)\W*$"
    r"|\s+(?!(?:of|for|on|about|from|since|in)\s)(?:\w+\s+){0,3}?"
    r"(?:\w{3,}ed|wrote|made|sent|gave|did|mentions?|says?|covers?|includes?|missing)\b)"
)
# Other questions about somebody's summary ("did Kim read the summary?", "who summarised the
# book?") are no requests.
_ABOUT_A_SUMMARY = re.compile(
    r"(?i)^\W*(?:who|whose|what|when|where|why|how|which|did|does|do|is|was|were|are|has|have)\b.*"
    rf"(?:(?:\b(?:the|this|that|his|her|their|my|your)\s+(?:\w+\s+)?|['’]s\s+){_NOUN}"
    r"|\bsummari[sz]e[sd]\b)"
)


def keyword_intent(text: str) -> Literal["tldr", "summary"] | None:
    """Cheap local check (no AI) for an explicit request: "tldr"/"tl;dr" -> tldr,
    "summarize"/"summarise"/"summary"/"recap" -> summary (tldr wins if both appear), and so is a
    request that is nothing but a catch-up ("what did I miss?"). Everything else is left to the
    model."""
    if _ABOUT_A_SUMMARY.search(text) and not _WANTS_A_SUMMARY.search(text):
        return None
    if _TLDR_WORDS.search(text):
        return "tldr"
    if _SUMMARY_WORDS.search(text) or periods.catch_up_time(text) is not None:
        return "summary"
    return None


# Arbiter header kinds that pick tighter/other output caps in auto mode.
HEADER_LIMIT_KINDS = ("tldr", "summary")


# _generate's early result when the header hook wants another call instead of this reply.
Detour = Literal["history", "no_ruling"]


def valid_header(header: Mapping[str, Any] | None) -> bool:
    kind = (header or {}).get("kind")
    return isinstance(kind, str) and kind in CONTROL_KINDS


def reply_kind(header: Mapping[str, Any] | None) -> str:
    """What the arbiter's reply is. Without a valid header it is an answer, whatever was asked
    for: a malformed one never makes a verdict."""
    return str(header["kind"]) if header and valid_header(header) else "answer"


# A reply that starts like a verdict or with something meant as a header.
_LIKE_A_RULING = re.compile(r"\s*(?:```\w*\s*)?[>*_\s]*[\u2696{]")


def summary_budget(kind: str, chat_tokens: int) -> int:
    """Visible output tokens for a tl;dr/summary: ~2 characters per token (names and non-Latin
    text are token-heavy) plus the header."""
    return max(SUMMARY_MIN_TOKENS, limits_for(kind, chat_tokens).max_chars // 2 + 200)


@dataclass(slots=True)
class SummonLimit:
    """The overall time limit of a running summon, and what to say if it is reached."""

    timeout: asyncio.Timeout
    searching: bool = False  # the recent messages didn't hold the answer; searching older ones

    def lift(self) -> None:
        """The AI work is done: storing the result must not be interrupted."""
        self.timeout.reschedule(None)


def request_text(req: SummonRequest) -> str | None:
    """The summoner's request as the model sees it; None for a bare mention."""
    text = prompts.escape_untrusted(req.text, 600)
    if text:
        return text
    return "(reacted with ⚖️: rule on the replied_to message)" if req.ruling else None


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


def mark_already_ruled(text: str) -> str:
    lines = text.split("\n")
    if ALREADY_RULED.strip() not in lines[0]:
        lines[0] = lines[0].rstrip() + ALREADY_RULED
    return "\n".join(lines)


class QueueTimeout(Exception):
    """``KeyedLocks.hold(max_wait=…)`` could not get the lock in time."""


class KeyedLocks:
    """One asyncio.Lock per key, dropped again when nobody holds or waits for it: a plain
    ``defaultdict(asyncio.Lock)`` keeps one lock per channel ever summoned in, forever."""

    def __init__(self) -> None:
        self._locks: dict[int, tuple[asyncio.Lock, int]] = {}

    def __len__(self) -> int:
        return len(self._locks)

    def busy(self, key: int) -> bool:
        """Someone holds or waits for the lock for ``key`` (a new ``hold`` would queue). Also
        true in the moment between a release and the next waiter taking it over."""
        entry = self._locks.get(key)
        return entry is not None and (entry[0].locked() or entry[1] > 0)

    @contextlib.asynccontextmanager
    async def hold(self, key: int, *, max_wait: float | None = None) -> AsyncGenerator[None]:
        """Hold the lock for ``key``; with ``max_wait``, raise :class:`QueueTimeout` when it
        isn't free within that many seconds."""
        lock, users = self._locks.get(key, (None, 0))
        if lock is None:
            lock = asyncio.Lock()
        self._locks[key] = (lock, users + 1)
        try:
            if max_wait is None:
                await lock.acquire()
            else:
                try:
                    await asyncio.wait_for(lock.acquire(), max_wait)
                except TimeoutError as exc:
                    raise QueueTimeout(key) from exc
            try:
                yield
            finally:
                lock.release()
        finally:
            lock_now, users_now = self._locks[key]
            if users_now <= 1:
                del self._locks[key]
            else:
                self._locks[key] = (lock_now, users_now - 1)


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

    async def load_period(
        self, channel_id: int, period: periods.Period | None
    ) -> tuple[list[StoredMessage], bool]:
        """Messages for a tl;dr/summary (``period`` None: the normal window, of which
        :meth:`latest_conversation` is then taken) within SUMMARY_MAX_TOKENS, and whether
        older ones had to be left out."""
        if period is None:
            since, until = window_since(self.clock(), self.cfg.window_hours), None
        else:
            since, until = period.since, period.until
        budget = self.cfg.summary_max_tokens
        limit = budget // MIN_MESSAGE_TOKENS + 1
        newest_first = await self.db.get_window(channel_id, since, until=until, limit=limit)
        kept = trim_to_budget_stable(newest_first, budget)
        return kept, len(kept) < len(newest_first) or len(newest_first) == limit

    async def personality_system(self, guild_id: int, system: str) -> str:
        """``system`` with the server's personality fragment appended last (prompt caching:
        the shared prefix stays stable); unchanged for "neutral"."""
        p = await personality.get(self.db, guild_id, self.cfg.personality_default)
        return prompts.with_personality(system, p)

    async def display_names(self, guild_id: int, msgs: Iterable[StoredMessage]) -> dict[int, str]:
        msgs = list(msgs)
        names = {m.author_id: m.author_name for m in msgs}
        members = await self.db.get_members(guild_id, names.keys())
        for uid, (username, display) in members.items():
            names[uid] = display or username or names.get(uid, "unknown")
        return names

    async def _generate(  # noqa: C901 - stream, header hook, trailer and retry in one loop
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
        chat_tokens: int = 0,
        may_rule: bool | None = None,
        ruling_asked: bool = False,
        on_signal: Callable[[], bool] | None = None,
        control_quoted: bool = False,
    ) -> tuple[dict[str, Any] | None, str, str | None]:
        """Stream the arbiter. Returns (header, filtered body, early_result_from_hook).

        With ``honour_header_kind`` (auto mode), a header kind of tldr/summary switches the
        output caps to that kind's limits (SPEC §3.3); ``chat_tokens`` scales the tldr/summary
        caps (arbiter.reply_limits). ``may_rule`` says whether this reply may be a verdict:
        ⚖️ marks one, so any other reply loses it (None: left alone). A control header after the
        first line is never shown and never counts as the reply's header; a need_history signal
        among them ends this call when ``on_signal`` (asked once per signal) accepts it. Text
        after a stray verdict header is dropped too, unless a ruling was asked for and nothing
        but this header introduces it (``ruling_asked``). ``control_quoted``: the chat itself
        contains such an object, so one within a line is a quote, not a signal. An empty or
        length-truncated reply, or a ruling that was asked for without its valid header on
        line 1, is retried once with reasoning off and twice the budget; a reply that is still
        cut off is trimmed back to its last complete sentence."""
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        internal_ids = set(internal_ids)

        def effective(h: dict[str, Any] | None) -> str:
            hk = (h or {}).get("kind")
            if hk == "clarify":
                return "clarify"
            if honour_header_kind and hk in HEADER_LIMIT_KINDS:
                return str(hk)
            return limits_kind

        def finish(body: str, h: dict[str, Any] | None) -> str:
            kind = reply_kind(h)
            if may_rule is False or (may_rule and kind != "verdict"):
                body = strip_scales(body)
            _, text, verdict_at = split_control(body, quoted=control_quoted)
            if verdict_at is not None and (h is not None or not ruling_asked):
                text = text[:verdict_at] if text[:verdict_at].strip() else text
            return filter_output(
                text,
                limits_for(effective(h), chat_tokens),
                allowed_urls=allowed_urls,
                names=names,
                internal_ids=internal_ids,
                final=True,
            )

        def signalled(buf: str) -> bool:
            return (
                NEED_HISTORY in buf.lower()
                and NEED_HISTORY in split_control(buf, quoted=control_quoted)[0]
            )

        raw = ""  # the last attempt's reply as it came

        def misplaced_header(header: dict[str, Any] | None, body: str) -> bool:
            """A ruling was asked for and the reply looks like one, but it doesn't start with a
            valid header. A plain answer (with its header, or without any sign of a ruling) is
            fine as it is."""
            if not ruling_asked or (header or {}).get("kind") == "verdict":
                return False
            if split_control(body, quoted=control_quoted)[2] is not None:
                return True
            return not valid_header(header) and _LIKE_A_RULING.match(raw) is not None

        async def attempt(  # noqa: C901 - one pass over the stream
            budget: int, reasoning_off: bool
        ) -> tuple[dict[str, Any] | None, str, str | None, CallInfo, bool]:
            nonlocal raw
            info = CallInfo()
            throttle: EditThrottle | None = None  # starts with the first visible body token
            buf = ""
            header: dict[str, Any] | None = None
            header_done = False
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
                        if header is not None and on_header is not None:
                            early = await on_header(header)
                            if early is not None:
                                return header, "", early, info, False
                    if on_signal is not None and signalled(buf) and on_signal():
                        return header, "", "", info, False
                    now = self.monotonic()
                    if throttle is None:
                        if not visible_partial(parse_header(buf)[1]):
                            continue
                        throttle = EditThrottle(
                            now, self.cfg.stream_after_seconds, self.cfg.stream_interval_seconds
                        )
                    if throttle.ready(now):
                        partial = finish(visible_partial(parse_header(buf)[1]), header)
                        if partial:
                            await progress.partial(partial + " ▌")
            finally:
                aclose = getattr(gen, "aclose", None)
                if aclose is not None:
                    await aclose()
            raw = buf
            header, body = parse_header(buf)
            trailer, body, dangling = split_trailer_detail(body)
            header = merge_trailer(header, trailer)
            if signalled(buf):
                if not header_done and on_signal is not None and on_signal():
                    return header, "", "", info, dangling  # e.g. a header that isn't valid JSON
                if not finish(body, header):
                    header = {**(header or {}), "kind": NEED_HISTORY}  # only the signal
            if header is not None and not header_done and on_header is not None:
                early = await on_header(header)  # header incl. trailer aliases, if any
                if early is not None:
                    return header, "", early, info, dangling
            return header, body, None, info, dangling

        max_tokens = output_budget(self.arbiter, max_tokens)
        header, body, early, info, dangling = await attempt(max_tokens, False)
        if early is not None:
            return header, "", early
        if info.truncated and dangling and finish(body, header):
            # Cut off inside the trailer: the reply itself is complete; only ids/aliases
            # were lost. No retry, no sentence trimming.
            log.debug("arbiter reply cut off in its trailer; keeping the complete body")
            return header, finish(body, header), None
        only_signal = (header or {}).get("kind") == NEED_HISTORY  # a reply, not an empty one
        misplaced = misplaced_header(header, body)
        if misplaced or info.truncated or not (only_signal or finish(body, header)):
            log.warning(
                "arbiter reply %s (reasoning_tokens=%s); retrying once with reasoning off",
                "truncated" if info.truncated else "misplaced its header" if misplaced else "empty",
                info.reasoning_tokens,
            )
            # A misplaced header is only a reason to try for better: the reply can be read.
            readable = finish(body, header) if misplaced and not info.truncated else ""
            first = header
            try:
                header, body, early, info, dangling = await attempt(
                    max_tokens * RETRY_BUDGET_FACTOR, True
                )
            except LLMError:
                if not readable:
                    raise
                return first, readable, None
            if early is not None:
                return header, "", early
            better = not (info.truncated or misplaced_header(header, body))
            if readable and not (better and finish(body, header)):
                return first, readable, None
        if info.truncated and not dangling:
            body = trim_to_sentence(body)
        return header, finish(body, header), None

    async def find_cached_verdict(
        self, channel_id: int, ids: Iterable[int], guild_id: int | None = None
    ) -> VerdictRecord | None:
        """Verdict for exactly this message set in this channel within the cache window (and,
        with ``guild_id``, since the server's personality last changed)."""
        ids = list(ids)
        if not ids:
            return None
        since = self.clock() - self.cfg.verdict_cache_minutes * 60
        if guild_id is not None:
            changed = await personality.changed_at(self.db, guild_id)
            if changed is not None:
                since = max(since, changed)
        return await self.db.cached_verdict(channel_id, message_set_key(ids), since)

    def latest_conversation(self, window: Sequence[StoredMessage]) -> list[StoredMessage]:
        """The current / most recent discussion for tldr & summary (SPEC §3.3): walk back from
        the newest message and stop at a quiet gap longer than ``summary_gap_minutes`` that
        nobody replied across, but always keep at least ``summary_min_messages`` (the window
        is already token-capped)."""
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

        async def hits(*, start: float | None = None, end: float | None = None) -> bool:
            found = await self.db.search_fts(req.channel_id, match, limit=10, start=start, end=end)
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
                "text": request_text(req) or "",
                "command": req.mode,
                "topic": prompts.escape_untrusted(req.topic or "", 200) or None,
            },
        }
        if prev is not None:
            # Follow-up on a verdict whose messages are gone/unknown: describe the ruling so
            # the selector picks that same dispute, not just the most recent discussion.
            payload["previous_verdict"] = {
                # Another member's summon text: not for an invoker without history access.
                "question": None
                if req.history_restricted
                else prompts.escape_untrusted(prev.question, 300),
                "winner": prompts.escape_name(prev.winner) if prev.winner else None,
                "verdict": prompts.escape_untrusted(prev.answer, 300),
            }
        messages = [
            {"role": "system", "content": prompts.SELECTOR_SYSTEM},
            {"role": "user", "content": prompts.data_block(payload)},
        ]
        out: SelectorOutput | None = None
        raw = ""
        # The retry (reasoning off) gets twice the first attempt's effective budget, as the
        # arbiter's does: never less than the attempt that just failed.
        budget = output_budget(self.selector, SELECTOR_MAX_TOKENS)
        for attempt in (1, 2):
            info = CallInfo()
            try:
                raw = await self.selector.complete(
                    messages,
                    json_mode=True,
                    max_tokens=budget if attempt == 1 else budget * RETRY_BUDGET_FACTOR,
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
        seconds = self.cfg.summon_deadline_seconds
        limit = SummonLimit(asyncio.timeout(seconds if seconds > 0 else None))
        try:
            async with limit.timeout:
                if req.mode == "recall":
                    ev.path = "direct"
                    return await self.recall(req, progress, query=req.text)
                return await self._run(req, progress, limit)
        except LLMError as exc:
            ev.error(exc.kind)
            return PipelineResult(exc.user_message, "error")
        except TimeoutError:
            if not limit.timeout.expired():
                raise
            log.warning("summon stopped after its overall limit of %.0f s", seconds)
            ev.error("summon_timeout")
            text = msg.SEARCH_TIMEOUT if limit.searching else msg.LLM_TIMEOUT
            return PipelineResult(text, "error")

    async def asks_for_ruling(self, req: SummonRequest) -> bool:
        """Whether the summoner's own words ask for a ruling, for wordings the local patterns
        (window.ruling_request) don't know. One tiny call that sees no chat at all, so a chat
        message can't bring about a verdict. Any failure means no."""
        text = prompts.escape_untrusted(req.text, 600)
        if not text:
            return False
        messages = [
            {"role": "system", "content": prompts.RULING_CHECK_SYSTEM},
            {"role": "user", "content": prompts.data_block({"request": text})},
        ]
        try:
            raw = await self.selector.complete(
                messages,
                json_mode=True,
                max_tokens=output_budget(self.selector, RULING_CHECK_MAX_TOKENS),
            )
            return extract_json_object(raw).get("ruling") is True
        except (LLMError, SelectorError) as exc:
            log.warning("ruling check failed (%s); answering instead", failure_reason(exc))
            return False

    async def reply_context(self, req: SummonRequest, target: StoredMessage) -> list[StoredMessage]:
        """The message replied to and a little conversation around it."""
        n = REPLY_CONTEXT_MESSAGES
        around = await self.db.get_context_around(req.channel_id, target.id, before=n, after=n)
        return visible_to(req, around) if req.history_restricted else around

    async def _run(  # noqa: C901
        self, req: SummonRequest, progress: Progress, limit: SummonLimit
    ) -> PipelineResult:
        ev = telemetry.current()
        # A thread without its own /arbiter verdicts setting follows its parent channel.
        verdicts_enabled = await self.db.verdicts_enabled(req.channel_id)
        # Explicit "tldr"/"summarize" wording picks the mode (and so its caps) without AI.
        kw_mode = keyword_intent(req.text) if req.mode == "ask" else None
        summarising = req.mode in ("tldr", "summary") or kw_mode is not None
        period: periods.Period | None = None
        cut = False  # part of the period didn't fit
        unclear_time = False  # the request names a time that wasn't understood
        if summarising:
            now = self.clock()
            period = periods.from_choice(req.period, now, self.cfg.tz)
            if period is None and kw_mode is not None:
                caught_up = periods.catch_up_time(req.text)
                asked = req.text if caught_up is None else f"tldr{caught_up}"
                period = periods.from_text(asked, now, self.cfg.tz)
                unclear_time = period is None and periods.mentions_time(req.text)
                if period is None and caught_up is not None:
                    # Whoever was away missed more than the latest conversation.
                    period = periods.from_choice("24h", now, self.cfg.tz)
            window, cut = await self.load_period(req.channel_id, period)
        else:
            window = await self.load_window(req.channel_id)
        if req.history_restricted:
            window = visible_to(req, window)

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
            if req.history_restricted:
                prev_msgs = visible_to(req, prev_msgs)

        # Follow-ups on a verdict and clarify continuations are new questions about a ruling:
        # they never get the "(already ruled)" cache (SPEC §4.4 cache is for re-asks only).
        # A history-restricted invoker never gets (or seeds the cache of) a verdict built from
        # messages they can't read: no cache lookups, and their verdicts get their own key.
        no_cache = prev_verdict is not None or req.clarified or req.history_restricted
        # A follow-up that isn't asking for a re-judgement ("why?", "strongest point?") is
        # answered as a question: answer limits, no new verdict row.
        follow_up_question = (
            prev_verdict is not None and req.mode == "ask" and not rejudge_hint(req.text)
        )
        # An appeal ruling is final, and so is a verdict that was appealed: a reply asking to
        # rule again is refused like a second /appeal (follow-up questions still work).
        if (
            prev_verdict is not None
            and not follow_up_question
            and await self.is_final(prev_verdict)
        ):
            ev.refuse("appeal_final")
            return PipelineResult(msg.REJUDGE_FINAL, "info")

        if (
            not window
            and prev_verdict is None
            and (req.mode in ("tldr", "summary") or period is not None)
        ):
            ev.refuse("empty_window")
            if period is not None:
                return PipelineResult(msg.nothing_in_period(period.label), "info")
            hours = int(self.cfg.window_hours)
            return PipelineResult(msg.nothing_to_summarise(hours), "info")

        mode = "auto" if req.mode == "ask" else req.mode

        # Arbiter answers by default (SPEC §4.1). Only the summoner can ask for a ruling: with
        # unmistakable words, a ⚖️ reaction or a re-judge of a verdict. For any other wording
        # the arbiter may still decide it is one, but that is checked against the request alone
        # (asks_for_ruling) before anything is shown or stored.
        ruling = (
            req.mode == "ask"
            and kw_mode is None
            and not follow_up_question
            and (req.ruling or prev_verdict is not None or ruling_request(req.text))
        )
        question = req.mode == "ask" and kw_mode is None and not ruling

        # A question gets the whole window; QUESTION_* can cap it again (all off by default).
        scope = "window"
        if question:
            if (
                self.cfg.question_tone_msgs < len(window)
                and prev_verdict is None
                and not req.clarified
            ):
                people: dict[int, set[str]] = {}
                window_names = await self.display_names(req.guild_id, window)
                for m in window:
                    people.setdefault(m.author_id, set()).update(
                        {m.author_name, window_names[m.author_id]}
                    )
                guess = question_scope(
                    req.text, people=people.values(), replying=req.reply_to_id is not None
                )
                scope = "general" if guess == "general" else scope
            if scope == "general":
                window = recent_slice(
                    window,
                    max_msgs=self.cfg.question_tone_msgs,
                    max_tokens=self.cfg.max_context_tokens,
                )
                mode = "question"
            elif len(capped := self.cap_question(window)) < len(window):
                window, scope = capped, "capped"
        ev.scope = scope
        # Older history starts here: what an automatic search looks through.
        window_start = window[0].created_at if window else self.clock()

        # Messages the summon points at are always included, however old: the one replied to
        # with some conversation around it, and the verdict a follow-up question is about.
        pointed_at: list[StoredMessage] = []
        if not summarising:
            in_window = {m.id for m in window}
            if replied is not None and replied.id not in in_window:
                pointed_at += await self.reply_context(req, replied)
            if follow_up_question:
                pointed_at += prev_msgs
            window = merge_messages(window, pointed_at)
        names = await self.display_names(req.guild_id, window)

        await progress.status(msg.reading(len(window)))
        names.setdefault(req.user_id, req.user_name)
        rendered = prompts.render_messages(window, names, self.cfg.tz)
        # The selector (an extra AI call) only runs to find the dispute for a ruling in a big
        # window. Questions, tl;drs and summaries go straight to the arbiter, which narrows a
        # topic itself; its header then carries the selector's alias duties.
        skip = not ruling or should_skip_selector(len(window), rendered.tokens, self.cfg)
        ev.window_msgs, ev.window_tokens = len(window), rendered.tokens
        if kw_mode is not None:
            mode = kw_mode
        selected: list[StoredMessage] = list(window)
        topic = req.topic
        if summarising and not req.topic and period is None:
            selected = self.latest_conversation(window)
        ev.path = "skip" if skip else "selector"
        picked = False  # ``selected`` is a dispute's own messages, not just everything there is
        searched = False  # older history was already asked for (and turned down)
        if skip and mode == "auto" and await self.should_recall(req, window):
            return await self.recall(req, progress, query=req.text)
        # A re-judge of / follow-up on a verdict is about THAT dispute. The selector can't see
        # which verdict is being replied to (the bot's replies aren't stored) and would pick the
        # most recent discussion, so reuse the verdict's own messages (+ later replies to them).
        short_ids: dict[int, str] = dict(rendered.id_to_short)
        pinned = not skip and bool(prev_msgs)
        if pinned:
            picked = True
            assert prev_verdict is not None  # noqa: S101 - prev_msgs implies prev_verdict
            selected = continue_dispute(prev_msgs, window, after=prev_verdict.created_at)
            mode = "verdict"
            ev.path = "rejudge"
            if not verdicts_enabled:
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
                    "selector failed after retry (%s); falling back to the whole window",
                    failure_reason(exc),
                )
                sel, ids = None, []
                ev.scope = "fallback"
                if await self.should_recall(req, window):
                    return await self.recall(req, progress, query=req.text)
            else:
                ev.selector_ms = round((self.monotonic() - t_sel) * 1000)
            if sel is not None:
                topic = sel.topic or None
                if ids:
                    idset = set(ids)
                    if replied is not None:
                        idset.add(replied.id)  # what the summon points at is always included
                    selected, picked = [m for m in window if m.id in idset], True
                unsure = sel.intent == "unclear" or sel.confidence < LOW_CONFIDENCE
                if unsure and not req.clarified:
                    return PipelineResult(msg.CLARIFY_RULING, "clarify", selector_skipped=False)
                if sel.intent == "recall":
                    limit.searching = True
                    found = await self.search_history(req, progress, replied, before=window_start)
                    limit.searching = False
                    if found is not None:
                        return found
                    sel.intent, searched = "question", True
                mode = {
                    "verdict": "verdict",
                    "question": "question",
                    "tldr": "tldr",
                    "summary": "summary",
                }.get(sel.intent, "auto")
                if mode in ("tldr", "summary"):
                    # every topic of the latest conversation, not just one
                    selected, topic = self.latest_conversation(window), None
                if mode == "question":
                    # Not a ruling after all: a question, so the window, not a selection.
                    ev.scope = "selector-question"
                    selected = merge_messages(self.cap_question(window), pointed_at)
                if mode == "verdict" and not verdicts_enabled:
                    ev.refuse("verdicts_off")
                    return PipelineResult(msg.VERDICTS_OFF, "info")
                if mode == "verdict" and not no_cache:
                    cached = await self.find_cached_verdict(
                        req.channel_id, [m.id for m in selected], req.guild_id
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
        # Hard ceiling for every kind: SUMMARY_MAX_TOKENS for tldr/summary, else
        # MAX_CONTEXT_TOKENS. The window already respects it; what a re-judge or a reply adds
        # to it is kept first (the oldest of the rest is what gets cut).
        keep_first = {m.id for m in pointed_at}
        if replied is not None:
            keep_first.add(replied.id)
        if pinned:
            keep_first |= {m.id for m in prev_msgs}
        ceiling = self.cfg.summary_max_tokens if summarising else self.cfg.max_context_tokens
        selected = cap_tokens(selected, ceiling, keep_first=keep_first)
        chat_tokens = sum(message_tokens(m) for m in selected)
        ev.context_msgs = len(selected)
        ev.kind = (
            "follow-up"
            if follow_up_question
            else {"auto": "question", "question": "question"}.get(mode, mode)
        )

        # Previous verdict (summon replying to an Arbiter verdict): include it + its messages.
        prev_payload: dict[str, Any] | None = None
        if prev_verdict is not None:
            # Edited messages show their current text, deleted ones stay (marked) unless they
            # were a typo fix (open question 12).
            snap = await self.refresh_snapshot(req.channel_id, prev_verdict.snapshot)
            if req.history_restricted:
                snap = [s for s in snap if s.get("author_id") == req.user_id]
            prev_payload = {
                "verdict": prompts.escape_untrusted(prev_verdict.answer, 600),
                "based_on": [_snapshot_line(s, self.cfg.tz) for s in snap],
            }
            if _has_markers(snap):
                prev_payload["markers"] = SNAPSHOT_MARKERS_NOTE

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
            "now": datetime.fromtimestamp(self.clock(), self.cfg.tz).strftime("%a %d %b %Y %H:%M"),
            "summoner": prompts.escape_name(req.user_name),
            "request": request_text(req),
        }
        if period is not None:
            payload["period"] = period.label
        if not selected and prev_payload is None and scope != "general":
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

        # Trailer ids are the basis of a verdict when nothing was picked for it (selector skipped,
        # failed or without a selection). tldr/summary never become verdicts, so the model
        # needn't spend output tokens on them (a 100-message tldr would list 100 ids).
        want_ids = not picked

        async def system_for(mode: str, history: bool | None) -> str:
            system = prompts.arbiter_system(
                mode,
                verdicts_enabled=verdicts_enabled,
                want_ids=want_ids and mode in ("auto", "verdict"),
                alias_duties=skip,
                history=history,
            )
            if self.cfg.evidence_links and verdicts_enabled and mode in ("auto", "verdict"):
                system += "\n\n" + evidence.KEY_PROMPT
            if self.cfg.verdict_reason and verdicts_enabled and mode in ("auto", "verdict"):
                system += "\n\n" + verdict_extras.WHY_PROMPT
            return await self.personality_system(req.guild_id, system)

        data = prompts.data_block(payload)
        allowed_urls = extract_urls(m.content for m in selected)
        if replied is not None:
            allowed_urls |= extract_urls([replied.content])

        quotable = [req.text, *(m.content for m in selected), replied.content if replied else ""]
        control_quoted = any(mentions_control(t) for t in quotable)

        if not skip:
            # Skip path: "Reading N messages" was just posted and the reply streams within
            # moments, so a second status edit would only use up the edit rate limit.
            await progress.status(msg.DELIBERATING)

        cache_hit: dict[str, VerdictRecord] = {}

        # Cache key: the exact message set — the selected messages, or the whole window when
        # the selector was skipped (never the model-controlled header ids).
        cache_ids = [m.id for m in selected]

        # Detours: answer instead of an unasked verdict, and search older history; each at most
        # once. Normally decided on the header, before any text is shown.
        detour: list[Detour] = []
        ruling_ok = ruling
        # A search needs a question to search for (not a bare mention), and only one is made.
        may_search = mode in ("auto", "question") and not searched and bool(req.text.strip())

        def on_signal() -> bool:
            if may_search:
                detour.append("history")
            return may_search

        async def on_header(header: dict[str, Any]) -> str | None:
            nonlocal ruling_ok
            if header.get("kind") == NEED_HISTORY:
                return "" if on_signal() else None
            if (
                header.get("kind") != "verdict"
                or mode not in ("auto", "verdict")
                or not verdicts_enabled
            ):
                return None
            if not ruling_ok:
                ruling_ok = await self.asks_for_ruling(req)
                if not ruling_ok:
                    detour.append("no_ruling")
                    return ""
            if not skip or no_cache:
                return None
            cached = await self.find_cached_verdict(req.channel_id, cache_ids, req.guild_id)
            if cached is None:
                return None
            cache_hit["v"] = cached
            return mark_already_ruled(cached.answer)

        async def generate(history: bool | None) -> tuple[dict[str, Any] | None, str, str | None]:
            limits_kind = {"tldr": "tldr", "summary": "summary", "question": "answer"}.get(
                mode, "verdict"
            )
            budget = ARBITER_MAX_TOKENS
            if mode in ("tldr", "summary"):
                budget = summary_budget(mode, chat_tokens)
            elif mode == "auto":  # may turn out to be a summary
                budget = summary_budget("summary", chat_tokens)
            return await self._generate(
                await system_for(mode, history),
                f"{data}\n{prompts.closing(mode, chat_tokens)}",
                progress,
                limits_kind=limits_kind,
                allowed_urls=allowed_urls,
                names=names,
                on_header=on_header,
                max_tokens=budget + (ALIAS_HEADER_TOKENS if skip else 0),
                honour_header_kind=mode == "auto",
                internal_ids=short_ids.values(),
                chat_tokens=chat_tokens,
                may_rule=mode in ("auto", "verdict") and verdicts_enabled,
                ruling_asked=ruling and verdicts_enabled and mode in ("auto", "verdict"),
                on_signal=on_signal,
                control_quoted=control_quoted,
            )

        header, body, early = await generate(not searched if mode in ("auto", "question") else None)
        while detour:  # at most twice: a question can't be ruled on, and is searched for once
            taken = detour.pop()
            detour.clear()
            if taken == "history":
                may_search, searched = False, True
                limit.searching = True
                found = await self.search_history(req, progress, replied, before=window_start)
                if found is not None:
                    return found
                limit.searching = False
            # Answer from what there is; a verdict is no longer possible.
            mode = "question"
            header, body, early = await generate(may_search)
        limit.lift()
        if skip and header is not None and "aliases" in header:
            await self.apply_alias_feedback(
                req, header.get("aliases"), alias_keys, rendered.short_to_id, window, names
            )
        if early is not None and (v := cache_hit.get("v")) is not None:
            return PipelineResult(
                early, "cached", verdict_id=v.id, selected_ids=v.message_ids, selector_skipped=skip
            )

        kind = reply_kind(header)
        if mode == "auto" and kind in HEADER_LIMIT_KINDS and periods.names_past_time(req.text):
            # The model chose to summarise its window: say what that was.
            summarising = unclear_time = True
        if kind in HEADER_LIMIT_KINDS or (kind == "verdict" and mode == "question"):
            kind = "answer"  # question mode never stores a verdict, whatever the header says
        if kind == "clarify":
            if req.clarified:
                kind = "answer"
            else:
                default = msg.CLARIFY_RULING if ruling else CLARIFY_DEFAULT
                return PipelineResult(
                    clarify_question(body, default), "clarify", selector_skipped=skip
                )
        if kind == NEED_HISTORY and body:
            kind = "answer"  # it said in its own words what it couldn't find
        if kind == NEED_HISTORY:
            # Nothing was searched, or not any more: say so. A bare mention had no question.
            if not req.text.strip():
                default = msg.CLARIFY_RULING if ruling else CLARIFY_DEFAULT
                return PipelineResult(default, "clarify", selector_skipped=skip)
            return PipelineResult(msg.NOT_IN_RECENT, "answer", selector_skipped=skip)
        if not body:
            ev.error("no_answer")
            return PipelineResult(msg.NO_ANSWER, "error")

        if (
            mode in ("tldr", "summary")
            or kind != "verdict"
            or not verdicts_enabled
            or follow_up_question
        ):
            if summarising and (
                note := self.coverage_note(selected, window, period, cut, unclear_time)
            ):
                body = f"{body}\n{note}"
            return PipelineResult(
                body, "answer", selected_ids=[m.id for m in selected], selector_skipped=skip
            )

        # Verdict: decide which messages it was based on and snapshot them.
        hdr_ids: list[int] = []
        if want_ids and header and header.get("ids"):
            hdr_ids = validate_ids(trailer_id_list(header["ids"]), sel_rendered.short_to_id)
        winner = str(header.get("winner"))[:100] if header and header.get("winner") else None
        # Names are matched against everyone the arbiter was shown: the basis may have been
        # narrowed (trailer ids) to the winner's own messages.
        shown: dict[int, set[str]] = {}
        for m in [*selected, *window]:
            shown.setdefault(m.author_id, set()).update(
                {m.author_name, names.get(m.author_id, m.author_name)}
            )
        based = [m for m in selected if m.id in set(hdr_ids)] if hdr_ids else list(selected)
        if not (hdr_ids or picked) or len(based) > VERDICT_BASIS_MAX:
            # No (credible) basis from the model: the two sides' own messages, else the newest.
            # Everyone in the basis is a party, so never simply the whole window.
            sides = parties.named_sides(winner, (header or {}).get("losers"), shown)
            own = [m for m in based if m.author_id in sides]
            based = (own or based)[-VERDICT_BASIS_MAX:]
        based_ids = [m.id for m in based]
        based_parties = sorted({m.author_id for m in based})
        snapshot = [_snapshot(m, names) for m in based]
        losers = parties.verdict_losers(
            winner, (header or {}).get("losers"), based_parties, snapshot, people=shown
        )
        async with self._verdict_locks.hold(req.channel_id):
            # A concurrent summon on the same message set may have ruled while this one was
            # generating: return its verdict instead of a re-roll (SPEC §4.4, no re-rolls).
            if not no_cache:
                ruled = await self.find_cached_verdict(req.channel_id, cache_ids, req.guild_id)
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
                    winner=winner,
                    parties=based_parties,
                    snapshot=snapshot,
                    created_at=self.clock(),
                    cache_key=("restricted:" if req.history_restricted else "")
                    + message_set_key(cache_ids),
                    losers=losers,
                    summoner_id=req.user_id,
                )
            )
        if self.cfg.evidence_links:
            # Only the reply gets the link; the stored answer (cache, follow-ups, appeals) not.
            body = evidence.append_link(
                body,
                evidence.resolve(
                    header,
                    sel_rendered.short_to_id,
                    selected,
                    guild_id=req.guild_id,
                    channel_id=req.channel_id,
                ),
                guild_id=req.guild_id,
                channel_id=req.channel_id,
                allowed_urls=allowed_urls,
            )
        if self.cfg.verdict_reason:
            reason = verdict_extras.reason_from_header(
                header, names=names, internal_ids=rendered.short_to_id.keys()
            )
            await verdict_extras.save_reason(self.db, verdict_id, reason)
        return PipelineResult(
            body, "verdict", verdict_id=verdict_id, selected_ids=based_ids, selector_skipped=skip
        )

    def cap_question(self, window: Sequence[StoredMessage]) -> list[StoredMessage]:
        """The newest QUESTION_MAX_MSGS / QUESTION_MAX_TOKENS of ``window`` (by default all)."""
        return recent_slice(
            window,
            max_msgs=self.cfg.question_max_msgs,
            max_tokens=self.cfg.question_max_tokens,
        )

    def coverage_note(
        self,
        selected: Sequence[StoredMessage],
        window: Sequence[StoredMessage],
        period: periods.Period | None,
        cut: bool,
        unclear_time: bool = False,
    ) -> str | None:
        """What a tl;dr/summary left out because it didn't fit (nothing when the conversation
        started after the cut), or the span it covers when the request named a time that
        wasn't understood. Stated by code."""

        def stamp(m: StoredMessage) -> str:
            return datetime.fromtimestamp(m.created_at, self.cfg.tz).strftime("%a %d %b %H:%M")

        if cut and selected and window and selected[0].id == window[0].id:
            return msg.summary_cut(stamp(selected[0]))
        if period is not None and period.clamped:
            if period.label == periods.LONGEST:
                return msg.SUMMARY_CLAMPED
            start = datetime.fromtimestamp(period.since, self.cfg.tz)
            return msg.summary_limited(start.strftime("%a %d %b %H:%M"))
        if unclear_time and selected:
            return msg.summary_span(stamp(selected[0]), stamp(selected[-1]))
        return None

    # ----------------------------------------------------------------- finality, snapshots
    async def is_final(self, v: VerdictRecord) -> bool:
        """An appeal ruling, or a verdict whose appeal has been ruled on."""
        return v.final or v.kind == "appeal" or await self.db.has_appeal_ruling(v.id)

    async def refresh_snapshot(
        self, channel_id: int, snapshot: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        """A verdict's snapshot for an appeal or follow-up (open question 12): messages edited
        since show their current text (``"edited": True``); deleted ones are kept with
        ``"deleted": True`` — except a typo fix (the author re-posted a near-duplicate within
        TYPO_FIX_SECONDS), which is dropped. The main message store is not touched."""
        current = {
            m.id: m
            for m in await self.db.get_messages_by_ids(channel_id, [s["id"] for s in snapshot])
        }
        out: list[dict[str, Any]] = []
        for s in snapshot:
            entry = dict(s)
            m = current.get(entry["id"])
            if m is not None:
                if m.content != entry.get("text"):
                    entry["text"] = m.content
                    entry["edited"] = True
            elif not entry.get("deleted"):
                if await self._typo_fixed(channel_id, entry):
                    continue
                entry["deleted"] = True
            out.append(entry)
        return out

    async def _typo_fixed(self, channel_id: int, s: Mapping[str, Any]) -> bool:
        """The deleted snapshot message ``s`` was re-posted, nearly identical, by its author
        within TYPO_FIX_SECONDS (before or after)."""
        text = str(s.get("text") or "")
        if not text:
            return False
        t = float(s["t"])
        nearby = await self.db.get_range(
            channel_id, t - TYPO_FIX_SECONDS, t + TYPO_FIX_SECONDS + 0.001, limit=200
        )
        return any(
            m.author_id == s.get("author_id")
            and m.id != s["id"]
            and difflib.SequenceMatcher(None, text, m.content).ratio() >= TYPO_FIX_SIMILARITY
            for m in nearby
        )

    async def ruled_while_waiting(self, req: SummonRequest, since: float) -> PipelineResult | None:
        """Summons in a channel are serialised (open question 8). When one waited and a
        verdict was produced in the channel meanwhile, a plain "who's right?" that replies to
        (is anchored on) a message that verdict covered — the same dispute — is pointed at it
        instead of calling the AI again. Without such an anchor ("hi", "thoughts on this?")
        nothing says it is the same dispute, so it runs normally; so do questions, catch-ups,
        recalls, follow-ups and clarify answers."""
        if req.mode != "ask" or req.clarified or req.history_restricted:
            return None
        if req.reply_to_id is None:
            return None  # no anchor: can't tell it's the same dispute
        if keyword_intent(req.text) is not None or recall_hint(req.text) is not None:
            return None
        if not (req.ruling or ruling_request(req.text)):
            return None
        if req.reply_to_bot_message_id is not None and (
            await self.db.verdict_by_bot_message(req.channel_id, req.reply_to_bot_message_id)
        ):
            return None  # a follow-up on a specific verdict
        v = await self.db.last_verdict(req.channel_id)
        if v is None or v.created_at < since:
            return None
        if req.reply_to_id not in v.message_ids:
            return None  # anchored on a message that verdict didn't cover
        url = (
            f"https://discord.com/channels/{v.guild_id}/{v.channel_id}/{v.bot_message_id}"
            if v.bot_message_id
            else None
        )
        telemetry.current().path = "cached"
        return PipelineResult(
            msg.just_ruled(url), "cached", verdict_id=v.id, selected_ids=v.message_ids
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
        *,
        verdict_id: int | None = None,
        history_restricted: bool = False,
    ) -> PipelineResult:
        """Appeal the channel's last verdict, or (``verdict_id``, the verdict's Appeal button)
        that verdict in this channel; same losing-party / once-per-party / final rules either
        way. ``history_restricted``: the appellant can't read the channel's history, so the
        model only sees their own messages of the dispute."""
        # One appeal at a time per channel: the first ruling is final, so a concurrent appeal
        # by the other party must see it instead of producing a second, contradicting one.
        ev = telemetry.current()
        ev.kind, ev.path = "appeal", "direct"
        async with self._appeal_locks.hold(channel_id):
            return await self._appeal(
                guild_id,
                channel_id,
                user_id,
                user_name,
                argument,
                progress,
                verdict_id,
                history_restricted=history_restricted,
            )

    async def _appeal(
        self,
        guild_id: int,
        channel_id: int,
        user_id: int,
        user_name: str,
        argument: str,
        progress: Progress,
        verdict_id: int | None = None,
        *,
        history_restricted: bool = False,
    ) -> PipelineResult:
        ev = telemetry.current()
        if not await self.db.verdicts_enabled(channel_id):
            ev.refuse("verdicts_off")
            return PipelineResult(msg.VERDICTS_OFF, "info")
        if verdict_id is None:
            # The newest original verdict (an appeal ruling written later must not hide a
            # verdict made while that appeal was being judged).
            last = await self.db.last_verdict(channel_id, kind="verdict")
        else:
            # The Appeal button under that verdict (VERDICT_BUTTONS); same rules below.
            last = await self.db.get_verdict(verdict_id, channel_id)
        if last is None:
            ev.refuse("no_verdict")
            return PipelineResult(msg.APPEAL_NO_VERDICT, "info")
        if last.final or await self.db.has_appeal_ruling(last.id):
            ev.refuse("appeal_final")
            return PipelineResult(msg.APPEAL_FINAL, "info")
        if not parties.may_appeal(last, user_id):
            # Winners, bystanders and the summoner (unless they lost) can't appeal.
            ev.refuse("not_party")
            return PipelineResult(msg.APPEAL_NOT_PARTY, "info")
        if not await self.db.record_appeal(last.id, user_id):
            ev.refuse("already_appealed")
            return PipelineResult(msg.APPEAL_ALREADY, "info")
        try:
            return await self._judge_appeal(
                guild_id,
                channel_id,
                user_id,
                user_name,
                argument,
                progress,
                last,
                history_restricted=history_restricted,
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
        *,
        history_restricted: bool = False,
    ) -> PipelineResult:
        try:
            # Edits refreshed, deletes kept and marked (typo fixes dropped): open question 12.
            snap = await self.refresh_snapshot(channel_id, last.snapshot)
            if history_restricted:
                snap = [s for s in snap if s.get("author_id") == user_id]
            telemetry.current().window_msgs = len(snap)
            await progress.status(msg.re_reading(len(snap)))
            payload: dict[str, Any] = {
                "appellant": prompts.escape_name(user_name),
                "appeal_argument": prompts.escape_untrusted(argument or "(no argument given)", 800),
                "original_verdict": prompts.escape_untrusted(last.answer, 600),
                # The summoner's text (often another member's): withheld without history access.
                "original_question": None
                if history_restricted
                else prompts.escape_untrusted(last.question, 300),
                "messages": [_snapshot_line(s, self.cfg.tz) for s in snap],
            }
            if _has_markers(snap):
                payload["markers"] = SNAPSHOT_MARKERS_NOTE
            await progress.status(msg.RECONSIDERING)
            names = {s["author_id"]: s["author"] for s in snap}
            system = prompts.arbiter_system("appeal", want_ids=False)
            if self.cfg.verdict_reason:
                system += "\n\n" + verdict_extras.WHY_PROMPT
            system = await self.personality_system(guild_id, system)
            header, body, _ = await self._generate(
                system,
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
            limits_for("verdict"),
            allowed_urls=extract_urls(s["text"] for s in snap),
            names=names,
            final=True,
        )
        winner = str(header.get("winner"))[:100] if header and header.get("winner") else None
        rid = await self.db.insert_verdict(
            VerdictRecord(
                id=0,
                guild_id=guild_id,
                channel_id=channel_id,
                kind="appeal",
                message_ids=last.message_ids,
                question=last.question,
                answer=body,
                winner=winner,
                parties=last.parties,
                snapshot=snap,
                created_at=self.clock(),
                appeal_of=last.id,
                final=True,
                cache_key=last.cache_key,
                losers=parties.verdict_losers(
                    winner, (header or {}).get("losers"), last.parties, snap
                ),
                summoner_id=user_id,
            )
        )
        await self.db.complete_appeal(last.id, user_id, rid)
        if self.cfg.verdict_reason:
            await verdict_extras.save_reason(
                self.db, rid, verdict_extras.reason_from_header(header, names=names)
            )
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
                messages,
                json_mode=True,
                max_tokens=output_budget(self.selector, RECALL_PLANNER_MAX_TOKENS),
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
        *,
        before: float | None = None,
    ) -> list[StoredMessage]:
        """Local search (no AI): FTS5 hits with context, or busiest bursts. One channel only.
        ``people`` is :meth:`channel_people` when the caller already has it; ``before`` limits
        the search to messages older than that."""
        members, aliases = people or await self.channel_people(guild_id, channel_id)
        author_ids = sorted(resolve_people(plan.authors, members, aliases)) or None
        start, end = self._date_ts(plan.date_from), self._date_ts(plan.date_to)
        if start is not None and end is not None and end <= start:
            end = start + 86400
        if before is not None:
            end = before if end is None else min(end, before)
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
        """/recall, or a mention that is plainly about the past (should_recall)."""
        members, aliases = await self._start_recall(req, progress)
        plan = await self.plan_recall(query, members, aliases)
        return await self._answer_recall(req, progress, query, plan, (members, aliases))

    async def search_history(
        self,
        req: SummonRequest,
        progress: Progress,
        replied: StoredMessage | None,
        *,
        before: float,
    ) -> PipelineResult | None:
        """The model said the recent messages don't hold the answer: the /recall path over
        everything older than ``before``. It had read the chat when it said so, therefore the
        planner, which sees no chat messages (only the summoner's question, today's date and the
        names and nicknames of the channel's members), must agree that the question is about
        this chat; otherwise (or when the planner fails) nothing is searched: None."""
        kind = telemetry.current().kind
        members, aliases = await self._start_recall(req, progress)
        plan = await self.plan_recall(req.text, members, aliases)
        if not plan.about_chat:
            telemetry.current().kind = kind
            return None
        telemetry.current().scope = "history"
        return await self._answer_recall(
            req, progress, req.text, plan, (members, aliases), before=before, replied=replied
        )

    async def _start_recall(
        self, req: SummonRequest, progress: Progress
    ) -> tuple[dict[int, tuple[str, str]], dict[int, list[str]]]:
        telemetry.current().kind = "recall"
        await progress.status(msg.SEARCHING_HISTORY)
        return await self.channel_people(req.guild_id, req.channel_id)

    async def _answer_recall(
        self,
        req: SummonRequest,
        progress: Progress,
        query: str,
        plan: RecallPlan,
        people: tuple[dict[int, tuple[str, str]], dict[int, list[str]]],
        *,
        before: float | None = None,
        replied: StoredMessage | None = None,
    ) -> PipelineResult:
        ev = telemetry.current()
        found = await self.recall_search(
            req.channel_id, req.guild_id, plan, people=people, before=before
        )
        if req.history_restricted:
            found = visible_to(req, found)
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
        payload: dict[str, Any] = {
            "now": now.strftime("%a %Y-%m-%d %H:%M"),
            "timezone": str(self.cfg.tz),
            "summoner": prompts.escape_name(req.user_name),
            "question": prompts.escape_untrusted(query, 500),
            "excerpts": rendered.lines,
        }
        if replied is not None:
            payload["replied_to"] = _replied_line(replied, rendered)
        _, body, _ = await self._generate(
            await self.personality_system(
                req.guild_id, prompts.arbiter_system("recall", want_ids=False)
            ),
            prompts.data_block(payload) + "\nReply now, following the OUTPUT FORMAT.",
            progress,
            limits_kind="recall",
            allowed_urls=extract_urls(m.content for m in found),
            control_quoted=any(mentions_control(m.content) for m in found),
            names=names,
            internal_ids=rendered.short_to_id.keys(),
        )
        if not body:
            ev.error("no_answer")
            return PipelineResult(msg.NO_ANSWER, "error")
        return PipelineResult(body, "answer", selected_ids=[m.id for m in found])


# ---------------------------------------------------------------------------
def cap_tokens(
    msgs: Sequence[StoredMessage],
    budget: int,
    *,
    keep_first: set[int] | frozenset[int] = frozenset(),
) -> list[StoredMessage]:
    """Chronological ``msgs`` within ``budget`` tokens: messages in ``keep_first`` are kept
    before any other, then the newest of the rest; the result stays chronological."""
    if sum(message_tokens(m) for m in msgs) <= budget:
        return list(msgs)
    first = [m for m in msgs if m.id in keep_first]
    rest = [m for m in msgs if m.id not in keep_first]
    kept = trim_to_budget(list(reversed(first)), budget) if first else []
    left = budget - sum(message_tokens(m) for m in kept)
    if left > 0 and rest:
        kept += [m for m in trim_to_budget(list(reversed(rest)), left) if message_tokens(m) <= left]
    ids = {m.id for m in kept}
    return [m for m in msgs if m.id in ids]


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
    mark = " (deleted)" if s.get("deleted") else " (edited)" if s.get("edited") else ""
    return f"{stamp} {name}{mark}: {prompts.escape_untrusted(str(s['text']))}"


def _has_markers(snap: Iterable[Mapping[str, Any]]) -> bool:
    return any(s.get("deleted") or s.get("edited") for s in snap)


def visible_to(req: SummonRequest, msgs: Iterable[StoredMessage]) -> list[StoredMessage]:
    """Without Read Message History (open question 10): only the summoner's own messages and
    the one they replied to / reacted on."""
    return [m for m in msgs if m.author_id == req.user_id or m.id == req.reply_to_id]


def import_notice(count: int, oldest_at: float | None, tz: ZoneInfo) -> str:
    if count == 0 or oldest_at is None:
        return msg.IMPORT_NOTHING
    year = datetime.fromtimestamp(oldest_at, tz).year
    return msg.imported(format_import_count(count), count, year)


# Re-exported: the pipeline's helpers moved to their own modules in round 16; callers and tests
# still import them from here.
__all__ = [
    "BUDGET_STEP_MIN_KEEP",
    "BUDGET_STEP_SECONDS",
    "CLARIFY_DEFAULT",
    "CLARIFY_MAX_PENDING",
    "CLARIFY_TTL_SECONDS",
    "MAX_SELECTED_IDS",
    "TRAILER_KEYS",
    "WINDOW_STEP_SECONDS",
    "ClarifyRegistry",
    "EditThrottle",
    "KeyedLocks",
    "PendingClarify",
    "Pipeline",
    "PipelineConfig",
    "PipelineResult",
    "QueueTimeout",
    "RecallPlan",
    "SelectorError",
    "SelectorOutput",
    "SummonRequest",
    "build_fts_query",
    "clarify_question",
    "continue_clarified",
    "continue_dispute",
    "expand_aliases",
    "extract_json_object",
    "failure_reason",
    "fallback_keywords",
    "format_import_count",
    "fts_term",
    "header_state",
    "import_notice",
    "keyword_hits",
    "keyword_intent",
    "latest_bursts",
    "merge_trailer",
    "message_tokens",
    "parse_header",
    "parse_selector_output",
    "recall_hint",
    "rejudge_hint",
    "resolve_people",
    "should_skip_selector",
    "split_trailer",
    "trailer_id_list",
    "trim_to_budget",
    "trim_to_budget_stable",
    "trim_to_sentence",
    "validate_ids",
    "visible_partial",
    "visible_to",
    "window_since",
]
