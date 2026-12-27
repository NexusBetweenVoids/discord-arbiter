"""Recall helpers (SPEC §4.6): the planner's output, local hints and safe FTS5 queries."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, Literal, cast

from pydantic import BaseModel, Field, field_validator

from arbiter.aliases import normalize


class RecallPlan(BaseModel):
    keywords: list[str] = Field(default_factory=list)
    phrases: list[str] = Field(default_factory=list)
    date_from: str | None = None
    date_to: str | None = None
    authors: list[str] = Field(default_factory=list)
    # The planner, which sees the question and member names but no messages, says it is about
    # this chat. An
    # automatic search (Pipeline.search_history) needs that; /recall itself doesn't.
    about_chat: bool = False

    @field_validator("about_chat", mode="before")
    @classmethod
    def _flag(cls, v: Any) -> bool:
        return v is True

    @field_validator("keywords", "phrases", "authors", mode="before")
    @classmethod
    def _strs(cls, v: Any) -> list[str]:
        if v is None:
            return []
        if not isinstance(v, list):
            raise ValueError("expected a list")
        items = cast("list[Any]", v)
        return [str(x)[:60] for x in items if isinstance(x, str | int) and str(x).strip()][:16]

    @field_validator("date_from", "date_to", mode="before")
    @classmethod
    def _date(cls, v: Any) -> str | None:
        if v in (None, "", "null"):
            return None
        try:
            datetime.strptime(str(v)[:10], "%Y-%m-%d")
        except ValueError:
            return None
        return str(v)[:10]


_FTS_STRIP = re.compile(r"[^\w\s'\-]", re.UNICODE)
_QUERY_STOP = frozenset(
    """a an the and or but of in on at to for with about from by is are was were be been did do
    does what who whom when where why how which that this these those we us our you your they
    them their he she it his her its i me my first last time ever argue argued argument
    mention mentioned talk talked say said discuss discussed happen happened someone anyone
    somebody anybody everyone people suggest suggested""".split()
)

_RECALL_FIRST = re.compile(
    r"(?i)\b(?:when\s+(?:did|was|were)\b.{0,40}?\bfirst|who\s+(?:first|was\s+the\s+first)"
    r"|first\s+(?:time|mention(?:ed)?|brought\s+up|said|suggested))\b"
)
_RECALL_LAST = re.compile(
    r"(?i)\b(?:when\s+was\s+the\s+last\s+time|last\s+time\s+(?:we|someone|anyone|\w+)\b"
    r"|did\s+(?:anyone|anybody|someone|we|\w+)\s+ever|(?:has|have)\s+(?:anyone|anybody|we)\s+"
    r"ever|ever\s+(?:said|mentioned|talked|argued))"
)


_REJUDGE = re.compile(
    r"(?i)\b(?:re-?judge|re-?rule|rule\s+again|judge\s+(?:it|this|that)?\s*again|reconsider"
    r"|re-?evaluate|who\s+(?:won|wins|is\s+right|was\s+right)|are\s+you\s+sure"
    r"|(?:that's|thats|that\s+is)\s+wrong|change\s+(?:your|the)\s+(?:verdict|ruling|mind))"
)


def rejudge_hint(text: str) -> bool:
    """Does a follow-up on a verdict ask for a new ruling (vs. a question about it)?"""
    return bool(_REJUDGE.search(text))


def recall_hint(text: str) -> Literal["first", "last"] | None:
    """Cheap local hint (no AI) that a question is about the channel's past: "first" for
    when-did-someone-first / who-first questions, "last" for last-time / did-anyone-ever."""
    if _RECALL_FIRST.search(text):
        return "first"
    if _RECALL_LAST.search(text):
        return "last"
    return None


def fts_term(term: str, *, prefix: bool) -> str | None:
    t = _FTS_STRIP.sub(" ", term).strip()
    t = re.sub(r"\s+", " ", t)
    if not t or len(t) < 2:
        return None
    quoted = '"' + t.replace('"', '""') + '"'
    return quoted + ("*" if prefix and " " not in t else "")


def build_fts_query(keywords: Iterable[str], phrases: Iterable[str] = ()) -> str | None:
    """Build a safe FTS5 MATCH expression: quoted terms OR-ed together (no user operators)."""
    terms: list[str] = []
    for k in keywords:
        q = fts_term(k, prefix=True)
        if q and q not in terms:
            terms.append(q)
    for p in phrases:
        q = fts_term(p, prefix=False)
        if q and q not in terms:
            terms.append(q)
    return " OR ".join(terms[:24]) or None


def fallback_keywords(query: str) -> list[str]:
    words = re.findall(r"[\w'\-]{3,}", query.lower())
    return [w for w in words if w not in _QUERY_STOP and not w.isdigit()][:8]


def keyword_hits(content: str, keywords: Iterable[str]) -> int:
    words = re.findall(r"[\w'\-]+", content.casefold())
    return sum(1 for k in keywords if any(w.startswith(k.casefold()) for w in words))


def resolve_people(
    names: Iterable[str],
    members: Mapping[int, tuple[str, str]],
    aliases: Mapping[int, Iterable[str]],
) -> set[int]:
    wanted = {normalize(n) for n in names if n}
    out: set[int] = set()
    for uid, (username, display) in members.items():
        cands = {normalize(username), normalize(display)} | {
            normalize(a) for a in aliases.get(uid, [])
        }
        if wanted & cands:
            out.add(uid)
    return out


def expand_aliases(
    keywords: Iterable[str],
    members: Mapping[int, tuple[str, str]],
    aliases: Mapping[int, Iterable[str]],
) -> list[str]:
    """If a keyword is someone's name or alias, also search their other names."""
    out = list(dict.fromkeys(keywords))
    norm_kw = {normalize(k) for k in out}
    for uid, (username, display) in members.items():
        names = [display, username, *aliases.get(uid, [])]
        if norm_kw & {normalize(n) for n in names if n}:
            for n in names:
                if n and n not in out:
                    out.append(n)
    return out
