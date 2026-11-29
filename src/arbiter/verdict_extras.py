"""Verdict extras for the VERDICT_BUTTONS feature (Discord-free).

* A short hidden reason ("why") the arbiter writes into its line-1 JSON header when the
  feature is on. It is filtered like any reply text and stored with the verdict, so the
  "Why?" button never needs another AI call.
* Which verdict messages carry buttons, who summoned them and until when the buttons live
  (for the 🗑 permission check and the expiry sweep).

Everything lives in the existing ``meta`` key/value table: no schema migration.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from arbiter.db import Database
from arbiter.output import Limits, filter_output

REASON_PREFIX = "verdict_why:"
BUTTONS_PREFIX = "verdict_buttons:"
REASON_LIMITS = Limits(1, 200)

WHY_PROMPT = """\
WHY FIELD (header only): when "kind" is "verdict", add a "why" field to the line-1 JSON
header: the deciding reason in at most 20 words, plain text, no ids, no links, no mentions, e.g.
{"kind":"verdict","winner":"Kim","why":"Kim cited the actual rule; Bob only repeated himself."}
It is shown privately on request. Never put "why" anywhere but the header."""


def reason_from_header(
    header: Mapping[str, Any] | None,
    *,
    names: Mapping[int, str] | None = None,
    internal_ids: Iterable[str] = (),
) -> str | None:
    """The header's "why", through the same output filter as any reply (no mentions, no
    links, no internal ids, one line ≤200 chars). None when absent or empty."""
    raw = (header or {}).get("why")
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = filter_output(
        raw, REASON_LIMITS, names=names, internal_ids=internal_ids, final=True
    ).strip()
    return text or None


async def save_reason(db: Database, verdict_id: int, reason: str | None) -> None:
    if reason:
        await db.set_meta(f"{REASON_PREFIX}{verdict_id}", reason)


async def get_reason(db: Database, verdict_id: int) -> str | None:
    return await db.get_meta(f"{REASON_PREFIX}{verdict_id}")


@dataclass(frozen=True, slots=True)
class ButtonState:
    verdict_id: int
    summoner_id: int | None
    until: float


async def track_buttons(db: Database, verdict_id: int, summoner_id: int, until: float) -> None:
    await db.set_meta(
        f"{BUTTONS_PREFIX}{verdict_id}", json.dumps({"by": summoner_id, "until": until})
    )


async def get_buttons(db: Database, verdict_id: int) -> ButtonState | None:
    raw = await db.get_meta(f"{BUTTONS_PREFIX}{verdict_id}")
    return _parse_state(verdict_id, raw)


async def untrack_buttons(db: Database, verdict_id: int) -> None:
    await db.delete_meta(f"{BUTTONS_PREFIX}{verdict_id}")


async def expired_buttons(db: Database, now: float, limit: int = 100) -> list[ButtonState]:
    out: list[ButtonState] = []
    for key, value in await db.meta_with_prefix(BUTTONS_PREFIX):
        try:
            vid = int(key[len(BUTTONS_PREFIX) :])
        except ValueError:
            continue
        st = _parse_state(vid, value)
        if st is not None and st.until <= now:
            out.append(st)
            if len(out) >= limit:
                break
    return out


def _parse_state(verdict_id: int, raw: str | None) -> ButtonState | None:
    if not raw:
        return None
    try:
        d = json.loads(raw)
        by = d.get("by")
        return ButtonState(verdict_id, int(by) if by is not None else None, float(d["until"]))
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
