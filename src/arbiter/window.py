"""Candidate window (SPEC §4.1): recent bursts, token budgets and cache-friendly cut points."""

from __future__ import annotations

import math
from collections.abc import Sequence

from arbiter import prompts
from arbiter.db import StoredMessage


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
