"""SQLite storage (aiosqlite, WAL, FTS5) — see SPEC §6/§7.

Channel isolation rule: every query that returns message *content* takes a ``channel_id``
and filters on it. A thread or forum post is its own channel id. There is deliberately no
method that returns content across channels.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import sqlite3
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

import aiosqlite

from arbiter.backup import (
    BackupError,
    existing_pre_migrate,
    make_private,
    pre_migrate_name,
    prune_pre_migrate_pair,
    snapshot,
)

log = logging.getLogger(__name__)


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
    extra: dict[str, Any] = field(default_factory=dict)


FINISHED_STATUSES = ("done", "skipped")


def message_set_key(ids: Iterable[int]) -> str:
    """Stable key for an exact message set (verdict cache)."""
    return hashlib.sha256(",".join(str(i) for i in sorted(set(ids))).encode()).hexdigest()[:32]


# ---------------------------------------------------------------------------
# Schema migrations: list index + 1 == schema version.
# ---------------------------------------------------------------------------
MIGRATIONS: list[str] = [
    # v1
    """
    CREATE TABLE guild_settings (
        guild_id   INTEGER PRIMARY KEY,
        paused     INTEGER NOT NULL DEFAULT 0,
        daily_cap  INTEGER
    );
    CREATE TABLE watched_channels (
        channel_id       INTEGER PRIMARY KEY,
        guild_id         INTEGER NOT NULL,
        parent_id        INTEGER,
        kind             TEXT NOT NULL DEFAULT 'channel',
        name             TEXT NOT NULL DEFAULT '',
        active           INTEGER NOT NULL DEFAULT 1,
        verdicts_enabled INTEGER NOT NULL DEFAULT 1,
        archived         INTEGER NOT NULL DEFAULT 0,
        watched_at       REAL NOT NULL,
        watched_by       INTEGER
    );
    CREATE INDEX ix_watched_guild ON watched_channels(guild_id);
    CREATE INDEX ix_watched_parent ON watched_channels(parent_id);

    CREATE TABLE messages (
        id          INTEGER PRIMARY KEY,
        channel_id  INTEGER NOT NULL,
        guild_id    INTEGER NOT NULL,
        author_id   INTEGER NOT NULL,
        author_name TEXT NOT NULL,
        content     TEXT NOT NULL,
        created_at  REAL NOT NULL,
        edited_at   REAL,
        reply_to_id INTEGER,
        is_summon   INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX ix_messages_channel_created ON messages(channel_id, created_at);
    CREATE INDEX ix_messages_guild_author ON messages(guild_id, author_id);

    CREATE VIRTUAL TABLE messages_fts USING fts5(
        content, content='messages', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
    );
    CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN
        INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
    END;
    CREATE TRIGGER messages_ad AFTER DELETE ON messages BEGIN
        INSERT INTO messages_fts(messages_fts, rowid, content)
            VALUES ('delete', old.id, old.content);
    END;
    CREATE TRIGGER messages_au AFTER UPDATE OF content ON messages BEGIN
        INSERT INTO messages_fts(messages_fts, rowid, content)
            VALUES ('delete', old.id, old.content);
        INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
    END;

    CREATE TABLE members (
        guild_id     INTEGER NOT NULL,
        user_id      INTEGER NOT NULL,
        username     TEXT NOT NULL DEFAULT '',
        display_name TEXT NOT NULL DEFAULT '',
        updated_at   REAL NOT NULL,
        PRIMARY KEY (guild_id, user_id)
    );

    CREATE TABLE aliases (
        guild_id   INTEGER NOT NULL,
        alias_norm TEXT NOT NULL,
        alias      TEXT NOT NULL,
        user_id    INTEGER NOT NULL,
        status     TEXT NOT NULL,  -- candidate | confirmed | rejected | abuse | manual
        source     TEXT NOT NULL,  -- heuristic | ai | manual
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (guild_id, alias_norm, user_id)
    );
    CREATE TABLE alias_observations (
        guild_id    INTEGER NOT NULL,
        alias_norm  TEXT NOT NULL,
        user_id     INTEGER NOT NULL,
        message_id  INTEGER NOT NULL,
        observer_id INTEGER NOT NULL,
        source      TEXT NOT NULL,
        created_at  REAL NOT NULL,
        PRIMARY KEY (guild_id, alias_norm, user_id, message_id, observer_id)
    );
    CREATE TABLE alias_ignore (
        guild_id  INTEGER NOT NULL,
        word_norm TEXT NOT NULL,
        PRIMARY KEY (guild_id, word_norm)
    );

    CREATE TABLE verdicts (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id       INTEGER NOT NULL,
        channel_id     INTEGER NOT NULL,
        kind           TEXT NOT NULL,
        message_ids    TEXT NOT NULL,
        question       TEXT NOT NULL,
        answer         TEXT NOT NULL,
        winner         TEXT,
        parties        TEXT NOT NULL,
        snapshot       TEXT NOT NULL,
        created_at     REAL NOT NULL,
        appeal_of      INTEGER,
        bot_message_id INTEGER,
        final          INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX ix_verdicts_channel ON verdicts(channel_id, created_at);
    CREATE INDEX ix_verdicts_bot_message ON verdicts(bot_message_id);
    CREATE TABLE appeals (
        verdict_id        INTEGER NOT NULL,
        user_id           INTEGER NOT NULL,
        created_at        REAL NOT NULL,
        result_verdict_id INTEGER,
        PRIMARY KEY (verdict_id, user_id)
    );

    CREATE TABLE usage (
        guild_id INTEGER NOT NULL,
        day      TEXT NOT NULL,
        requests INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, day)
    );

    CREATE TABLE import_jobs (
        channel_id        INTEGER PRIMARY KEY,
        guild_id          INTEGER NOT NULL,
        root_id           INTEGER NOT NULL,
        status            TEXT NOT NULL,
        before_id         INTEGER,
        imported          INTEGER NOT NULL DEFAULT 0,
        oldest_at         REAL,
        stop_before       REAL,
        notice_channel_id INTEGER,
        started_at        REAL NOT NULL,
        finished_at       REAL
    );
    """,
    # v2: gap-fill watermarks, import retry/backoff state, exact verdict cache key, indexes
    """
    CREATE TABLE channel_state (
        channel_id        INTEGER PRIMARY KEY,
        high_water        INTEGER,   -- newest id known to be synced (gap-fill/import only)
        threads_synced_at REAL       -- last enumeration of threads under this parent
    );
    INSERT INTO channel_state(channel_id, high_water)
        SELECT channel_id, MAX(id) FROM messages GROUP BY channel_id;
    ALTER TABLE import_jobs ADD COLUMN failures INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE import_jobs ADD COLUMN next_attempt_at REAL;
    ALTER TABLE verdicts ADD COLUMN cache_key TEXT;
    CREATE INDEX ix_verdicts_cache ON verdicts(channel_id, cache_key, created_at);
    CREATE INDEX ix_messages_channel_id ON messages(channel_id, id);
    CREATE INDEX ix_messages_channel_author ON messages(channel_id, author_id);
    """,
    # v3: channels/threads that vanished on Discord ('deleted') or that we can't read
    # ('inaccessible'); stored messages are kept either way.
    """
    ALTER TABLE watched_channels ADD COLUMN gone TEXT;
    """,
    # v4: small key/value store for operational state (last backup result, ...)
    """
    CREATE TABLE meta (
        key        TEXT PRIMARY KEY,
        value      TEXT NOT NULL,
        updated_at REAL NOT NULL
    );
    """,
    # v5: drop ix_messages_channel_id (channel_id, id): no query needs it — lookups by id use
    # the primary key and per-channel scans use ix_messages_channel_created/_author. Saves
    # ~25 bytes per message plus its write cost. (ix_messages_guild_author stays: it serves
    # the per-guild COUNT in /arbiter status.)
    """
    DROP INDEX IF EXISTS ix_messages_channel_id;
    """,
    # v6: why a thread is inactive. 1 = it was deactivated together with its parent by
    # /unwatch (a re-watch of the parent revives it); 0 = unwatched on its own (a mod opted
    # this thread out) or never active. Existing inactive threads stay 0: their reason is
    # unknown, so a re-watch never revives a thread that may have been opted out.
    """
    ALTER TABLE watched_channels ADD COLUMN unwatched_with_parent INTEGER NOT NULL DEFAULT 0;
    """,
    # v7: daily usage rollups for /arbiter status (round 15): per UTC day and guild, counters
    # such as summons, kind.<k>, outcome.<ok|error|refused>, prompt/completion/cached tokens,
    # cost_usd, fallback, cache_hits. Counts only — no content. Pruned after a year.
    """
    CREATE TABLE metrics_daily (
        day      TEXT NOT NULL,
        guild_id INTEGER NOT NULL,
        key      TEXT NOT NULL,
        value    REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (day, guild_id, key)
    ) WITHOUT ROWID;
    """,
]

METRICS_KEEP_DAYS = 400


def _row_to_message(r: aiosqlite.Row) -> StoredMessage:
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


_MSG_COLS = (
    "m.id, m.channel_id, m.guild_id, m.author_id, m.author_name, m.content, m.created_at, "
    "m.edited_at, m.reply_to_id, m.is_summon"
)


OPTIMIZE_ON_CLOSE_SECONDS = 2.0


T = TypeVar("T")

# A write that hits "database is locked" after busy_timeout is rolled back (nothing applied)
# and retried this many times with jittered backoff (round 12).
WRITE_BUSY_RETRIES = 2
WRITE_BUSY_BACKOFF = 0.25
# A persisting write failure (disk full, read-only, I/O error) is logged once with guidance,
# then reminded at most this often (with the count) instead of once per message.
WRITE_ERROR_REMINDER_SECONDS = 600.0

STORAGE_GUIDANCE = {
    "full": "the disk holding the database is FULL — free space on the data volume; "
    "messages are not being recorded meanwhile",
    "readonly": "the database is READ-ONLY — check ownership (uid 10001) and mount options",
    "ioerr": "disk I/O error — check the data volume / host disk",
    "corrupt": "the database looks CORRUPT — stop the bot and restore a backup "
    "(python -m arbiter.admin restore, see README 'Restore')",
    "busy": "the database stayed locked — another process holds a long write transaction",
    "other": "unexpected SQLite error",
}


def classify_sqlite_error(exc: BaseException) -> str:
    """full | busy | readonly | corrupt | ioerr | other (SQLite error code name or message)."""
    name = str(getattr(exc, "sqlite_errorname", "") or "")
    text = str(exc).lower()
    if name.startswith("SQLITE_FULL") or "disk is full" in text:
        return "full"
    if name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")) or "is locked" in text:
        return "busy"
    if name.startswith("SQLITE_READONLY") or "readonly database" in text:
        return "readonly"
    if name.startswith(("SQLITE_CORRUPT", "SQLITE_NOTADB")) or (
        "malformed" in text or "not a database" in text
    ):
        return "corrupt"
    if name.startswith("SQLITE_IOERR") or "disk i/o error" in text:
        return "ioerr"
    return "other"


class DatabaseCorrupt(RuntimeError):
    """Startup check failed: the database file is damaged (restore a backup)."""


@dataclass(slots=True)
class StorageProblem:
    """Writes are failing (cleared by the next successful write)."""

    kind: str
    since: float
    count: int = 1
    last_logged: float = 0.0


def default_backup_dir(db_path: str | Path) -> Path:
    return Path(db_path).parent / "backups"


def utc_day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


class Database:
    def __init__(self, conn: aiosqlite.Connection, path: str) -> None:
        self.conn = conn
        self.path = path
        self._write_lock = asyncio.Lock()
        self.write_problem: StorageProblem | None = None

    # ------------------------------------------------------------------ lifecycle
    @classmethod
    async def open(
        cls,
        path: str,
        *,
        backup_dir: str | Path | None = None,
        startup_check: str = "quick",
    ) -> Database:
        """Open (creating if needed) and migrate. Before applying migrations to an existing
        database, a verified snapshot is written to ``backup_dir`` (default: ``backups`` next
        to the DB); if that fails, :class:`~arbiter.backup.BackupError` is raised and nothing
        is migrated. An existing database is checked first (``startup_check``: quick | full |
        off); a damaged one raises :class:`DatabaseCorrupt` and is left untouched."""
        existed = path != ":memory:" and _non_empty_file(path)
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(path)
        try:
            conn.row_factory = aiosqlite.Row
            try:
                await conn.execute("PRAGMA busy_timeout=5000")
                await conn.execute("PRAGMA journal_mode=WAL")
                await conn.execute("PRAGMA synchronous=NORMAL")
                await conn.execute("PRAGMA foreign_keys=ON")
                if existed and startup_check != "off":
                    await _startup_check(conn, startup_check)
            except sqlite3.DatabaseError as exc:
                if classify_sqlite_error(exc) == "corrupt":
                    raise DatabaseCorrupt(f"{type(exc).__name__}: {exc}") from exc
                raise
            if path != ":memory:":
                # Private chat history: owner-only, also for files an older version created
                # under a 022 umask (SQLite gives new -wal/-shm files the database's mode).
                make_private(path, sidecars=True)
            db = cls(conn, path)
            if backup_dir is None and path != ":memory:":
                backup_dir = default_backup_dir(path)
            await db.migrate(backup_dir=Path(backup_dir) if backup_dir is not None else None)
        except BaseException:
            await conn.close()
            raise
        return db

    async def close(self) -> None:
        # Cheap planner-statistics refresh recommended by SQLite on close (bounded ANALYZE),
        # capped so a shutdown stays well inside Docker's 10 s stop timeout.
        try:
            await asyncio.wait_for(self._optimize_on_close(), timeout=OPTIMIZE_ON_CLOSE_SECONDS)
        except TimeoutError:
            await self.conn.interrupt()  # thread-safe: stops the running ANALYZE
            log.info("PRAGMA optimize on close took > %ss: interrupted", OPTIMIZE_ON_CLOSE_SECONDS)
        except Exception as exc:  # noqa: BLE001 - never block or fail a shutdown on this
            log.debug("PRAGMA optimize on close skipped: %s", exc)
        await self.conn.close()

    async def _optimize_on_close(self) -> None:
        await self.conn.execute("PRAGMA analysis_limit=400")
        await self.conn.execute("PRAGMA optimize")

    async def schema_version(self) -> int:
        await self.conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER)")
        async with self.conn.execute("SELECT MAX(version) FROM schema_version") as cur:
            row = await cur.fetchone()
        return int(row[0] or 0) if row else 0

    async def migrate(self, *, backup_dir: Path | None = None) -> None:
        current = await self.schema_version()
        target = len(MIGRATIONS)
        if current >= target:
            return
        if current > 0 and self.path != ":memory:":
            # Existing data: never migrate without a verified snapshot of the old schema.
            if backup_dir is None:
                raise BackupError("pending migrations but no backup directory configured")
            await self.conn.commit()
            await self._pre_migrate_backup(backup_dir, current, target)
        for idx, script in enumerate(MIGRATIONS[current:], start=current + 1):
            log.info("Applying schema migration v%d", idx)
            await self.conn.executescript(
                f"BEGIN;\n{script}\nINSERT INTO schema_version(version) VALUES ({idx});\nCOMMIT;"
            )
        await self.conn.commit()

    async def _pre_migrate_backup(self, backup_dir: Path, current: int, target: int) -> None:
        reuse = await asyncio.to_thread(existing_pre_migrate, backup_dir, current, target)
        if reuse is not None:
            # An earlier start backed up and then failed to migrate: don't pile up copies.
            log.info(
                "Schema v%d -> v%d pending: reusing existing pre-migration backup %s",
                current,
                target,
                reuse,
            )
            return
        dest = backup_dir / pre_migrate_name(current, target)
        log.info(
            "Schema v%d -> v%d pending: writing pre-migration backup %s", current, target, dest
        )
        try:
            size = await asyncio.to_thread(snapshot, self.path, dest)
        except BackupError as exc:
            log.error(
                "Pre-migration backup to %s FAILED (%s); refusing to migrate schema "
                "v%d -> v%d. Fix the backup directory (writable by the bot user, enough "
                "free space) and restart.",
                dest,
                exc,
                current,
                target,
            )
            raise BackupError(f"pre-migration backup failed, not migrating: {exc}") from exc
        await asyncio.to_thread(prune_pre_migrate_pair, backup_dir, current, target, dest)
        log.info("Pre-migration backup verified (%d bytes): %s", size, dest)

    # ------------------------------------------------------------------ meta (key/value)
    async def get_meta(self, key: str) -> str | None:
        row = await self._fetchone("SELECT value FROM meta WHERE key=?", (key,))
        return row["value"] if row else None

    async def set_meta(self, key: str, value: str) -> None:
        await self._write(
            "INSERT INTO meta(key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, value, time.time()),
        )

    # ------------------------------------------------------------------ helpers
    async def _fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[aiosqlite.Row]:
        async with self.conn.execute(sql, params) as cur:
            return list(await cur.fetchall())

    async def _fetchone(self, sql: str, params: Sequence[Any] = ()) -> aiosqlite.Row | None:
        async with self.conn.execute(sql, params) as cur:
            return await cur.fetchone()

    async def _write(self, sql: str, params: Sequence[Any] = ()) -> int:
        async def body(conn: aiosqlite.Connection) -> int:
            cur = await conn.execute(sql, params)
            return cur.rowcount

        return await self._transaction(body)

    async def _transaction(self, body: Callable[[aiosqlite.Connection], Awaitable[T]]) -> T:
        """Run ``body`` and commit, as one transaction on the shared connection.

        On any failure (incl. cancellation) the transaction is rolled back: a half-done write
        must never stay open, where the next unrelated commit would persist it and reads would
        keep seeing a stale snapshot. "database is locked" (after busy_timeout) is retried —
        safe for every write, since the rollback undid everything. Persistent failures (disk
        full, read-only, I/O) are recorded in ``write_problem`` and logged without spam."""
        async with self._write_lock:
            attempt = 0
            while True:
                try:
                    result = await body(self.conn)
                    await self.conn.commit()
                except sqlite3.Error as exc:
                    await self._rollback()
                    kind = classify_sqlite_error(exc)
                    if kind == "busy" and attempt < WRITE_BUSY_RETRIES:
                        attempt += 1
                        delay = WRITE_BUSY_BACKOFF * attempt * (0.5 + random.random())  # noqa: S311
                        log.debug("database busy; retrying write in %.2fs", delay)
                        await asyncio.sleep(delay)
                        continue
                    self._note_write_error(kind, exc)
                    raise
                except BaseException:
                    await self._rollback()
                    raise
                if self.write_problem is not None:
                    p, self.write_problem = self.write_problem, None
                    log.warning(
                        "Database writes work again (%s cleared after %d failed write(s))",
                        p.kind,
                        p.count,
                    )
                return result

    async def _rollback(self) -> None:
        """Always queue a ROLLBACK, even when no transaction is open *yet*: after a
        cancellation, statements already handed to aiosqlite's worker thread still run
        later. Its queue is FIFO, so this ROLLBACK runs after them (a no-op when nothing is
        open). Shielded, so a second cancellation can't skip it."""
        try:
            await asyncio.shield(self.conn.rollback())
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the original error matters more
            log.warning("rollback after a failed write failed: %s", exc)

    def _note_write_error(self, kind: str, exc: BaseException) -> None:
        now = time.time()
        p = self.write_problem
        if p is None or p.kind != kind:
            self.write_problem = StorageProblem(kind, now, 1, now)
            log.error(
                "Database write failed (%s): %s — %s",
                kind,
                exc,
                STORAGE_GUIDANCE.get(kind, STORAGE_GUIDANCE["other"]),
            )
            return
        p.count += 1
        if now - p.last_logged >= WRITE_ERROR_REMINDER_SECONDS:
            p.last_logged = now
            log.error(
                "Database writes still failing (%s): %d failed since %s — %s",
                kind,
                p.count,
                time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(p.since)),
                STORAGE_GUIDANCE.get(kind, STORAGE_GUIDANCE["other"]),
            )
        else:
            log.debug("database write failed again (%s): %s", kind, exc)

    # ------------------------------------------------------------------ guild settings
    async def get_guild_settings(self, guild_id: int) -> tuple[bool, int | None]:
        row = await self._fetchone(
            "SELECT paused, daily_cap FROM guild_settings WHERE guild_id=?", (guild_id,)
        )
        return (bool(row["paused"]), row["daily_cap"]) if row else (False, None)

    async def set_paused(self, guild_id: int, paused: bool) -> None:
        await self._write(
            "INSERT INTO guild_settings(guild_id, paused) VALUES (?, ?) "
            "ON CONFLICT(guild_id) DO UPDATE SET paused=excluded.paused",
            (guild_id, int(paused)),
        )

    async def set_daily_cap(self, guild_id: int, cap: int | None) -> None:
        await self._write(
            "INSERT INTO guild_settings(guild_id, daily_cap) VALUES (?, ?) "
            "ON CONFLICT(guild_id) DO UPDATE SET daily_cap=excluded.daily_cap",
            (guild_id, cap),
        )

    # ------------------------------------------------------------------ watched channels
    async def watch_channel(
        self,
        channel_id: int,
        guild_id: int,
        *,
        kind: str = "channel",
        name: str = "",
        parent_id: int | None = None,
        by: int | None = None,
        archived: bool = False,
    ) -> bool:
        """Mark a channel watched. Returns True if it was not active before."""
        existing = await self.get_watched(channel_id)
        await self._write(
            "INSERT INTO watched_channels(channel_id, guild_id, parent_id, kind, name, active, "
            "archived, watched_at, watched_by) VALUES (?,?,?,?,?,1,?,?,?) "
            "ON CONFLICT(channel_id) DO UPDATE SET active=1, name=excluded.name, "
            "archived=excluded.archived, gone=NULL, unwatched_with_parent=0",
            (channel_id, guild_id, parent_id, kind, name, int(archived), time.time(), by),
        )
        return existing is None or not existing.active

    async def unwatch_channel(self, channel_id: int) -> bool:
        """Stop recording a channel and its threads. Data is kept."""

        async def body(conn: aiosqlite.Connection) -> int:
            cur = await conn.execute(
                "UPDATE watched_channels SET active=0, unwatched_with_parent=0 "
                "WHERE channel_id=? AND active=1",
                (channel_id,),
            )
            n = cur.rowcount
            # Its active threads go down with it, marked so a re-watch of the parent revives
            # exactly these (not threads that were unwatched on their own before).
            cur = await conn.execute(
                "UPDATE watched_channels SET active=0, unwatched_with_parent=1 "
                "WHERE parent_id=? AND active=1",
                (channel_id,),
            )
            return n + cur.rowcount

        return await self._transaction(body) > 0

    async def reactivate_threads(self, parent_id: int) -> int:
        """Re-watch of a parent: the threads/forum posts /unwatch deactivated together with it
        are watched again, except those deleted on Discord. Threads unwatched on their own
        (opted out) stay unwatched."""
        return await self._write(
            "UPDATE watched_channels SET active=1, unwatched_with_parent=0 "
            "WHERE parent_id=? AND active=0 AND unwatched_with_parent=1 "
            "AND gone IS NOT 'deleted'",
            (parent_id,),
        )

    async def mark_gone(self, channel_id: int, status: str) -> bool:
        """'deleted': the channel/thread no longer exists on Discord; stop watching it (its
        stored messages are kept). 'inaccessible': we lost access; skip it on startup until
        the next /watch. Returns True if the row changed."""
        if status == "deleted":
            n = await self._write(
                "UPDATE watched_channels SET active=0, gone='deleted' "
                "WHERE channel_id=? AND (active=1 OR gone IS NOT 'deleted')",
                (channel_id,),
            )
        elif status == "inaccessible":
            n = await self._write(
                "UPDATE watched_channels SET gone='inaccessible' "
                "WHERE channel_id=? AND gone IS NULL",
                (channel_id,),
            )
        else:
            raise ValueError(status)
        return n > 0

    async def clear_inaccessible(self, channel_id: int) -> list[int]:
        """Retry access for a channel and its threads (next /watch). Returns cleared ids."""
        rows = await self._fetchall(
            "SELECT channel_id FROM watched_channels WHERE (channel_id=? OR parent_id=?) "
            "AND gone='inaccessible'",
            (channel_id, channel_id),
        )
        ids = [r["channel_id"] for r in rows]
        if ids:
            await self._write(
                "UPDATE watched_channels SET gone=NULL WHERE (channel_id=? OR parent_id=?) "
                "AND gone='inaccessible'",
                (channel_id, channel_id),
            )
        return ids

    async def set_archived(self, channel_id: int, archived: bool) -> None:
        await self._write(
            "UPDATE watched_channels SET archived=? WHERE channel_id=?", (int(archived), channel_id)
        )

    async def set_verdicts_enabled(self, channel_id: int, enabled: bool) -> None:
        await self._write(
            "UPDATE watched_channels SET verdicts_enabled=? WHERE channel_id=?",
            (int(enabled), channel_id),
        )

    async def get_watched(self, channel_id: int) -> WatchedChannel | None:
        row = await self._fetchone(
            "SELECT * FROM watched_channels WHERE channel_id=?", (channel_id,)
        )
        return _row_to_watched(row) if row else None

    async def is_watched(self, channel_id: int) -> bool:
        w = await self.get_watched(channel_id)
        return bool(w and w.active)

    async def list_watched(self, guild_id: int | None = None) -> list[WatchedChannel]:
        if guild_id is None:
            rows = await self._fetchall("SELECT * FROM watched_channels WHERE active=1")
        else:
            rows = await self._fetchall(
                "SELECT * FROM watched_channels WHERE active=1 AND guild_id=?", (guild_id,)
            )
        return [_row_to_watched(r) for r in rows]

    # ------------------------------------------------------------------ messages
    async def insert_messages(self, msgs: Iterable[StoredMessage]) -> int:
        rows = [
            (
                m.id,
                m.channel_id,
                m.guild_id,
                m.author_id,
                m.author_name,
                m.content,
                m.created_at,
                m.edited_at,
                m.reply_to_id,
                int(m.is_summon),
            )
            for m in msgs
        ]
        if not rows:
            return 0

        async def body(conn: aiosqlite.Connection) -> int:
            cur = await conn.executemany(
                "INSERT OR IGNORE INTO messages(id, channel_id, guild_id, author_id, author_name, "
                "content, created_at, edited_at, reply_to_id, is_summon) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
            return max(cur.rowcount, 0)

        return await self._transaction(body)

    async def insert_message(self, m: StoredMessage) -> bool:
        return await self.insert_messages([m]) == 1

    async def update_message_content(
        self, message_id: int, content: str, edited_at: float | None = None
    ) -> bool:
        n = await self._write(
            "UPDATE messages SET content=?, edited_at=? WHERE id=? AND content<>?",
            (content, edited_at or time.time(), message_id, content),
        )
        return n > 0

    async def delete_messages(self, message_ids: Iterable[int]) -> int:
        ids = list(message_ids)
        if not ids:
            return 0
        total = 0
        for chunk_start in range(0, len(ids), 500):
            chunk = ids[chunk_start : chunk_start + 500]
            marks = ",".join("?" * len(chunk))
            total += await self._write(f"DELETE FROM messages WHERE id IN ({marks})", chunk)  # noqa: S608
        return total

    async def mark_summon(self, message_id: int) -> None:
        await self._write("UPDATE messages SET is_summon=1 WHERE id=?", (message_id,))

    async def message_exists(self, message_id: int) -> bool:
        return await self._fetchone("SELECT 1 FROM messages WHERE id=?", (message_id,)) is not None

    async def get_message(self, channel_id: int, message_id: int) -> StoredMessage | None:
        row = await self._fetchone(
            f"SELECT {_MSG_COLS} FROM messages m WHERE m.channel_id=? AND m.id=?",  # noqa: S608
            (channel_id, message_id),
        )
        return _row_to_message(row) if row else None

    async def get_window(
        self, channel_id: int, since: float, *, limit: int = 5000, include_summons: bool = False
    ) -> list[StoredMessage]:
        """Messages in one channel since ``since``, newest first."""
        summon_clause = "" if include_summons else "AND m.is_summon=0"
        rows = await self._fetchall(
            f"SELECT {_MSG_COLS} FROM messages m WHERE m.channel_id=? AND m.created_at>=? "  # noqa: S608
            f"{summon_clause} ORDER BY m.created_at DESC, m.id DESC LIMIT ?",
            (channel_id, since, limit),
        )
        return [_row_to_message(r) for r in rows]

    async def get_messages_by_ids(
        self, channel_id: int, message_ids: Iterable[int]
    ) -> list[StoredMessage]:
        """Messages by id, restricted to ``channel_id`` (ids from elsewhere are dropped)."""
        ids = list(dict.fromkeys(message_ids))
        out: list[StoredMessage] = []
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            marks = ",".join("?" * len(chunk))
            rows = await self._fetchall(
                f"SELECT {_MSG_COLS} FROM messages m WHERE m.channel_id=? AND m.id IN ({marks})",  # noqa: S608
                (channel_id, *chunk),
            )
            out.extend(_row_to_message(r) for r in rows)
        out.sort(key=lambda m: (m.created_at, m.id))
        return out

    async def get_context_around(
        self, channel_id: int, message_id: int, *, before: int = 3, after: int = 3
    ) -> list[StoredMessage]:
        anchor = await self.get_message(channel_id, message_id)
        if anchor is None:
            return []
        # Row values let SQLite seek ix_messages_channel_created to the anchor directly; the
        # equivalent OR form only used channel_id and walked the channel to the anchor.
        older = await self._fetchall(
            f"SELECT {_MSG_COLS} FROM messages m WHERE m.channel_id=? AND m.is_summon=0 AND "  # noqa: S608
            "(m.created_at, m.id) < (?, ?) "
            "ORDER BY m.created_at DESC, m.id DESC LIMIT ?",
            (channel_id, anchor.created_at, anchor.id, before),
        )
        newer = await self._fetchall(
            f"SELECT {_MSG_COLS} FROM messages m WHERE m.channel_id=? AND m.is_summon=0 AND "  # noqa: S608
            "(m.created_at, m.id) > (?, ?) "
            "ORDER BY m.created_at ASC, m.id ASC LIMIT ?",
            (channel_id, anchor.created_at, anchor.id, after),
        )
        msgs = [_row_to_message(r) for r in reversed(older)]
        msgs.append(anchor)
        msgs.extend(_row_to_message(r) for r in newer)
        return msgs

    async def search_fts(
        self,
        channel_id: int,
        match: str,
        *,
        start: float | None = None,
        end: float | None = None,
        author_ids: Sequence[int] | None = None,
        limit: int = 20,
    ) -> list[StoredMessage]:
        """FTS5 search restricted to one channel. ``match`` must be a safe FTS expression.

        The FTS index drives the query (CROSS JOIN fixes the join order): its matches are
        joined to ``messages`` by rowid and filtered to this channel there. Letting the planner
        push a ``rowid IN (<this channel's ids>)`` list into FTS5 instead ran one MATCH lookup
        per channel row — seconds to minutes on a large channel."""
        where = "messages_fts MATCH ? AND x.channel_id=? AND x.is_summon=0"
        params: list[Any] = [match, channel_id]
        if start is not None:
            where += " AND x.created_at>=?"
            params.append(start)
        if end is not None:
            where += " AND x.created_at<?"
            params.append(end)
        if author_ids:
            where += f" AND x.author_id IN ({','.join('?' * len(author_ids))})"
            params.extend(author_ids)
        sql = (
            f"SELECT {_MSG_COLS} FROM ("  # noqa: S608
            "SELECT messages_fts.rowid AS rid, bm25(messages_fts) AS score FROM messages_fts "
            f"CROSS JOIN messages x ON x.id = messages_fts.rowid WHERE {where} "
            "ORDER BY score LIMIT ?"
            ") hits CROSS JOIN messages m ON m.id = hits.rid AND m.channel_id = ? "
            "ORDER BY hits.score, m.created_at DESC"
        )
        rows = await self._fetchall(sql, [*params, limit, channel_id])
        return [_row_to_message(r) for r in rows]

    async def channel_author_ids(self, channel_id: int) -> list[int]:
        rows = await self._fetchall(
            "SELECT author_id FROM messages WHERE channel_id=? GROUP BY author_id", (channel_id,)
        )
        return [r[0] for r in rows]

    async def busiest_buckets(
        self,
        channel_id: int,
        *,
        start: float | None = None,
        end: float | None = None,
        author_ids: Sequence[int] | None = None,
        bucket_seconds: int = 3600,
        limit: int = 5,
    ) -> list[tuple[float, int]]:
        """Busiest time buckets (bucket start ts, count) in one channel — burst detection."""
        sql = (
            "SELECT CAST(created_at / ? AS INTEGER) AS b, COUNT(*) AS n FROM messages "
            "WHERE channel_id=? AND is_summon=0"
        )
        params: list[Any] = [bucket_seconds, channel_id]
        if start is not None:
            sql += " AND created_at>=?"
            params.append(start)
        if end is not None:
            sql += " AND created_at<?"
            params.append(end)
        if author_ids:
            sql += f" AND author_id IN ({','.join('?' * len(author_ids))})"
            params.extend(author_ids)
        sql += " GROUP BY b ORDER BY n DESC, b DESC LIMIT ?"
        params.append(limit)
        rows = await self._fetchall(sql, params)
        return [(float(r["b"] * bucket_seconds), int(r["n"])) for r in rows]

    async def get_range(
        self, channel_id: int, start: float, end: float, *, limit: int = 200
    ) -> list[StoredMessage]:
        rows = await self._fetchall(
            f"SELECT {_MSG_COLS} FROM messages m WHERE m.channel_id=? AND m.is_summon=0 "  # noqa: S608
            "AND m.created_at>=? AND m.created_at<? ORDER BY m.created_at ASC, m.id ASC LIMIT ?",
            (channel_id, start, end, limit),
        )
        return [_row_to_message(r) for r in rows]

    async def get_high_water(self, channel_id: int) -> int | None:
        row = await self._fetchone(
            "SELECT high_water FROM channel_state WHERE channel_id=?", (channel_id,)
        )
        return row[0] if row and row[0] is not None else None

    async def advance_high_water(self, channel_id: int, message_id: int) -> None:
        """Only gap-fill/import (and live messages once a channel is in sync) call this."""
        await self._write(
            "INSERT INTO channel_state(channel_id, high_water) VALUES (?, ?) "
            "ON CONFLICT(channel_id) DO UPDATE SET high_water=MAX(COALESCE(high_water, 0), "
            "excluded.high_water)",
            (channel_id, message_id),
        )

    async def get_threads_synced_at(self, channel_id: int) -> float | None:
        row = await self._fetchone(
            "SELECT threads_synced_at FROM channel_state WHERE channel_id=?", (channel_id,)
        )
        return row[0] if row else None

    async def set_threads_synced_at(self, channel_id: int, ts: float) -> None:
        await self._write(
            "INSERT INTO channel_state(channel_id, threads_synced_at) VALUES (?, ?) "
            "ON CONFLICT(channel_id) DO UPDATE SET threads_synced_at=excluded.threads_synced_at",
            (channel_id, ts),
        )

    async def list_threads(self, parent_id: int) -> list[WatchedChannel]:
        rows = await self._fetchall(
            "SELECT * FROM watched_channels WHERE parent_id=?", (parent_id,)
        )
        return [_row_to_watched(r) for r in rows]

    async def newest_message_id(self, channel_id: int) -> int | None:
        row = await self._fetchone("SELECT MAX(id) FROM messages WHERE channel_id=?", (channel_id,))
        return row[0] if row and row[0] is not None else None

    async def pending_notice_roots(self) -> list[int]:
        """Roots of /watch imports whose "Imported …" notice has not been posted yet."""
        rows = await self._fetchall(
            "SELECT DISTINCT root_id FROM import_jobs WHERE notice_channel_id IS NOT NULL"
        )
        return [r[0] for r in rows]

    async def count_guild_messages(self, guild_id: int) -> int:
        row = await self._fetchone("SELECT COUNT(*) FROM messages WHERE guild_id=?", (guild_id,))
        return int(row[0]) if row else 0

    async def count_messages(self, channel_id: int) -> int:
        row = await self._fetchone(
            "SELECT COUNT(*) FROM messages WHERE channel_id=?", (channel_id,)
        )
        return int(row[0]) if row else 0

    async def purge_channel(self, channel_id: int) -> int:
        """Admin maintenance: delete all stored data for one channel (and its threads)."""
        threads = [
            r[0]
            for r in await self._fetchall(
                "SELECT channel_id FROM watched_channels WHERE parent_id=?", (channel_id,)
            )
        ]
        total = 0
        for cid in [channel_id, *threads]:
            total += await self._write("DELETE FROM messages WHERE channel_id=?", (cid,))
            await self._write("DELETE FROM verdicts WHERE channel_id=?", (cid,))
            await self._write("DELETE FROM import_jobs WHERE channel_id=?", (cid,))
            await self._write("DELETE FROM channel_state WHERE channel_id=?", (cid,))
            await self._write("DELETE FROM watched_channels WHERE channel_id=?", (cid,))
        return total

    # ------------------------------------------------------------------ members
    async def upsert_member(
        self, guild_id: int, user_id: int, username: str, display_name: str
    ) -> None:
        await self._write(
            "INSERT INTO members(guild_id, user_id, username, display_name, updated_at) "
            "VALUES (?,?,?,?,?) ON CONFLICT(guild_id, user_id) DO UPDATE SET "
            "username=COALESCE(NULLIF(excluded.username, ''), members.username), "
            "display_name=COALESCE(NULLIF(excluded.display_name, ''), members.display_name), "
            "updated_at=excluded.updated_at "
            "WHERE (excluded.username<>'' AND members.username<>excluded.username) "
            "OR (excluded.display_name<>'' AND members.display_name<>excluded.display_name)",
            (guild_id, user_id, username, display_name, time.time()),
        )

    async def get_members(self, guild_id: int, user_ids: Iterable[int] | None = None) -> dict:
        """Map user_id -> (username, display_name) for one guild."""
        if user_ids is None:
            rows = await self._fetchall(
                "SELECT user_id, username, display_name FROM members WHERE guild_id=?", (guild_id,)
            )
        else:
            ids = list(set(user_ids))
            if not ids:
                return {}
            rows = await self._fetchall(
                "SELECT user_id, username, display_name FROM members WHERE guild_id=? "  # noqa: S608
                f"AND user_id IN ({','.join('?' * len(ids))})",
                (guild_id, *ids),
            )
        return {r["user_id"]: (r["username"], r["display_name"]) for r in rows}

    # ------------------------------------------------------------------ aliases
    async def get_alias(self, guild_id: int, alias_norm: str, user_id: int) -> aiosqlite.Row | None:
        return await self._fetchone(
            "SELECT * FROM aliases WHERE guild_id=? AND alias_norm=? AND user_id=?",
            (guild_id, alias_norm, user_id),
        )

    async def upsert_alias(
        self, guild_id: int, alias_norm: str, alias: str, user_id: int, status: str, source: str
    ) -> None:
        now = time.time()
        await self._write(
            "INSERT INTO aliases(guild_id, alias_norm, alias, user_id, status, source, created_at, "
            "updated_at) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(guild_id, alias_norm, user_id) DO "
            "UPDATE SET status=excluded.status, source=excluded.source, alias=excluded.alias, "
            "updated_at=excluded.updated_at",
            (guild_id, alias_norm, alias, user_id, status, source, now, now),
        )

    async def delete_alias(self, guild_id: int, alias_norm: str, user_id: int) -> bool:
        n = await self._write(
            "DELETE FROM aliases WHERE guild_id=? AND alias_norm=? AND user_id=?",
            (guild_id, alias_norm, user_id),
        )
        await self._write(
            "DELETE FROM alias_observations WHERE guild_id=? AND alias_norm=? AND user_id=?",
            (guild_id, alias_norm, user_id),
        )
        return n > 0

    async def list_aliases(
        self,
        guild_id: int,
        statuses: Sequence[str] | None = None,
        user_ids: Iterable[int] | None = None,
    ) -> list[aiosqlite.Row]:
        sql = "SELECT * FROM aliases WHERE guild_id=?"
        params: list[Any] = [guild_id]
        if statuses:
            sql += f" AND status IN ({','.join('?' * len(statuses))})"
            params.extend(statuses)
        if user_ids is not None:
            ids = list(set(user_ids))
            if not ids:
                return []
            sql += f" AND user_id IN ({','.join('?' * len(ids))})"
            params.extend(ids)
        sql += " ORDER BY user_id, alias_norm"
        return await self._fetchall(sql, params)

    async def add_alias_observation(
        self,
        guild_id: int,
        alias_norm: str,
        user_id: int,
        message_id: int,
        observer_id: int,
        source: str,
    ) -> None:
        await self._write(
            "INSERT OR IGNORE INTO alias_observations(guild_id, alias_norm, user_id, message_id, "
            "observer_id, source, created_at) VALUES (?,?,?,?,?,?,?)",
            (guild_id, alias_norm, user_id, message_id, observer_id, source, time.time()),
        )

    async def add_ignore(self, guild_id: int, word_norm: str) -> None:
        await self._write(
            "INSERT OR IGNORE INTO alias_ignore(guild_id, word_norm) VALUES (?,?)",
            (guild_id, word_norm),
        )
        await self._write(
            "DELETE FROM aliases WHERE guild_id=? AND alias_norm=?", (guild_id, word_norm)
        )

    async def ignored_words(self, guild_id: int) -> set[str]:
        rows = await self._fetchall(
            "SELECT word_norm FROM alias_ignore WHERE guild_id=?", (guild_id,)
        )
        return {r[0] for r in rows}

    # ------------------------------------------------------------------ verdicts
    async def insert_verdict(self, v: VerdictRecord) -> int:
        async def body(conn: aiosqlite.Connection) -> int:
            cur = await conn.execute(
                "INSERT INTO verdicts(guild_id, channel_id, kind, message_ids, question, answer, "
                "winner, parties, snapshot, created_at, appeal_of, bot_message_id, final, "
                "cache_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    v.guild_id,
                    v.channel_id,
                    v.kind,
                    json.dumps(sorted(v.message_ids)),
                    v.question,
                    v.answer,
                    v.winner,
                    json.dumps(v.parties),
                    json.dumps(v.snapshot),
                    v.created_at,
                    v.appeal_of,
                    v.bot_message_id,
                    int(v.final),
                    v.cache_key or message_set_key(v.message_ids),
                ),
            )
            assert cur.lastrowid is not None  # noqa: S101
            return cur.lastrowid

        return await self._transaction(body)

    async def set_verdict_message(self, verdict_id: int, bot_message_id: int) -> None:
        await self._write(
            "UPDATE verdicts SET bot_message_id=? WHERE id=?", (bot_message_id, verdict_id)
        )

    async def recent_verdicts(self, channel_id: int, since: float) -> list[VerdictRecord]:
        rows = await self._fetchall(
            "SELECT * FROM verdicts WHERE channel_id=? AND created_at>=? ORDER BY created_at DESC",
            (channel_id, since),
        )
        return [_row_to_verdict(r) for r in rows]

    async def cached_verdict(
        self, channel_id: int, cache_key: str, since: float
    ) -> VerdictRecord | None:
        row = await self._fetchone(
            "SELECT * FROM verdicts WHERE channel_id=? AND cache_key=? AND created_at>=? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (channel_id, cache_key, since),
        )
        return _row_to_verdict(row) if row else None

    async def last_verdict(
        self, channel_id: int, *, kind: str | None = None
    ) -> VerdictRecord | None:
        """Newest verdict row in a channel (optionally only of ``kind``: verdict | appeal)."""
        sql = "SELECT * FROM verdicts WHERE channel_id=?"
        params: list[Any] = [channel_id]
        if kind is not None:
            sql += " AND kind=?"
            params.append(kind)
        row = await self._fetchone(sql + " ORDER BY created_at DESC, id DESC LIMIT 1", params)
        return _row_to_verdict(row) if row else None

    async def has_appeal_ruling(self, verdict_id: int) -> bool:
        """Whether an appeal of this verdict has already been ruled on."""
        row = await self._fetchone(
            "SELECT 1 FROM verdicts WHERE appeal_of=? LIMIT 1", (verdict_id,)
        )
        return row is not None

    async def verdict_by_bot_message(
        self, channel_id: int, bot_message_id: int
    ) -> VerdictRecord | None:
        row = await self._fetchone(
            "SELECT * FROM verdicts WHERE channel_id=? AND bot_message_id=?",
            (channel_id, bot_message_id),
        )
        return _row_to_verdict(row) if row else None

    async def record_appeal(self, verdict_id: int, user_id: int) -> bool:
        """Reserve the user's single appeal for this verdict. False if already used."""
        n = await self._write(
            "INSERT OR IGNORE INTO appeals(verdict_id, user_id, created_at) VALUES (?,?,?)",
            (verdict_id, user_id, time.time()),
        )
        return n > 0

    async def release_appeal(self, verdict_id: int, user_id: int) -> None:
        await self._write(
            "DELETE FROM appeals WHERE verdict_id=? AND user_id=? AND result_verdict_id IS NULL",
            (verdict_id, user_id),
        )

    async def complete_appeal(self, verdict_id: int, user_id: int, result_id: int) -> None:
        await self._write(
            "UPDATE appeals SET result_verdict_id=? WHERE verdict_id=? AND user_id=?",
            (result_id, verdict_id, user_id),
        )

    # ------------------------------------------------------------------ usage
    async def usage_today(self, guild_id: int, now: float | None = None) -> int:
        row = await self._fetchone(
            "SELECT requests FROM usage WHERE guild_id=? AND day=?",
            (guild_id, utc_day(now or time.time())),
        )
        return int(row[0]) if row else 0

    async def increment_usage(self, guild_id: int, now: float | None = None) -> int:
        day = utc_day(now or time.time())
        await self._write(
            "INSERT INTO usage(guild_id, day, requests) VALUES (?,?,1) "
            "ON CONFLICT(guild_id, day) DO UPDATE SET requests=requests+1",
            (guild_id, day),
        )
        return await self.usage_today(guild_id, now)

    # ------------------------------------------------------------------ metrics rollups
    async def add_daily_metrics(
        self, deltas: Mapping[tuple[str, int, str], float], now: float | None = None
    ) -> None:
        """Add (day, guild_id, key) -> delta to ``metrics_daily`` in one transaction; rows
        older than METRICS_KEEP_DAYS are dropped on the way."""
        if not deltas:
            return
        cutoff = utc_day((now or time.time()) - METRICS_KEEP_DAYS * 86400)
        rows = [(d, g, k, float(v)) for (d, g, k), v in deltas.items()]

        async def body(conn: aiosqlite.Connection) -> None:
            await conn.executemany(
                "INSERT INTO metrics_daily(day, guild_id, key, value) VALUES (?,?,?,?) "
                "ON CONFLICT(day, guild_id, key) DO UPDATE SET value=value+excluded.value",
                rows,
            )
            await conn.execute("DELETE FROM metrics_daily WHERE day < ?", (cutoff,))

        await self._transaction(body)

    async def daily_metrics(self, guild_id: int, since_day: str) -> dict[str, dict[str, float]]:
        """day -> key -> value for one guild, from ``since_day`` (YYYY-MM-DD, UTC) on."""
        out: dict[str, dict[str, float]] = {}
        for r in await self._fetchall(
            "SELECT day, key, value FROM metrics_daily WHERE guild_id=? AND day>=?",
            (guild_id, since_day),
        ):
            out.setdefault(r["day"], {})[r["key"]] = float(r["value"])
        return out

    # ------------------------------------------------------------------ import jobs
    async def upsert_import_job(
        self,
        channel_id: int,
        guild_id: int,
        root_id: int,
        *,
        stop_before: float | None,
        notice_channel_id: int | None,
    ) -> ImportJob:
        existing = await self.get_import_job(channel_id)
        if existing is None:
            await self._write(
                "INSERT INTO import_jobs(channel_id, guild_id, root_id, status, stop_before, "
                "notice_channel_id, started_at) VALUES (?,?,?,?,?,?,?)",
                (
                    channel_id,
                    guild_id,
                    root_id,
                    "pending",
                    stop_before,
                    notice_channel_id,
                    time.time(),
                ),
            )
        elif existing.status == "skipped":
            # Retry a job previously skipped for missing access (e.g. after a re-/watch).
            await self._write(
                "UPDATE import_jobs SET status='pending', failures=0, next_attempt_at=NULL, "
                "finished_at=NULL WHERE channel_id=?",
                (channel_id,),
            )
        elif existing.status == "done" and stop_before is None and existing.stop_before is not None:
            # A previously partial import is upgraded to a full one: continue older.
            await self._write(
                "UPDATE import_jobs SET status='pending', stop_before=NULL, finished_at=NULL, "
                "notice_channel_id=? WHERE channel_id=?",
                (notice_channel_id, channel_id),
            )
        job = await self.get_import_job(channel_id)
        assert job is not None  # noqa: S101
        return job

    async def get_import_job(self, channel_id: int) -> ImportJob | None:
        row = await self._fetchone("SELECT * FROM import_jobs WHERE channel_id=?", (channel_id,))
        return _row_to_job(row) if row else None

    async def list_import_jobs(
        self,
        *,
        guild_id: int | None = None,
        unfinished: bool = False,
        root_id: int | None = None,
    ) -> list[ImportJob]:
        sql = "SELECT * FROM import_jobs WHERE 1=1"
        params: list[Any] = []
        if guild_id is not None:
            sql += " AND guild_id=?"
            params.append(guild_id)
        if root_id is not None:
            sql += " AND root_id=?"
            params.append(root_id)
        if unfinished:
            sql += " AND status NOT IN ('done', 'skipped')"
        sql += " ORDER BY started_at, channel_id"
        return [_row_to_job(r) for r in await self._fetchall(sql, params)]

    async def checkpoint_import(
        self, channel_id: int, before_id: int, added: int, oldest_at: float | None
    ) -> None:
        await self._write(
            "UPDATE import_jobs SET status='running', before_id=?, imported=imported+?, "
            "oldest_at=CASE WHEN ? IS NULL THEN oldest_at "
            "WHEN oldest_at IS NULL OR ? < oldest_at THEN ? ELSE oldest_at END "
            "WHERE channel_id=?",
            (before_id, added, oldest_at, oldest_at, oldest_at, channel_id),
        )

    async def finish_import(self, channel_id: int, status: str = "done") -> None:
        await self._write(
            "UPDATE import_jobs SET status=?, finished_at=?, next_attempt_at=NULL "
            "WHERE channel_id=?",
            (status, time.time(), channel_id),
        )

    async def import_failed(self, channel_id: int, next_attempt_at: float) -> int:
        """Record a failed import attempt; returns the new failure count."""
        await self._write(
            "UPDATE import_jobs SET failures=failures+1, next_attempt_at=? WHERE channel_id=?",
            (next_attempt_at, channel_id),
        )
        job = await self.get_import_job(channel_id)
        return job.failures if job else 0

    async def import_succeeded(self, channel_id: int) -> None:
        await self._write(
            "UPDATE import_jobs SET failures=0, next_attempt_at=NULL WHERE channel_id=? "
            "AND (failures<>0 OR next_attempt_at IS NOT NULL)",
            (channel_id,),
        )

    async def clear_import_notice(self, root_id: int) -> bool:
        """Claim the import notice of a /watch: True for exactly one caller (the one whose
        UPDATE cleared it), so concurrent announcers never post it twice."""
        n = await self._write(
            "UPDATE import_jobs SET notice_channel_id=NULL "
            "WHERE root_id=? AND notice_channel_id IS NOT NULL",
            (root_id,),
        )
        return n > 0


def _non_empty_file(path: str) -> bool:
    try:
        return Path(path).stat().st_size > 0
    except OSError:
        return False


async def _startup_check(conn: aiosqlite.Connection, mode: str) -> None:
    """``PRAGMA quick_check`` (or ``integrity_check``) before anything writes to the file."""
    pragma = "integrity_check" if mode == "full" else "quick_check"
    t0 = time.monotonic()
    async with conn.execute(f"PRAGMA {pragma}(20)") as cur:
        rows = [str(r[0]) for r in await cur.fetchall()]
    took = time.monotonic() - t0
    if rows != ["ok"]:
        raise DatabaseCorrupt(f"{pragma} failed: " + "; ".join(rows[:5]))
    log.info("Database %s ok (%.1fs)", pragma, took)


def _row_to_watched(r: aiosqlite.Row) -> WatchedChannel:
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
    )


def _row_to_job(r: aiosqlite.Row) -> ImportJob:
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


def _row_to_verdict(r: aiosqlite.Row) -> VerdictRecord:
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
    )
