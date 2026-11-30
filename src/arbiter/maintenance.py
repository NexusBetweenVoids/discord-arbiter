"""Periodic SQLite upkeep and storage stats.

Maintenance runs once a day right after the nightly backup, on its **own** ``sqlite3``
connection in a worker thread, so the event loop is never blocked and the bot's connection
keeps working (it waits at most ``busy_timeout`` for the short locks taken here):

* ``PRAGMA optimize`` (bounded by ``analysis_limit``) refreshes planner statistics.
* Daily, the FTS5 index is merged incrementally (``'merge'`` with a negative page count, the
  stepwise equivalent of ``'optimize'``): every step is its own short write transaction, so
  the write lock is never held for long, and the work is bounded by a time budget. Once the
  merge has finished, a final ``'optimize'`` (cheap on a merged index) drops what is left of
  deleted messages' index entries (owner decision 2026-11-30: deleted data shouldn't linger).
  The connection uses ``secure_delete`` like the bot's, so freed pages are zeroed.
* ``PRAGMA wal_checkpoint(TRUNCATE)`` when the ``-wal`` file has grown past a threshold
  (a PASSIVE checkpoint first does the bulk of the copying without blocking anyone).

The outcome is recorded in the ``meta`` table (``maintenance.last``) and logged with its
duration.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from arbiter.backup import format_size

if TYPE_CHECKING:
    from arbiter.db import Database

log = logging.getLogger(__name__)

META_LAST = "maintenance.last"
META_FTS_LAST = "maintenance.fts_last"
FTS_TABLE = "messages_fts"
FTS_EVERY_SECONDS = 86400
WAL_TRUNCATE_BYTES = 64 * 1024 * 1024
ANALYSIS_LIMIT = 400
FTS_MERGE_PAGES = 500
FTS_BUDGET_SECONDS = 120.0
FTS_STEP_PAUSE = 0.05
BUSY_TIMEOUT_MS = 5000

_stop = threading.Event()


def request_stop() -> None:
    """Shutdown: a running maintenance stops after its current (short) step."""
    _stop.set()


LOW_DISK_BYTES = 1024**3
LOW_DISK_FRACTION = 0.10


@dataclass(frozen=True, slots=True)
class MaintenanceResult:
    at: float
    duration: float
    ok: bool
    optimized: bool = False
    fts_steps: int = 0
    fts_complete: bool = False
    checkpointed: bool = False
    wal_before: int = 0
    wal_after: int = 0
    error: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: str | None) -> MaintenanceResult | None:
        if not raw:
            return None
        try:
            return cls(**json.loads(raw))
        except (ValueError, TypeError):
            return None


def status_part(result: MaintenanceResult | None) -> str:
    """``maintenance 03:01 UTC ✓`` for the /arbiter status backup line ("" if none yet)."""
    if result is None:
        return ""
    when = datetime.fromtimestamp(result.at, UTC).strftime("%m-%d %H:%M UTC")
    if result.ok:
        return f"maintenance {when} ✓"
    return f"maintenance {when} ⚠ failed: {result.error[:80]}"


def wal_size(db_path: str | Path) -> int:
    try:
        return Path(f"{db_path}-wal").stat().st_size
    except OSError:
        return 0


def _connect(db_path: str) -> sqlite3.Connection:
    con = sqlite3.connect(db_path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    con.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    con.execute("PRAGMA secure_delete=ON")
    return con


def optimize(con: sqlite3.Connection) -> None:
    """Bounded ANALYZE of the tables that need it. 0x10002 = look at every table, not only
    those this (fresh) connection has queried (SQLite >= 3.46; older versions ignore it)."""
    con.execute(f"PRAGMA analysis_limit={ANALYSIS_LIMIT}")
    con.execute("PRAGMA optimize=0x10002")


def fts_merge(
    con: sqlite3.Connection,
    *,
    budget: float = FTS_BUDGET_SECONDS,
    pages: int = FTS_MERGE_PAGES,
    pause: float = FTS_STEP_PAUSE,
) -> tuple[int, bool]:
    """Incrementally merge the FTS5 b-trees down to one segment (stepwise 'optimize').

    Returns (steps, complete). Each step is one short autocommit write; stops when a step
    did no work (FTS5 docs: fewer than 2 changes) or the time budget is spent."""
    start = time.monotonic()
    steps = 0
    while True:
        before = con.total_changes
        con.execute(
            f"INSERT INTO {FTS_TABLE}({FTS_TABLE}, rank) VALUES('merge', ?)",
            (-abs(pages),),
        )
        steps += 1
        if con.total_changes - before < 2:
            # Fully merged: 'optimize' is now cheap and leaves exactly one clean segment.
            con.execute(f"INSERT INTO {FTS_TABLE}({FTS_TABLE}) VALUES('optimize')")
            return steps, True
        if time.monotonic() - start >= budget or _stop.is_set():
            return steps, False
        time.sleep(pause)  # let the bot's writers in between steps


def checkpoint(con: sqlite3.Connection) -> None:
    con.execute("PRAGMA wal_checkpoint(PASSIVE)")
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def run_sync(
    db_path: str,
    *,
    do_fts: bool,
    wal_threshold: int = WAL_TRUNCATE_BYTES,
    fts_budget: float = FTS_BUDGET_SECONDS,
) -> MaintenanceResult:
    """All maintenance steps on a private connection (call via ``asyncio.to_thread``)."""
    t0 = time.monotonic()
    at = time.time()
    optimized = checkpointed = fts_complete = False
    fts_steps = 0
    wal_before = wal_size(db_path)
    try:
        con = _connect(db_path)
        try:
            optimize(con)
            optimized = True
            if do_fts and not _stop.is_set():
                fts_steps, fts_complete = fts_merge(con, budget=fts_budget)
            if wal_size(db_path) > wal_threshold and not _stop.is_set():
                checkpoint(con)
                checkpointed = True
        finally:
            con.close()
    except sqlite3.Error as exc:
        return MaintenanceResult(
            at,
            time.monotonic() - t0,
            False,
            optimized,
            fts_steps,
            fts_complete,
            checkpointed,
            wal_before,
            wal_size(db_path),
            f"{type(exc).__name__}: {exc}",
        )
    return MaintenanceResult(
        at,
        time.monotonic() - t0,
        True,
        optimized,
        fts_steps,
        fts_complete,
        checkpointed,
        wal_before,
        wal_size(db_path),
    )


async def run_maintenance(
    db: Database,
    *,
    now: float | None = None,
    wal_threshold: int = WAL_TRUNCATE_BYTES,
    fts_every: float = FTS_EVERY_SECONDS,
    fts_budget: float = FTS_BUDGET_SECONDS,
) -> MaintenanceResult | None:
    """Daily maintenance; FTS merge when the last one is older than ``fts_every``. Never
    raises for SQLite problems (logged + recorded). None for an in-memory database."""
    if db.path == ":memory:":
        return None
    _stop.clear()  # only one maintenance runs at a time (after the nightly backup)
    now = time.time() if now is None else now
    last_fts = _float(await db.get_meta(META_FTS_LAST))
    do_fts = last_fts is None or now - last_fts >= fts_every
    result = await asyncio.to_thread(
        run_sync, db.path, do_fts=do_fts, wal_threshold=wal_threshold, fts_budget=fts_budget
    )
    if result.ok:
        log.info(
            "Maintenance done in %.1fs: optimize, %s, %s",
            result.duration,
            f"FTS merge {result.fts_steps} step(s)"
            + ("" if result.fts_complete else " (budget spent, continues tomorrow)")
            if do_fts
            else "FTS merge not due",
            f"WAL checkpoint {format_size(result.wal_before)} -> {format_size(result.wal_after)}"
            if result.checkpointed
            else f"WAL {format_size(result.wal_after)}",
        )
    else:
        log.warning("Maintenance failed after %.1fs: %s", result.duration, result.error)
    try:
        await db.set_meta(META_LAST, result.to_json())
        if do_fts and result.fts_steps and result.ok:
            await db.set_meta(META_FTS_LAST, f"{now:.0f}")
    except Exception:  # recording must not mask the result
        log.exception("could not record maintenance result")
    return result


def _float(raw: str | None) -> float | None:
    try:
        return float(raw) if raw else None
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Storage stats for /arbiter status
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class StorageStats:
    db_size: int
    wal_size: int
    free: int | None
    total: int | None


def storage_stats(db_path: str | Path) -> StorageStats:
    p = Path(db_path)
    try:
        size = p.stat().st_size
    except OSError:
        size = 0
    try:
        du = shutil.disk_usage(p.parent)
        free, total = du.free, du.total
    except OSError:
        free = total = None
    return StorageStats(size, wal_size(p), free, total)


def low_disk(stats: StorageStats) -> bool:
    if stats.free is None or not stats.total:
        return False
    return stats.free < LOW_DISK_BYTES or stats.free / stats.total < LOW_DISK_FRACTION


def storage_line(stats: StorageStats, messages: int) -> str:
    """One line: ``DB 1.2 GB (+WAL 3.1 MB) · 412,345 msgs · free 50.0 GB (42%)``."""
    line = f"Storage: DB {format_size(stats.db_size)}"
    if stats.wal_size:
        line += f" (+WAL {format_size(stats.wal_size)})"
    line += f" · {messages:,} msgs"
    if stats.free is not None and stats.total:
        pct = 100 * stats.free / stats.total
        line += f" · free {format_size(stats.free)} ({pct:.0f}%)"
        if low_disk(stats):
            line += " ⚠ low disk space"
    return line
