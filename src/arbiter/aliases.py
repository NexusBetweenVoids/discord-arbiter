"""Nickname / alias learning, scoped per guild (SPEC §3.7).

Lifecycle:
  heuristic or AI observation -> ``candidate`` -> AI confirm -> ``confirmed``.
  AI reject -> ``rejected``; AI abuse flag (slurs, poisoning, mocking) -> ``abuse`` (never used
  again). There is deliberately no hard-coded blocklist: the AI judges abuse (owner decision).
  Manual ``/alias set`` -> ``manual`` (always wins, AI never touches it).
Only ``confirmed`` and ``manual`` aliases are ever injected into prompts.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, cast

from aiosqlite import Row
from pydantic import BaseModel, Field

from arbiter import messages as msg
from arbiter.db import Database

MAX_ALIAS_LEN = 32
# Manual aliases one member can carry (keeps prompts and /aliases list bounded).
MAX_MANUAL_ALIASES = 10

INJECTABLE = ("confirmed", "manual")

_ALLOWED = re.compile(r"^[\w][\w .'\-]*$", re.UNICODE)
_SPACES = re.compile(r"\s+")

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
    return _SPACES.sub(" ", a).strip().casefold()


def validate_alias(alias: str, ignored: Iterable[str] = ()) -> str | None:
    """Return an error string if the alias is not acceptable, else None."""
    a = _SPACES.sub(" ", unicodedata.normalize("NFKC", alias)).strip()
    if not a:
        return msg.ALIAS_EMPTY
    if len(a) > MAX_ALIAS_LEN:
        return msg.alias_too_long(MAX_ALIAS_LEN)
    if not _ALLOWED.match(a) or "@" in a or "://" in a or a.startswith("<"):
        return msg.ALIAS_BAD_CHARS
    n = normalize(a)
    if n in set(ignored):
        return msg.ALIAS_IGNORED_WORD
    return None


def clean_alias(alias: str) -> str:
    return _SPACES.sub(" ", unicodedata.normalize("NFKC", alias)).strip()


@dataclass(frozen=True, slots=True)
class Candidate:
    alias: str
    user_id: int
    message_id: int
    observer_id: int


_MENTION = re.compile(r"<@!?(\d{5,25})>")


def mentioned_user_ids(text: str) -> list[int]:
    """User ids explicitly @mentioned in raw message text, in order, de-duplicated."""
    return list(dict.fromkeys(int(m) for m in _MENTION.findall(text)))


def has_vocative(text: str) -> bool:
    """Cheap pre-check: does the message address someone by a capitalised token?"""
    t = _MENTION.sub("", text).strip()
    return bool(_VOCATIVE_START.search(t) or _VOCATIVE_END.search(t))


def _is_short_form(token_norm: str, names: Iterable[str]) -> bool:
    """ "al" for "alice", "kimmy" for "kim": shares a 2+ char prefix with one of the names."""
    if len(token_norm) < 2 or " " in token_norm:
        return False
    for n in names:
        first = n.split()[0] if n.split() else ""
        if first and first != token_norm and first[:2] == token_norm[:2]:
            return True
    return False


def extract_candidates(
    *,
    text: str,
    message_id: int,
    author_id: int,
    reply_to_author_id: int | None,
    known_names: Mapping[int, Iterable[str]],
    ignored: Iterable[str] = (),
    mentioned_ids: Iterable[int] = (),
    active_others: Iterable[int] = (),
) -> list[Candidate]:
    """Passive heuristics (no AI); every result is only a *candidate* the AI must confirm.

    1. A reply to X that addresses X by a token that isn't one of X's known names is a
       candidate alias for X ("Al, you're wrong", "nah, Al.").
    2. Without a reply, a vocative ("Al, …") in a message that @mentions exactly one other
       member, or in a conversation where exactly one other member is active, is a candidate
       for that member, but only when the token looks like a short form of one of their names
       ("Al" for Alice). This is deliberately conservative."""
    target: int | None = None
    strict = False
    if reply_to_author_id is not None:
        if reply_to_author_id == author_id:
            return []
        target = reply_to_author_id
    else:
        mentioned = [u for u in dict.fromkeys(mentioned_ids) if u != author_id]
        others = [u for u in dict.fromkeys(active_others) if u != author_id]
        if len(mentioned) == 1:
            target, strict = mentioned[0], True
        elif not mentioned and len(others) == 1:
            target, strict = others[0], True
    if target is None:
        return []
    text = _MENTION.sub("", text).strip()
    ignored_set = set(ignored)
    target_names = {normalize(n) for n in known_names.get(target, ())}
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
        if strict and not _is_short_form(norm, target_names):
            continue
        if validate_alias(token, ignored_set) is not None:
            continue
        out.append(Candidate(token, target, message_id, author_id))
    # De-duplicate
    seen: set[str] = set()
    uniq: list[Candidate] = []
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

    async def candidates_for(
        self, guild_id: int, user_ids: Iterable[int], limit: int = 20
    ) -> list[Row]:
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
    async def apply_ai(  # noqa: C901 - one pass over the feedback kinds
        self,
        guild_id: int,
        result: AliasFeedback,
        *,
        allowed_users: Mapping[str, int],
        allowed_messages: Mapping[str, int],
        message_authors: Mapping[int, int],
        known_names: Mapping[int, Iterable[str]] | None = None,
    ) -> dict[str, int]:
        """Apply AI alias feedback (selector JSON or the arbiter's header). User/message refs
        are resolved through the short-key maps given to the model; anything unknown is ignored.

        A "new" observation may name the message's own author (people introduce or sign
        themselves with nicknames; members may set their own aliases anyway) but never a token
        that is another member's real name. Returns counters for logging."""
        stats = {"confirmed": 0, "rejected": 0, "new": 0, "abuse": 0}
        ignored = await self.db.ignored_words(guild_id)
        names_of = {
            uid: {normalize(n) for n in names if n} for uid, names in (known_names or {}).items()
        }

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
            await self.db.upsert_alias(guild_id, norm, row["alias"], uid, "confirmed", "ai")  # type: ignore[index]
            stats["confirmed"] += 1

        for item in result.new:
            uid = allowed_users.get(item.user)
            mid = allowed_messages.get(item.message_id)
            if uid is None or mid is None:
                continue
            observer = message_authors.get(mid)
            if observer is None:
                continue
            norm = normalize(item.alias)
            if any(norm in ns for other, ns in names_of.items() if other != uid):
                continue
            if validate_alias(item.alias, ignored) is not None:
                continue
            await self.observe(
                guild_id, Candidate(clean_alias(item.alias), uid, mid, observer), "ai"
            )
            stats["new"] += 1
        return stats

    # ------------------------------------------------------------ manual commands
    async def set_manual(
        self,
        guild_id: int,
        user_id: int,
        alias: str,
        *,
        is_member: Callable[[int], bool] | None = None,
    ) -> str | None:
        """``is_member``: whether a user id is still in the guild (the bot's member cache);
        names of people who left don't block an alias. Without it, every known member counts."""
        ignored = await self.db.ignored_words(guild_id)
        err = validate_alias(alias, ignored)
        if err:
            return err
        norm = normalize(alias)
        # Another member's real name is never an alias (no claiming "Bob" for yourself: the
        # model and /recall would mix the two people up). Same rule as for AI observations.
        for uid, names in (await self.db.get_members(guild_id)).items():
            if uid == user_id or (is_member is not None and not is_member(uid)):
                continue
            if norm in {normalize(n) for n in names if n}:
                return msg.alias_is_member_name(clean_alias(alias))
        manual = await self.db.list_aliases(guild_id, ["manual"], [user_id])
        if len(manual) >= MAX_MANUAL_ALIASES and norm not in {r["alias_norm"] for r in manual}:
            return msg.alias_limit(MAX_MANUAL_ALIASES)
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
            return msg.ignore_word_length(MAX_ALIAS_LEN)
        await self.db.add_ignore(guild_id, normalize(w))
        return None


# ---------------------------------------------------------------------------
# Selector alias feedback schema (validated in pipeline.selector)
# ---------------------------------------------------------------------------


class AliasRef(BaseModel):
    alias: str
    user: str


class AliasNew(AliasRef):
    message_id: str


class AliasAbuse(AliasRef):
    reason: str = "other"


class AliasFeedback(BaseModel):
    confirm: list[AliasRef] = Field(default_factory=list[AliasRef])
    reject: list[AliasRef] = Field(default_factory=list[AliasRef])
    new: list[AliasNew] = Field(default_factory=list[AliasNew])
    abuse: list[AliasAbuse] = Field(default_factory=list[AliasAbuse])


MAX_FEEDBACK_ITEMS = 50


def _s(v: Any, n: int) -> str | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int | float | str):
        out = str(v).strip().lstrip("#")
        return out[:n] if out else None
    return None


def parse_alias_feedback(raw: Any) -> AliasFeedback:
    """Lenient parse of the selector's ``aliases`` object. Never raises: ints are coerced to
    strings, long values truncated, malformed items dropped, null/garbage -> empty."""
    if not isinstance(raw, dict):
        return AliasFeedback()
    feedback = cast("dict[str, Any]", raw)
    out: dict[str, list[Any]] = {"confirm": [], "reject": [], "new": [], "abuse": []}
    for key, bucket in out.items():
        items = feedback.get(key)
        if not isinstance(items, list):
            continue
        for item in cast("list[Any]", items)[:MAX_FEEDBACK_ITEMS]:
            if not isinstance(item, dict):
                continue
            it = cast("dict[str, Any]", item)
            alias, user = _s(it.get("alias"), 64), _s(it.get("user"), 16)
            if not alias or not user:
                continue
            if key == "new":
                mid = _s(it.get("message_id"), 16)
                if not mid:
                    continue
                bucket.append(AliasNew(alias=alias, user=user, message_id=mid))
            elif key == "abuse":
                reason = _s(it.get("reason"), 40) or "other"
                bucket.append(AliasAbuse(alias=alias, user=user, reason=reason))
            else:
                bucket.append(AliasRef(alias=alias, user=user))
    return AliasFeedback(**out)


def format_alias_list(
    rows: Iterable[Row],
    names: Mapping[int, str],
    *,
    max_lines: int = 15,
    per_member: int = 8,
    max_chars: int = 1900,
) -> str:
    """Compact `/aliases list` output, grouped by member, capped (lines, aliases per member
    and characters: it must always fit in one Discord message)."""
    grouped: dict[int, list[str]] = defaultdict(list)
    for r in rows:
        mark = "" if r["status"] == "confirmed" else " ✎"
        grouped[r["user_id"]].append(f"{r['alias']}{mark}")
    if not grouped:
        return msg.NO_ALIASES
    lines: list[str] = []
    items = sorted(grouped.items(), key=lambda kv: names.get(kv[0], "").casefold())
    footer = "✎ = set manually"
    budget = max_chars - len(footer) - 40  # room for the footer and a "…and N more" line
    shown = 0
    for uid, unsorted in items[:max_lines]:
        al = sorted(unsorted)
        extra = f" (+{len(al) - per_member} more)" if len(al) > per_member else ""
        line = f"**{names.get(uid, 'unknown member')}**: {', '.join(al[:per_member])}{extra}"
        if sum(len(x) + 1 for x in lines) + len(line) > budget:
            break
        lines.append(line)
        shown += 1
    if len(items) > shown:
        lines.append(f"…and {len(items) - shown} more members.")
    lines.append(footer)
    return "\n".join(lines)
