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
    to the first gap > ``gap_seconds`` once at least ``min_messages`` are collected.

    A gap doesn't end the conversation when someone picked it up again: a message after the gap
    is a Discord reply to one in the burst right before it."""
    msgs = list(window)
    if not msgs:
        return []
    # Start of every burst (the message after each long gap).
    starts = [
        i for i in range(1, len(msgs)) if msgs[i].created_at - msgs[i - 1].created_at > gap_seconds
    ]
    replied_to: set[int] = set()
    done = len(msgs)  # replies from here on are in replied_to
    for n in range(len(starts) - 1, -1, -1):
        start = starts[n]
        replied_to.update(r for m in msgs[start:done] if (r := m.reply_to_id) is not None)
        done = start
        before = msgs[starts[n - 1] if n else 0 : start]
        if len(msgs) - start >= min_messages and not any(m.id in replied_to for m in before):
            return msgs[start:]
    return msgs


def merge_messages(*parts: Iterable[StoredMessage]) -> list[StoredMessage]:
    """The messages of all ``parts``, once each, in chronological order."""
    by_id = {m.id: m for part in parts for m in part}
    return sorted(by_id.values(), key=lambda m: (m.created_at, m.id))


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


# ---------------------------------------------------------------------------- ruling requests
# Arbiter answers by default (SPEC §4.1): a verdict needs the summoner to ask for one. These
# patterns only recognise the unmistakable wordings; they are deliberately not a complete list.
# Anything else goes to the model, whose decision to rule is then checked against the request
# alone (Pipeline.asks_for_ruling), so other wordings and languages work without growing this.
_POLITE = (
    r"(?:(?:please|pls|plz|hey|hi|ok|okay|so|now|just|and|but|arbiter|(?:can|could|would|will)\s+"
    r"(?:you|u))[\s,:!]+)*"
)
_THIS = r"(?:this|that|it|us|these|here|the|my|our|his|her|their)\b"
_DISPUTE = r"(?:argument|debate|dispute|discussion|fight|beef|bet)"
_ASK_END = r"(?=\s*(?:$|[?!.,;:…]))"
_RULING = re.compile(
    # "judge this", "settle it", "rule on the pizza thing", "rate his take" (as an instruction)
    rf"(?:^|[.!?;,\n—]\s*){_POLITE}(?:(?:re-?)?judge|settle|arbitrate|rule\s+on)\s+{_THIS}"
    rf"|(?:^|[.!?;,\n—]\s*){_POLITE}rate\s+(?:[\w'’]+\s+){{1,3}}"
    r"(?:claim|take|argument|point|logic|opinion|reasoning)\b"
    r"|\byour\s+(?:verdict|ruling)\b|\ba\s+(?:verdict|ruling)\s*,?\s*(?:please|pls|plz)\b"
    r"|\b(?:give|need|want|get)\s+(?:(?:me|us)\s+)?(?:a|your)\s+(?:verdict|ruling)\b"
    r"|^\s*(?:verdict|ruling)\b"
    r"|\bpick\s+a\s+(?:winner|side)\b"
    # "who's right?", "who is right about X", but not "who is right for the job" / "right-handed"
    r"|\bwho(?:'s|\s+is|\s+was|s)\s+(?:actually\s+|really\s+)?(?:right|correct)"
    rf"(?:{_ASK_END}|\s+(?:about|regarding|between|or|and|then|now|tho|though|again|please|pls)\b"
    rf"|\s+(?:here|on\s+(?:this|that|it)|in\s+(?:this|that|the\s+{_DISPUTE}))\b)"
    r"|\bwho(?:'s|\s+is|\s+was|s)\s+(?:in\s+the\s+(?:right|wrong)|at\s+fault|to\s+blame)\b"
    rf"|\bwho\s+(?:won|wins)(?:\s+(?:this|that|it|here|now))?(?:\s+one)?{_ASK_END}"
    rf"|\bwho\s+(?:won|wins)\s+(?:the|this|that|their|our)\s+(?:[^\s?.!]+\s+){{0,6}}{_DISPUTE}\b"
    r"|\bwhose\s+fault\b",
    re.IGNORECASE,
)


def ruling_request(text: str) -> bool:
    """The text unmistakably asks for a ruling ("who's right?", "settle this", "rate his take")."""
    return bool(_RULING.search(text.strip().replace("’", "'")))


# ---------------------------------------------------------------------------- question scope
# Only used when QUESTION_TONE_MSGS is set (off by default: guessing that a question needs no
# chat cut off context it did need). Cheap, deterministic check (no AI) of what a mention needs:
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
