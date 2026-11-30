"""Per-server personality: the tone of Arbiter's replies (``/arbiter personality``).

``neutral`` is the original voice (no prompt change at all). ``spicy`` and ``roast`` change
only the tone; ``based`` additionally may rule on vibes instead of facts, and must say so in the
verdict. The prompt fragments live in :mod:`arbiter.prompts`; this module only stores the
choice. It lives in the ``meta`` key/value table (``personality:<guild_id>``), like the ledger
switch, so there is no schema change; without a row ``PERSONALITY_DEFAULT`` applies.
"""

from __future__ import annotations

import time
from typing import Final, Literal

from arbiter.db import Database

Personality = Literal["neutral", "spicy", "roast", "based"]
NAMES: Final[tuple[Personality, ...]] = ("neutral", "spicy", "roast", "based")
DEFAULT: Final[Personality] = "neutral"
META_KEY = "personality:{guild_id}"
# When it last changed: verdicts cached before that are not re-served ("(already ruled)"),
# so e.g. a `based` vibes ruling doesn't outlive a switch back to `neutral`.
CHANGED_KEY = "personality:changed:{guild_id}"

# One-line descriptions for the slash-command choices and docs.
DESCRIPTIONS: Final[dict[Personality, str]] = {
    "neutral": "terse referee (original)",
    "spicy": "blunt gamer banter",
    "roast": "spicy + roasts the loser",
    "based": "roast + may rule on vibes",
}


def parse(value: object) -> Personality:
    """Validate a personality name (case/space-insensitive); ``ValueError`` if unknown."""
    v = str(value).strip().lower() if value is not None else ""
    if v not in NAMES:
        raise ValueError(f"personality must be one of {', '.join(NAMES)}")
    return v


async def get(db: Database, guild_id: int, default: Personality = DEFAULT) -> Personality:
    """The server's personality; ``default`` when unset (or an unknown stored value)."""
    raw = await db.get_meta(META_KEY.format(guild_id=guild_id))
    if raw is None:
        return default
    try:
        return parse(raw)
    except ValueError:
        return default


async def set_(db: Database, guild_id: int, value: Personality, now: float | None = None) -> None:
    await db.set_meta(META_KEY.format(guild_id=guild_id), parse(value))
    stamp = time.time() if now is None else now
    await db.set_meta(CHANGED_KEY.format(guild_id=guild_id), repr(stamp))


async def changed_at(db: Database, guild_id: int) -> float | None:
    """When the server's personality was last set (None: never / unreadable)."""
    raw = await db.get_meta(CHANGED_KEY.format(guild_id=guild_id))
    try:
        return float(raw) if raw is not None else None
    except ValueError:
        return None
