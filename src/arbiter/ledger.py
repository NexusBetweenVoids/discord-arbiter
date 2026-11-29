"""Win/loss ledger derived from stored verdicts: ``/record`` and ``/leaderboard``.

No AI calls and no new tables: everything is computed from the ``verdicts`` and ``appeals``
rows the pipeline already writes. The per-guild on/off switch lives in the ``meta`` key/value
table (``ledger:enabled:<guild_id>``); without a row the ``LEDGER_DEFAULT_ENABLED`` setting
applies. The ledger never posts on its own — only in answer to a command.

Rules
-----
* Only verdicts that named a winner who can be matched to one of the verdict's parties count
  (the model's ``winner`` is a display name; it is matched against the snapshot authors and
  the stored member names).
* A verdict and its appeal are one dispute. When the appeal named a (matchable) winner, that
  result replaces the original one — a successful appeal flips the result. An appeal is
  "won" by the appellant when the appeal's winner is the appellant and the original winner
  was not.
* Winner gets a win; every other party in the dispute gets a loss.
* Periods (week = 7 days, month = 30 days) are measured on the original verdict's time.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands

from arbiter.db import Database
from arbiter.output import NO_MENTIONS

if TYPE_CHECKING:
    from arbiter.bot import ArbiterBot

META_KEY = "ledger:enabled:{guild_id}"
PERIODS: dict[str, float | None] = {"week": 7 * 86400.0, "month": 30 * 86400.0, "all": None}
PERIOD_LABEL = {"week": "last 7 days", "month": "last 30 days", "all": "all time"}
LEADERBOARD_SIZE = 10
DISABLED_TEXT = (
    "📒 The ledger is off in this server — an admin can turn it on with `/arbiter ledger on`."
)


# ---------------------------------------------------------------------------
# Per-guild switch
# ---------------------------------------------------------------------------
async def is_enabled(db: Database, guild_id: int, default: bool) -> bool:
    raw = await db.get_meta(META_KEY.format(guild_id=guild_id))
    if raw is None:
        return default
    return raw == "1"


async def set_enabled(db: Database, guild_id: int, enabled: bool) -> None:
    await db.set_meta(META_KEY.format(guild_id=guild_id), "1" if enabled else "0")


# ---------------------------------------------------------------------------
# Computation (pure, given rows)
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class Outcome:
    """One settled dispute: ``winner`` beat ``losers``."""

    at: float
    winner: int
    losers: tuple[int, ...]


@dataclass(slots=True)
class Record:
    user_id: int
    wins: int = 0
    losses: int = 0
    appeals_won: int = 0
    appeals_lost: int = 0
    streak: int = 0  # > 0: current win streak; < 0: current losing streak
    history: list[tuple[float, bool]] = field(default_factory=list, repr=False)

    @property
    def total(self) -> int:
        return self.wins + self.losses


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", name.strip().lstrip("@").strip()).casefold()


def resolve_winner(
    winner: str | None,
    parties: Sequence[int],
    snapshot: Iterable[Mapping[str, Any]],
    members: Mapping[int, tuple[str, str]],
) -> int | None:
    """Map the model's ``winner`` display name to one of ``parties`` (None if ambiguous)."""
    if not winner or not parties:
        return None
    target = _norm(winner)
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


@dataclass(slots=True)
class _Row:
    id: int
    kind: str
    winner: str | None
    parties: list[int]
    snapshot: list[dict[str, Any]]
    created_at: float
    appeal_of: int | None


def settle(
    rows: Sequence[_Row],
    appeals: Sequence[tuple[int, int, int | None]],
    members: Mapping[int, tuple[str, str]],
) -> tuple[list[Outcome], dict[int, tuple[int, int]]]:
    """Return the final outcomes and per-user (appeals won, appeals lost).

    ``appeals`` are ``(verdict_id, appellant_id, result_verdict_id)`` rows.
    """
    by_id = {r.id: r for r in rows}
    resolved = {r.id: resolve_winner(r.winner, r.parties, r.snapshot, members) for r in rows}
    latest_appeal: dict[int, _Row] = {}
    for r in rows:
        if r.kind == "appeal" and r.appeal_of is not None:
            prev = latest_appeal.get(r.appeal_of)
            if prev is None or (r.created_at, r.id) > (prev.created_at, prev.id):
                latest_appeal[r.appeal_of] = r

    outcomes: list[Outcome] = []
    for r in rows:
        if r.kind != "verdict":
            continue
        winner = resolved.get(r.id)
        parties = r.parties
        ap = latest_appeal.get(r.id)
        if ap is not None and resolved.get(ap.id) is not None:
            winner = resolved[ap.id]
            parties = ap.parties or r.parties
        if winner is None:
            continue
        outcomes.append(
            Outcome(r.created_at, winner, tuple(sorted(p for p in set(parties) if p != winner)))
        )

    appeal_stats: dict[int, tuple[int, int]] = {}
    for verdict_id, appellant, result_id in appeals:
        if result_id is None:
            continue  # reserved but never completed
        original, result = by_id.get(verdict_id), by_id.get(result_id)
        if original is None or result is None:
            continue
        new = resolved.get(result_id)
        if new is None:
            continue
        won = new == appellant and resolved.get(verdict_id) != appellant
        w, lost = appeal_stats.get(appellant, (0, 0))
        appeal_stats[appellant] = (w + 1, lost) if won else (w, lost + 1)
    return outcomes, appeal_stats


def tally(
    outcomes: Iterable[Outcome],
    appeal_stats: Mapping[int, tuple[int, int]] | None = None,
) -> dict[int, Record]:
    recs: dict[int, Record] = {}

    def rec(uid: int) -> Record:
        r = recs.get(uid)
        if r is None:
            r = recs[uid] = Record(uid)
        return r

    for o in outcomes:
        w = rec(o.winner)
        w.wins += 1
        w.history.append((o.at, True))
        for loser in o.losers:
            r = rec(loser)
            r.losses += 1
            r.history.append((o.at, False))
    for uid, (won, lost) in (appeal_stats or {}).items():
        r = rec(uid)
        r.appeals_won, r.appeals_lost = won, lost
    for r in recs.values():
        r.history.sort(key=lambda x: x[0])
        streak = 0
        for _, won in reversed(r.history):
            if streak == 0:
                streak = 1 if won else -1
            elif (streak > 0) == won:
                streak += 1 if won else -1
            else:
                break
        r.streak = streak
    return recs


def leaderboard(recs: Mapping[int, Record], n: int = LEADERBOARD_SIZE) -> list[Record]:
    """Top ``n`` by wins; ties broken by fewer losses, then user id (stable)."""
    ranked = [r for r in recs.values() if r.wins > 0]
    ranked.sort(key=lambda r: (-r.wins, r.losses, r.user_id))
    return ranked[:n]


# ---------------------------------------------------------------------------
# DB access (read-only)
# ---------------------------------------------------------------------------
async def load(db: Database, guild_id: int) -> tuple[list[_Row], list[tuple[int, int, int | None]]]:
    rows = await db._fetchall(  # read-only, guild-scoped
        "SELECT id, kind, winner, parties, snapshot, created_at, appeal_of FROM verdicts "
        "WHERE guild_id=? ORDER BY created_at, id",
        (guild_id,),
    )
    out = []
    for r in rows:
        snap = json.loads(r["snapshot"])
        # Only author ids/names are needed for winner matching; drop message text early.
        out.append(
            _Row(
                id=r["id"],
                kind=r["kind"],
                winner=r["winner"],
                parties=[int(p) for p in json.loads(r["parties"])],
                snapshot=[
                    {"author_id": s.get("author_id"), "author": s.get("author")} for s in snap
                ],
                created_at=float(r["created_at"]),
                appeal_of=r["appeal_of"],
            )
        )
    appeals = await db._fetchall(
        "SELECT a.verdict_id, a.user_id, a.result_verdict_id FROM appeals a "
        "JOIN verdicts v ON v.id = a.verdict_id WHERE v.guild_id=?",
        (guild_id,),
    )
    return out, [(a[0], a[1], a[2]) for a in appeals]


async def guild_records(
    db: Database,
    guild_id: int,
    *,
    period: str = "all",
    now: float | None = None,
    names_out: dict[int, str] | None = None,
) -> dict[int, Record]:
    """Per-user records for one guild. ``names_out`` (optional) is filled with the latest
    display name each party had in a verdict snapshot (fallback for /leaderboard)."""
    rows, appeals = await load(db, guild_id)
    if names_out is not None:
        for r in rows:
            for s in r.snapshot:
                if s.get("author_id") is not None and s.get("author"):
                    names_out[int(s["author_id"])] = str(s["author"])
    party_ids = {p for r in rows for p in r.parties}
    members = await db.get_members(guild_id, party_ids)
    outcomes, appeal_stats = settle(rows, appeals, members)
    span = PERIODS[period]
    if span is not None:
        cutoff = (now if now is not None else time.time()) - span
        outcomes = [o for o in outcomes if o.at >= cutoff]
        verdict_time = {r.id: r.created_at for r in rows}
        recent = [a for a in appeals if verdict_time.get(a[0], 0.0) >= cutoff]
        appeal_stats = settle(rows, recent, members)[1]
    return tally(outcomes, appeal_stats)


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------
def plain_name(name: str) -> str:
    """A display name safe to show as plain text (no markdown, no mention syntax)."""
    # Zero-width space after every "@": no mention syntax survives (pings are also off).
    name = discord.utils.escape_markdown(name).replace("@", "@\u200b")
    return re.sub(r"\s+", " ", name).strip()[:40] or "unknown"


def streak_text(streak: int) -> str:
    if streak > 0:
        return f"🔥 {streak} win{'s' if streak != 1 else ''} in a row"
    if streak < 0:
        n = -streak
        return f"{n} loss{'es' if n != 1 else ''} in a row"
    return "no streak"


def record_text(name: str, rec: Record | None) -> str:
    who = plain_name(name)
    if rec is None or (rec.total == 0 and rec.appeals_won == 0 and rec.appeals_lost == 0):
        return f"📒 {who} has no recorded verdicts in this server yet."
    pct = f" ({round(100 * rec.wins / rec.total)}%)" if rec.total else ""
    appeals = rec.appeals_won + rec.appeals_lost
    return (
        f"📒 **{who}** — {rec.wins} W / {rec.losses} L{pct} · "
        f"appeals won {rec.appeals_won}/{appeals} · {streak_text(rec.streak)}"
    )


def leaderboard_text(
    ranked: Sequence[Record], names: Mapping[int, str], period: str = "all"
) -> str:
    title = f"🏆 **Leaderboard** · {PERIOD_LABEL[period]}"
    if not ranked:
        return f"{title}\nNo verdicts with a winner yet."
    lines = [title]
    for i, r in enumerate(ranked, 1):
        name = plain_name(names.get(r.user_id) or f"user {r.user_id}")
        lines.append(f"{i}. {name} — {r.wins} W / {r.losses} L")
    return "\n".join(lines)[:1900]


async def display_names(
    bot: Any, guild: Any, user_ids: Iterable[int], fallback: Mapping[int, str] | None = None
) -> dict[int, str]:
    """Current display names: guild cache, then stored members, then ``fallback``."""
    ids = list(user_ids)
    names: dict[int, str] = {}
    getter = getattr(guild, "get_member", None)
    for uid in ids:
        m = getter(uid) if getter is not None else None
        if m is not None:
            names[uid] = m.display_name
    missing = [u for u in ids if u not in names]
    if missing:
        for uid, (u, d) in (await bot.db.get_members(guild.id, missing)).items():
            if d or u:
                names[uid] = d or u
    for uid in ids:
        if uid not in names and fallback and fallback.get(uid):
            names[uid] = fallback[uid]
    return names


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
def register(bot: ArbiterBot) -> None:
    """Add /record, /leaderboard and /arbiter ledger. Call after ``commands.register``."""
    tree = bot.tree
    default = bot.settings.ledger_default_enabled

    async def enabled(interaction: discord.Interaction) -> bool:
        assert interaction.guild_id is not None  # noqa: S101
        if await is_enabled(bot.db, interaction.guild_id, default):
            return True
        await interaction.response.send_message(
            DISABLED_TEXT, ephemeral=True, allowed_mentions=NO_MENTIONS
        )
        return False

    @tree.command(name="record", description="Wins, losses and streak from Arbiter's verdicts")
    @app_commands.guild_only()
    @app_commands.describe(user="Whose record (default: yours)", private="Only show it to you")
    async def record(
        interaction: discord.Interaction,
        user: discord.Member | None = None,
        private: bool = False,
    ):
        if not await enabled(interaction):
            return
        assert interaction.guild is not None  # noqa: S101
        await interaction.response.defer(ephemeral=private, thinking=True)
        target = user or interaction.user
        recs = await guild_records(bot.db, interaction.guild.id)
        name = getattr(target, "display_name", None) or target.name
        await interaction.edit_original_response(
            content=record_text(name, recs.get(target.id)), allowed_mentions=NO_MENTIONS
        )

    @tree.command(name="leaderboard", description="Top 10 by verdicts won in this server")
    @app_commands.guild_only()
    @app_commands.describe(period="Time span (default: all time)")
    @app_commands.choices(
        period=[
            app_commands.Choice(name="last 7 days", value="week"),
            app_commands.Choice(name="last 30 days", value="month"),
            app_commands.Choice(name="all time", value="all"),
        ]
    )
    async def leaderboard_cmd(
        interaction: discord.Interaction,
        period: app_commands.Choice[str] | None = None,
    ):
        if not await enabled(interaction):
            return
        assert interaction.guild is not None  # noqa: S101
        await interaction.response.defer(thinking=True)
        p = period.value if period is not None else "all"
        seen: dict[int, str] = {}
        recs = await guild_records(bot.db, interaction.guild.id, period=p, names_out=seen)
        ranked = leaderboard(recs)
        names = await display_names(bot, interaction.guild, [r.user_id for r in ranked], seen)
        await interaction.edit_original_response(
            content=leaderboard_text(ranked, names, p), allowed_mentions=NO_MENTIONS
        )

    admin = tree.get_command("arbiter")
    if not isinstance(admin, app_commands.Group):  # pragma: no cover - wiring guard
        raise RuntimeError("register ledger after commands.register")

    @admin.command(name="ledger", description="Turn /record and /leaderboard on/off here")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="on", value="on"),
            app_commands.Choice(name="off", value="off"),
        ]
    )
    async def ledger_toggle(interaction: discord.Interaction, mode: app_commands.Choice[str]):
        perms = interaction.permissions
        if not (getattr(perms, "administrator", False) or getattr(perms, "manage_guild", False)):
            await interaction.response.send_message("Manage Server is required.", ephemeral=True)
            return
        assert interaction.guild_id is not None  # noqa: S101
        on = mode.value == "on"
        await set_enabled(bot.db, interaction.guild_id, on)
        await interaction.response.send_message(
            "📒 Ledger on: `/record` and `/leaderboard` now work in this server."
            if on
            else "📒 Ledger off: `/record` and `/leaderboard` are disabled here.",
            ephemeral=True,
        )
