"""Who a verdict is about: matching the model's display names to the verdict's parties, who
it went against, and who may appeal it (owner decision 2026-11-30, open question 6).

* ``parties`` are the authors of the messages a verdict was based on — the people in the
  dispute, but also anyone who chimed in.
* ``losers`` are the parties the verdict went against. The arbiter names them in its header
  (``"losers": [...]``); they are stored with the verdict (schema v8). When the header has
  none (or none can be matched), everyone but the matched winner counts as a loser. ``[]``
  means no clear loser (no matchable winner either, e.g. a split call).
* Only the losers may appeal; with no clear loser, every party may. Verdicts stored before
  schema v8 have ``losers = None`` and are derived the same way from their winner.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, cast

from arbiter.records import VerdictRecord


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", name.strip().lstrip("@").strip()).casefold()


def resolve_name(
    name: str | None,
    parties: Sequence[int],
    snapshot: Iterable[Mapping[str, Any]],
    members: Mapping[int, tuple[str, str]],
) -> int | None:
    """Map a display name from the model (winner, loser) to one of ``parties`` (None if it
    matches nobody or is ambiguous)."""
    if not name or not parties:
        return None
    target = _norm(name)
    if not target or target in ("null", "none"):
        return None
    names: dict[int, set[str]] = {p: set() for p in parties}
    for s in snapshot:
        uid = s.get("author_id")
        if uid in names and s.get("author"):
            names[uid].add(_norm(str(s["author"])))
    for uid in parties:
        for n in members.get(uid, ("", "")):
            if n:
                names[uid].add(_norm(n))
    exact = [uid for uid, ns in names.items() if target in ns]
    if len(exact) == 1:
        return exact[0]
    if exact:
        return None
    # "Kim (the pineapple side)" → a party whose name appears as a whole word.
    loose = [
        uid
        for uid, ns in names.items()
        if any(n and re.search(rf"(?<!\w){re.escape(n)}(?!\w)", target) for n in ns)
    ]
    return loose[0] if len(loose) == 1 else None


def _names(raw: Any) -> list[str] | None:
    """The header's ``losers`` as a list of names (None when absent or malformed)."""
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list):
        items = cast("list[Any]", raw)
        return [str(x) for x in items if isinstance(x, str | int)]
    return None


def verdict_losers(
    winner: str | None,
    raw_losers: Any,
    parties: Sequence[int],
    snapshot: Iterable[Mapping[str, Any]],
) -> list[int]:
    """The parties a verdict went against (see the module docstring)."""
    snapshot = list(snapshot)
    winner_id = resolve_name(winner, parties, snapshot, {})
    names = _names(raw_losers)
    if names:
        ids = {resolve_name(n, parties, snapshot, {}) for n in names}
        found = sorted(i for i in ids if i is not None and i != winner_id)
        if found:
            return found
    if winner_id is None:
        return []
    return sorted(p for p in set(parties) if p != winner_id)


def losers_of(v: VerdictRecord) -> list[int]:
    """Stored losers, or (verdicts before schema v8) derived from the winner."""
    if v.losers is not None:
        return list(v.losers)
    return verdict_losers(v.winner, None, v.parties, v.snapshot)


def may_appeal(v: VerdictRecord, user_id: int) -> bool:
    """Only someone the verdict went against; with no clear loser, any party."""
    losers = losers_of(v)
    return user_id in (losers or v.parties)
