"""Plain records read from and written to the database, and their row converters."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import aiosqlite


@dataclass(frozen=True, slots=True)
class StoredMessage:
    id: int
    channel_id: int
    guild_id: int
    author_id: int
    author_name: str
    content: str
    created_at: float
    reply_to_id: int | None = None
    is_summon: bool = False
    edited_at: float | None = None


@dataclass(slots=True)
class WatchedChannel:
    channel_id: int
    guild_id: int
    parent_id: int | None
    kind: str
    name: str
    active: bool
    verdicts_enabled: bool
    archived: bool
    gone: str | None = None  # None | "deleted" | "inaccessible"
    # /arbiter verdicts was run for this very channel/thread (else a thread inherits).
    verdicts_explicit: bool = False


@dataclass(slots=True)
class ImportJob:
    channel_id: int
    guild_id: int
    root_id: int
    status: str  # pending | running | done | skipped
    before_id: int | None
    imported: int
    oldest_at: float | None
    stop_before: float | None
    notice_channel_id: int | None
    failures: int = 0
    next_attempt_at: float | None = None

    @property
    def finished(self) -> bool:
        return self.status in FINISHED_STATUSES


@dataclass(slots=True)
class VerdictRecord:
    id: int
    guild_id: int
    channel_id: int
    kind: str  # verdict | appeal
    message_ids: list[int]
    question: str
    answer: str
    winner: str | None
    parties: list[int]
    snapshot: list[dict[str, Any]]
    created_at: float
    appeal_of: int | None = None
    bot_message_id: int | None = None
    final: bool = False
    cache_key: str | None = None
    extra: dict[str, Any] = field(default_factory=dict[str, Any])
    # Who the verdict went against (user ids). None: not recorded (verdicts before schema v8);
    # [] : no clear loser (every party may appeal).
    losers: list[int] | None = None
    summoner_id: int | None = None


FINISHED_STATUSES = ("done", "skipped")


def message_set_key(ids: Iterable[int]) -> str:
    """Stable key for an exact message set (verdict cache)."""
    return hashlib.sha256(",".join(str(i) for i in sorted(set(ids))).encode()).hexdigest()[:32]


def row_to_message(r: aiosqlite.Row) -> StoredMessage:
    return StoredMessage(
        id=r["id"],
        channel_id=r["channel_id"],
        guild_id=r["guild_id"],
        author_id=r["author_id"],
        author_name=r["author_name"],
        content=r["content"],
        created_at=r["created_at"],
        reply_to_id=r["reply_to_id"],
        is_summon=bool(r["is_summon"]),
        edited_at=r["edited_at"],
    )


MSG_COLS = (
    "m.id, m.channel_id, m.guild_id, m.author_id, m.author_name, m.content, m.created_at, "
    "m.edited_at, m.reply_to_id, m.is_summon"
)


def row_to_watched(r: aiosqlite.Row) -> WatchedChannel:
    return WatchedChannel(
        channel_id=r["channel_id"],
        guild_id=r["guild_id"],
        parent_id=r["parent_id"],
        kind=r["kind"],
        name=r["name"],
        active=bool(r["active"]),
        verdicts_enabled=bool(r["verdicts_enabled"]),
        archived=bool(r["archived"]),
        gone=r["gone"],
        verdicts_explicit=bool(r["verdicts_explicit"]),
    )


def row_to_job(r: aiosqlite.Row) -> ImportJob:
    return ImportJob(
        channel_id=r["channel_id"],
        guild_id=r["guild_id"],
        root_id=r["root_id"],
        status=r["status"],
        before_id=r["before_id"],
        imported=r["imported"],
        oldest_at=r["oldest_at"],
        stop_before=r["stop_before"],
        notice_channel_id=r["notice_channel_id"],
        failures=r["failures"],
        next_attempt_at=r["next_attempt_at"],
    )


def row_to_verdict(r: aiosqlite.Row) -> VerdictRecord:
    return VerdictRecord(
        id=r["id"],
        guild_id=r["guild_id"],
        channel_id=r["channel_id"],
        kind=r["kind"],
        message_ids=json.loads(r["message_ids"]),
        question=r["question"],
        answer=r["answer"],
        winner=r["winner"],
        parties=json.loads(r["parties"]),
        snapshot=json.loads(r["snapshot"]),
        created_at=r["created_at"],
        appeal_of=r["appeal_of"],
        bot_message_id=r["bot_message_id"],
        final=bool(r["final"]),
        cache_key=r["cache_key"],
        losers=None if r["losers"] is None else json.loads(r["losers"]),
        summoner_id=r["summoner_id"],
    )
