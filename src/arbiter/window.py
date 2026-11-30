"""Candidate window (SPEC §4.1): recent bursts, token budgets and cache-friendly cut points."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from typing import Literal

from arbiter import prompts
from arbiter.db import StoredMessage
from arbiter.recall import recall_hint, rejudge_hint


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


def recent_slice(
    window: Sequence[StoredMessage], *, max_msgs: int, max_tokens: int
) -> list[StoredMessage]:
    """The newest messages of a chronological ``window``: at most ``max_msgs`` messages and
    ``max_tokens`` tokens (cache-friendly cut, see :func:`trim_to_budget_stable`)."""
    if max_msgs <= 0 or max_tokens <= 0 or not window:
        return []
    newest_first = list(reversed(window))[:max_msgs]
    return trim_to_budget_stable(newest_first, max_tokens)


# ---------------------------------------------------------------------------- question scope
# Cheap, deterministic check (no AI) of what a mention needs from the chat (SPEC §4.1):
#   "general": a standalone question ("what's the capital of France?") -> a tiny tone slice;
#   "chat":    a question that refers to the conversation -> a bounded recent slice;
#   None:      anything else (verdicts, vague or bare summons) -> the normal selector path.
# It errs towards "chat"/None: a false "general" would answer without the context it needed,
# while a false "chat" only costs the bounded slice. Past-tense auxiliaries (was, did …),
# I/me/you and chat things (link, video, plan …) all count as references to the chat.
Scope = Literal["general", "chat"]

_WORD = re.compile(r"[a-z0-9]+")
_QUESTION_STARTS = frozenset(
    """what who whom whose when where why how which is are am was were do does did can could
    should would will shall may might has have had explain define tell give name list
    translate calculate convert describe""".split()
)
# Words that ask for a ruling or a comparison: the selector/arbiter must see the dispute.
_VERDICT_WORDS = frozenset(
    """right wrong correct incorrect judge judging judgement judgment rule ruling rules settle
    verdict won win wins winner winning lose loses lost loser argument arguing argue argued
    debate debating fight fighting dispute side sides fault agree agrees disagree disagrees
    better worse best worst vs versus true false think thoughts opinion""".split()
)
# Catch-up questions ("what did I miss?", "what's going on?") are summaries in disguise.
_CATCHUP_WORDS = frozenset("miss missed happen happened happening going catch news".split())
# Words that point into the conversation (people, earlier messages, "this", "we" …).
_CHAT_WORDS = frozenset(
    """this that these those it its they them their theirs he him his she her hers above
    earlier before previous previously recent recently last said say says saying mean meant
    means chat conversation convo thread discussion discussing discussed talking talked talk
    here we us our ours guys everyone anyone someone somebody anybody everybody people yall
    lol message messages i me my mine you your yours posted post sent send shared share
    mentioned brought asked linked pinged link links video clip pic pics picture image meme
    joke plan plans poll vote score game match meeting raid stream tonight tomorrow yesterday
    was were did had""".split()
)
# "can you explain …" is a request to the bot, not a reference to someone in the chat.
_TO_THE_BOT = re.compile(r"\b(?:can|could|would|will|do)\s+you\b")
_DISCORD_REF = re.compile(r"<[@#][!&]?\d+>")
_MIN_GENERAL_WORDS = 3


def question_scope(
    text: str, *, people: Iterable[Iterable[str]] = (), replying: bool = False
) -> Scope | None:
    """Classify a summon's text: "general", "chat" or None (see the comment above).
    ``people``: the names (display name, username …) of each person in the chat."""
    t = text.strip().replace("’", "'").casefold()
    words = _WORD.findall(t)
    if len(words) < _MIN_GENERAL_WORDS:
        return None
    if _VERDICT_WORDS.intersection(words) or _CATCHUP_WORDS.intersection(words):
        return None
    if rejudge_hint(t) or recall_hint(t) is not None:
        return None
    if not (t.endswith("?") or words[0] in _QUESTION_STARTS):
        return None
    named = sum(1 for names in people if any(_names_in(t, n) for n in names))
    if named >= 2:
        return None  # "Kim or Bob?": two people side by side reads as a dispute
    chat_words = _WORD.findall(_TO_THE_BOT.sub(" ", t))
    if replying or named or _DISCORD_REF.search(text) or _CHAT_WORDS.intersection(chat_words):
        return "chat"
    return "general"


def _names_in(text: str, name: str) -> bool:
    n = name.strip().casefold()
    return len(n) >= 3 and re.search(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", text) is not None
