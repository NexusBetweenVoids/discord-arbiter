"""Nickname / alias learning, scoped per guild (SPEC §3.7).

Lifecycle:
  heuristic or AI observation -> ``candidate`` -> AI confirm (+ >=2 distinct observers)
  -> ``confirmed``. AI reject -> ``rejected``; AI abuse flag -> ``abuse`` (never used again).
  Manual ``/alias set`` -> ``manual`` (always wins, AI never touches it).
Only ``confirmed`` and ``manual`` aliases are ever injected into prompts.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from pydantic import BaseModel, Field

from arbiter.db import Database

MAX_ALIAS_LEN = 32
MIN_OBSERVERS_FOR_CONFIRM = 2

INJECTABLE = ("confirmed", "manual")

_ALLOWED = re.compile(r"^[\w][\w .'\-]*$", re.UNICODE)
_SPACES = re.compile(r"\s+")

# Small built-in blocklist: insults that must never become someone's "name". The AI abuse flag
# catches the rest (slurs in any language, mocking nicknames).
BLOCKLIST = frozenset(
    {
        "idiot",
        "moron",
        "loser",
        "stupid",
        "dumbass",
        "retard",
        "retarded",
        "fag",
        "faggot",
        "nigger",
        "nigga",
        "tranny",
        "whore",
        "slut",
        "cunt",
        "bitch",
        "twat",
        "spastic",
        "spaz",
        "simp",
    }
)

# Capitalised words that start sentences or are interjections, never nicknames.
STOPWORDS = frozenset(
    """
    i im i'm yes yeah yep yup no nope nah ok okay oki k lol lmao lmfao rofl omg wtf bruh bro
    dude man mate guys guy hey hi hello yo oi sure well so but and or then thanks thx ty pls
    please sorry true false right wrong what why how when where who which nice cool damn dang
    wait hmm hm uh um oh ah ugh nope agreed exactly literally actually anyway also maybe idk
    idc tbh imo imho fr ngl gg wp rip same mood facts cap based fine good great sir madam
    the a an this that these those it its you your u ur we they he she him her them me my
    listen look see lets let's come stop go dear babe honey everyone everybody all yall y'all
    """.split()
)

_VOCATIVE_START = re.compile(
    r"^\s*(?:(?:hey|hi|yo|oi|ok|okay|listen|look|sorry|thanks|dude|no|yes|lol|nah|bruh)[,!]?\s+)?"
    r"((?:the\s+)?[A-Z][\w'\-]{1,20}(?:\s+[A-Z][\w'\-]{1,20})?)\s*[,:!]\s*\S"
)
_VOCATIVE_END = re.compile(
    r"[,]\s*((?:the\s+)?[A-Z][\w'\-]{1,20}(?:\s+[A-Z][\w'\-]{1,20})?)\s*[.!?]*\s*$"
)


def normalize(alias: str) -> str:
    a = unicodedata.normalize("NFKC", alias)
    a = _SPACES.sub(" ", a).strip().casefold()
    return a


def validate_alias(alias: str, ignored: Iterable[str] = ()) -> str | None:
    """Return an error string if the alias is not acceptable, else None."""
    a = _SPACES.sub(" ", unicodedata.normalize("NFKC", alias)).strip()
    if not a:
        return "Alias is empty."
    if len(a) > MAX_ALIAS_LEN:
        return f"Alias is longer than {MAX_ALIAS_LEN} characters."
    if not _ALLOWED.match(a) or "@" in a or "://" in a or a.startswith("<"):
        return "Alias may only contain letters, digits, spaces and . ' - _"
    n = normalize(a)
    if n in BLOCKLIST or any(tok in BLOCKLIST for tok in n.split()):
        return "That alias is not allowed."
    if n in set(ignored):
        return "That word is on this server's alias ignore list."
    return None


def clean_alias(alias: str) -> str:
    return _SPACES.sub(" ", unicodedata.normalize("NFKC", alias)).strip()


@dataclass(frozen=True, slots=True)
class Candidate:
    alias: str
    user_id: int
    message_id: int
    observer_id: int


def extract_candidates(
    *,
    text: str,
    message_id: int,
    author_id: int,
    reply_to_author_id: int | None,
    known_names: Mapping[int, Iterable[str]],
    ignored: Iterable[str] = (),
) -> list[Candidate]:
    """Passive heuristic (no AI): a reply to X that addresses X by a token that isn't one of
    X's known names is a candidate alias for X. Examples: "Al, you're wrong", "nah, Al."."""
    if reply_to_author_id is None or reply_to_author_id == author_id:
        return []
    ignored_set = set(ignored)
    target_names = {normalize(n) for n in known_names.get(reply_to_author_id, ())}
    # Tokens that are anyone's real name are not new aliases.
    all_names = {normalize(n) for names in known_names.values() for n in names}
    out: list[Candidate] = []
    for rx in (_VOCATIVE_START, _VOCATIVE_END):
        m = rx.search(text)
        if not m:
            continue
        token = clean_alias(m.group(1))
        norm = normalize(token)
        first = norm.split()[0]
        if first in STOPWORDS and not norm.startswith("the "):
            continue
        if norm in STOPWORDS or norm in target_names or norm in all_names:
            continue
        if validate_alias(token, ignored_set) is not None:
            continue
        out.append(Candidate(token, reply_to_author_id, message_id, author_id))
    # De-duplicate
    seen: set[str] = set()
    uniq = []
    for c in out:
        if normalize(c.alias) not in seen:
            seen.add(normalize(c.alias))
            uniq.append(c)
    return uniq


class AliasStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def observe(self, guild_id: int, cand: Candidate, source: str = "heuristic") -> None:
        ignored = await self.db.ignored_words(guild_id)
        if validate_alias(cand.alias, ignored) is not None:
            return
        norm = normalize(cand.alias)
        existing = await self.db.get_alias(guild_id, norm, cand.user_id)
        if existing is not None and existing["status"] in ("manual", "rejected", "abuse"):
            return
        await self.db.add_alias_observation(
            guild_id, norm, cand.user_id, cand.message_id, cand.observer_id, source
        )
        if existing is None:
            await self.db.upsert_alias(
                guild_id, norm, cand.alias, cand.user_id, "candidate", source
            )

    async def candidates_for(self, guild_id: int, user_ids: Iterable[int], limit: int = 20) -> list:
        rows = await self.db.list_aliases(guild_id, ["candidate"], user_ids)
        return list(rows)[:limit]

    async def injectable(self, guild_id: int, user_ids: Iterable[int]) -> dict[int, list[str]]:
        ignored = await self.db.ignored_words(guild_id)
        out: dict[int, list[str]] = defaultdict(list)
        for r in await self.db.list_aliases(guild_id, INJECTABLE, user_ids):
            if r["alias_norm"] not in ignored:
                out[r["user_id"]].append(r["alias"])
        return dict(out)

    async def all_injectable(self, guild_id: int) -> dict[int, list[str]]:
        ignored = await self.db.ignored_words(guild_id)
        out: dict[int, list[str]] = defaultdict(list)
        for r in await self.db.list_aliases(guild_id, INJECTABLE):
            if r["alias_norm"] not in ignored:
                out[r["user_id"]].append(r["alias"])
        return dict(out)

    # ------------------------------------------------------------ AI validation (piggybacked)
    async def apply_ai(
        self,
        guild_id: int,
        result: AliasFeedback,
        *,
        allowed_users: Mapping[str, int],
        allowed_messages: Mapping[str, int],
        message_authors: Mapping[int, int],
    ) -> dict[str, int]:
        """Apply selector alias feedback. User/message refs are resolved through the short-key
        maps given to the model; anything unknown is ignored. Returns counters for logging."""
        stats = {"confirmed": 0, "rejected": 0, "new": 0, "abuse": 0}
        ignored = await self.db.ignored_words(guild_id)

        async def _status(alias: str, ukey: str) -> tuple[str, int, object] | None:
            uid = allowed_users.get(ukey)
            if uid is None:
                return None
            norm = normalize(alias)
            row = await self.db.get_alias(guild_id, norm, uid)
            return norm, uid, row

        for item in result.abuse:
            got = await _status(item.alias, item.user)
            if got is None:
                continue
            norm, uid, row = got
            if row is not None and row["status"] == "manual":  # type: ignore[index]
                continue
            await self.db.upsert_alias(
                guild_id, norm, clean_alias(item.alias)[:64], uid, "abuse", "ai"
            )
            stats["abuse"] += 1

        for item in result.reject:
            got = await _status(item.alias, item.user)
            if got is None or got[2] is None:
                continue
            norm, uid, row = got
            if row["status"] in ("candidate", "confirmed"):  # type: ignore[index]
                await self.db.upsert_alias(guild_id, norm, row["alias"], uid, "rejected", "ai")  # type: ignore[index]
                stats["rejected"] += 1

        for item in result.confirm:
            got = await _status(item.alias, item.user)
            if got is None or got[2] is None:
                continue
            norm, uid, row = got
            if row["status"] != "candidate":  # type: ignore[index]
                continue
            if await self.db.distinct_observers(guild_id, norm, uid) >= MIN_OBSERVERS_FOR_CONFIRM:
                await self.db.upsert_alias(guild_id, norm, row["alias"], uid, "confirmed", "ai")  # type: ignore[index]
                stats["confirmed"] += 1

        for item in result.new:
            uid = allowed_users.get(item.user)
            mid = allowed_messages.get(item.message_id)
            if uid is None or mid is None:
                continue
            observer = message_authors.get(mid)
            if observer is None or observer == uid:
                continue
            if validate_alias(item.alias, ignored) is not None:
                continue
            await self.observe(
                guild_id, Candidate(clean_alias(item.alias), uid, mid, observer), "ai"
            )
            stats["new"] += 1
        return stats

    # ------------------------------------------------------------ manual commands
    async def set_manual(self, guild_id: int, user_id: int, alias: str) -> str | None:
        ignored = await self.db.ignored_words(guild_id)
        err = validate_alias(alias, ignored)
        if err:
            return err
        await self.db.upsert_alias(
            guild_id, normalize(alias), clean_alias(alias), user_id, "manual", "manual"
        )
        return None

    async def remove(self, guild_id: int, user_id: int, alias: str) -> bool:
        norm = normalize(alias)
        row = await self.db.get_alias(guild_id, norm, user_id)
        if row is None:
            return False
        # Keep a tombstone so heuristics don't re-learn a removed alias.
        await self.db.delete_alias(guild_id, norm, user_id)
        await self.db.upsert_alias(guild_id, norm, row["alias"], user_id, "rejected", "manual")
        return True

    async def ignore(self, guild_id: int, word: str) -> str | None:
        w = clean_alias(word)
        if not w or len(w) > MAX_ALIAS_LEN:
            return f"Word must be 1–{MAX_ALIAS_LEN} characters."
        await self.db.add_ignore(guild_id, normalize(w))
        return None


# ---------------------------------------------------------------------------
# Selector alias feedback schema (validated in pipeline.selector)
# ---------------------------------------------------------------------------


class AliasRef(BaseModel):
    alias: str = Field(max_length=64)
    user: str = Field(max_length=16)


class AliasNew(AliasRef):
    message_id: str = Field(max_length=16)


class AliasAbuse(AliasRef):
    reason: str = Field(default="other", max_length=40)


class AliasFeedback(BaseModel):
    confirm: list[AliasRef] = Field(default_factory=list, max_length=50)
    reject: list[AliasRef] = Field(default_factory=list, max_length=50)
    new: list[AliasNew] = Field(default_factory=list, max_length=50)
    abuse: list[AliasAbuse] = Field(default_factory=list, max_length=50)


def format_alias_list(rows: Iterable, names: Mapping[int, str], *, max_lines: int = 15) -> str:
    """Compact `/aliases list` output, grouped by member, capped."""
    grouped: dict[int, list[str]] = defaultdict(list)
    for r in rows:
        mark = "" if r["status"] == "confirmed" else " ✎"
        grouped[r["user_id"]].append(f"{r['alias']}{mark}")
    if not grouped:
        return "No known aliases yet."
    lines = []
    items = sorted(grouped.items(), key=lambda kv: names.get(kv[0], "").casefold())
    for uid, al in items[:max_lines]:
        lines.append(f"**{names.get(uid, 'unknown member')}**: {', '.join(sorted(al))}")
    if len(items) > max_lines:
        lines.append(f"…and {len(items) - max_lines} more members.")
    lines.append("✎ = set manually")
    return "\n".join(lines)
