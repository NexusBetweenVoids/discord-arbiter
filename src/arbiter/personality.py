"""Per-server personality: the tone of Arbiter's replies (``/arbiter personality``).

``neutral`` is the original voice (no prompt change at all). ``spicy`` and ``roast`` change
only the tone; ``based`` additionally may rule on vibes instead of facts, and must say so in the
verdict. The prompt fragments live in :mod:`arbiter.prompts`; this module only stores the
choice. It lives in the ``meta`` key/value table (``personality:<guild_id>``), like the ledger
switch, so there is no schema change; without a row ``PERSONALITY_DEFAULT`` applies.
"""

from __future__ import annotations

from typing import Final, Literal

from arbiter.db import Database

Personality = Literal["neutral", "spicy", "roast", "based"]
NAMES: Final[tuple[Personality, ...]] = ("neutral", "spicy", "roast", "based")
DEFAULT: Final[Personality] = "neutral"
META_KEY = "personality:{guild_id}"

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


async def set_(db: Database, guild_id: int, value: Personality) -> None:
    await db.set_meta(META_KEY.format(guild_id=guild_id), parse(value))
