"""SQLite backups: one verified snapshot routine shared by the nightly job, the startup
catch-up, the pre-migration safety copy and the admin CLI.

A snapshot is an online copy (SQLite backup API, stepwise on its own connection so the bot's
connection is never blocked) written to a hidden temp file in the backup directory, switched to
a self-contained rollback-journal file, checked with ``PRAGMA integrity_check``, fsynced and
only then renamed into place. A file named ``arbiter-*.sqlite3`` / ``pre-migrate-*.sqlite3``
therefore always is a complete, verified database.

Retention: only regular ``arbiter-*.sqlite3`` files are pruned (newest ``BACKUP_KEEP`` kept).
``pre-migrate-v<a>-to-v<b>-*.sqlite3`` files are never deleted by age; only one (the newest) is
kept per from/to pair, and an existing one is reused if a migration is retried.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from arbiter.db import Database

log = logging.getLogger(__name__)

REGULAR_GLOB = "arbiter-*.sqlite3"
PRE_MIGRATE_PREFIX = "pre-migrate-"
STAMP_FORMAT = "%Y%m%d-%H%M%S"
CATCHUP_AFTER_SECONDS = 24 * 3600
STALE_AFTER_SECONDS = 36 * 3600
META_LAST = "backup.last"
META_LAST_OK = "backup.last_ok"


class BackupError(RuntimeError):
    """A backup could not be written or did not pass verification."""


@dataclass(frozen=True, slots=True)
class BackupResult:
    at: float
    path: str
    size: int
    ok: bool
    reason: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: str | None) -> BackupResult | None:
        if not raw:
            return None
        try:
            d = json.loads(raw)
            return cls(
                at=float(d["at"]),
                path=str(d["path"]),
                size=int(d["size"]),
                ok=bool(d["ok"]),
                reason=str(d.get("reason", "")),
            )
        except (ValueError, KeyError, TypeError):
            return None


def stamp(now: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if now is None else now, UTC).strftime(STAMP_FORMAT)


def regular_backup_name(now: float | None = None) -> str:
    return f"arbiter-{stamp(now)}.sqlite3"


def pre_migrate_name(from_v: int, to_v: int, now: float | None = None) -> str:
    return f"{PRE_MIGRATE_PREFIX}v{from_v}-to-v{to_v}-{stamp(now)}Z.sqlite3"


# ---------------------------------------------------------------------------
# Low-level, synchronous (run in a worker thread)
# ---------------------------------------------------------------------------
def _query_ro(path: str | Path, *sql: str) -> list[list[tuple]]:
    """Run queries on a read-only connection. Falls back to ``immutable=1`` for WAL-mode
    copies (older backups) in a directory we cannot create a ``-shm`` file in."""
    last: sqlite3.Error | None = None
    for opts in ("mode=ro", "mode=ro&immutable=1"):
        try:
            con = sqlite3.connect(f"file:{Path(path)}?{opts}", uri=True)
            try:
                return [con.execute(q).fetchall() for q in sql]
            finally:
                con.close()
        except sqlite3.OperationalError as exc:
            last = exc
            if "readonly" not in str(exc) and "unable to open" not in str(exc):
                break
    assert last is not None  # noqa: S101
    raise last


def integrity_check(path: str | Path) -> str:
    """``PRAGMA integrity_check`` on ``path`` (read-only). Returns "ok" or the problems."""
    try:
        (rows,) = _query_ro(path, "PRAGMA integrity_check")
    except sqlite3.Error as exc:
        return f"cannot check: {exc}"
    msgs = [str(r[0]) for r in rows]
    return "ok" if msgs == ["ok"] else "; ".join(msgs)[:300]


def _fsync_path(path: Path, *, directory: bool = False) -> None:
    flags = os.O_RDONLY | (getattr(os, "O_DIRECTORY", 0) if directory else 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        if directory:
            return  # not supported on every platform/filesystem; the file itself is synced
        raise
    try:
        os.fsync(fd)
    except OSError:
        if not directory:
            raise
    finally:
        os.close(fd)


TEMP_SUFFIXES = ("", "-journal", "-wal", "-shm")
STALE_TEMP_SECONDS = 3600


def sweep_stale_temps(
    backup_dir: Path, now: float | None = None, max_age: float = STALE_TEMP_SECONDS
) -> list[Path]:
    """Remove hidden temp files (``.<name>.tmp`` and its ``-journal``/``-wal``/``-shm``) left
    behind by a backup that was killed midway, if older than ``max_age``."""
    now = time.time() if now is None else now
    removed: list[Path] = []
    for p in Path(backup_dir).glob(".*.sqlite3.tmp*"):
        try:
            if now - p.stat().st_mtime > max_age:
                p.unlink()
                removed.append(p)
        except OSError:
            continue
    if removed:
        log.info("Removed %d stale backup temp file(s) in %s", len(removed), backup_dir)
    return removed


def snapshot(src: str, dest: Path) -> int:
    """Write a verified copy of the database at ``src`` to ``dest`` atomically.

    Raises :class:`BackupError` on any failure (the temp file is removed; ``dest`` is never
    created). Returns the size of ``dest`` in bytes.
    """
    dest = Path(dest)
    tmp = dest.with_name(f".{dest.name}.tmp")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        sweep_stale_temps(dest.parent)
        _cleanup(tmp)
        source = sqlite3.connect(src)
        try:
            target = sqlite3.connect(tmp)
            try:
                # One step (pages=-1): copies from a single consistent WAL read snapshot and
                # does not block writers. Stepwise copying restarts from page 0 whenever
                # another connection commits between steps and may never finish.
                source.backup(target, pages=-1)
                # Self-contained single file: no -wal/-shm needed to read or restore it.
                target.execute("PRAGMA journal_mode=DELETE")
            finally:
                target.close()
        finally:
            source.close()
        result = integrity_check(tmp)
        if result != "ok":
            raise BackupError(f"integrity_check failed on the copy: {result}")
        _fsync_path(tmp)
        os.replace(tmp, dest)
        _fsync_path(dest.parent, directory=True)
        return dest.stat().st_size
    except BackupError:
        _cleanup(tmp)
        raise
    except (OSError, sqlite3.Error) as exc:
        _cleanup(tmp)
        raise BackupError(f"{type(exc).__name__}: {exc}") from exc


def _cleanup(tmp: Path) -> None:
    for p in (Path(f"{tmp}{suffix}") for suffix in TEMP_SUFFIXES):
        with contextlib.suppress(OSError):
            p.unlink()


def prune_backups(backup_dir: Path, keep: int) -> list[Path]:
    """Delete all but the newest ``keep`` regular backups; returns removed paths.

    Only ``arbiter-*.sqlite3`` is considered: pre-migrate snapshots are never pruned."""
    backups = sorted(Path(backup_dir).glob(REGULAR_GLOB))
    removed = backups[:-keep] if keep > 0 else []
    for old in removed:
        with contextlib.suppress(OSError):
            old.unlink()
    return removed


def _looks_like_sqlite(p: Path) -> bool:
    try:
        with p.open("rb") as f:
            return f.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def existing_pre_migrate(backup_dir: Path, from_v: int, to_v: int) -> Path | None:
    """Newest usable ``pre-migrate-v<from>-to-v<to>-*`` copy (exists, non-empty, SQLite header).

    A previous start that backed up but then failed to migrate left it; the data cannot have
    changed since (nothing runs on an unmigrated DB), so it is reused instead of piling up a
    new full copy on every restart."""
    for p in sorted(Path(backup_dir).glob(f"{PRE_MIGRATE_PREFIX}v{from_v}-to-v{to_v}-*"))[::-1]:
        if p.suffix == ".sqlite3" and p.is_file() and _looks_like_sqlite(p):
            return p
    return None


def prune_pre_migrate_pair(backup_dir: Path, from_v: int, to_v: int, keep: Path) -> list[Path]:
    """Keep only ``keep`` among the pre-migrate copies for this from/to pair."""
    removed = []
    for p in Path(backup_dir).glob(f"{PRE_MIGRATE_PREFIX}v{from_v}-to-v{to_v}-*.sqlite3"):
        if p != keep:
            with contextlib.suppress(OSError):
                p.unlink()
                removed.append(p)
    return removed


def newest_regular_backup_at(backup_dir: Path) -> float | None:
    """Time of the newest regular backup (from its file name, else its mtime), or None."""
    newest: float | None = None
    for p in Path(backup_dir).glob(REGULAR_GLOB):
        try:
            ts = (
                datetime.strptime(p.stem.removeprefix("arbiter-"), STAMP_FORMAT)
                .replace(tzinfo=UTC)
                .timestamp()
            )
        except ValueError:
            try:
                ts = p.stat().st_mtime
            except OSError:
                continue
        newest = ts if newest is None else max(newest, ts)
    return newest


def needs_catchup(
    backup_dir: Path, now: float | None = None, max_age: float = CATCHUP_AFTER_SECONDS
) -> bool:
    """True when no regular backup exists or the newest is older than ``max_age``."""
    newest = newest_regular_backup_at(backup_dir)
    now = time.time() if now is None else now
    return newest is None or now - newest > max_age


@dataclass(frozen=True, slots=True)
class VerifyResult:
    ok: bool
    integrity: str
    schema_version: int | None = None
    messages: int | None = None


def verify_backup(path: str | Path) -> VerifyResult:
    """Integrity check + schema version + message count of a backup file (read-only)."""
    p = Path(path)
    if not p.is_file():
        return VerifyResult(False, f"no such file: {p}")
    result = integrity_check(p)
    if result != "ok":
        return VerifyResult(False, result)
    try:
        v_rows, c_rows = _query_ro(
            p, "SELECT MAX(version) FROM schema_version", "SELECT COUNT(*) FROM messages"
        )
        version, count = v_rows[0][0], c_rows[0][0]
    except sqlite3.Error as exc:
        return VerifyResult(False, f"not an Arbiter database: {exc}")
    return VerifyResult(True, "ok", int(version or 0), int(count))


# ---------------------------------------------------------------------------
# High level (async, records the outcome in the database)
# ---------------------------------------------------------------------------
async def run_backup(db: Database, backup_dir: Path, keep: int = 7) -> BackupResult:
    """Regular backup: verified snapshot to ``backup_dir/arbiter-<UTC stamp>.sqlite3``, prune to
    ``keep`` regular files, and record the outcome. Never raises for backup problems: check
    ``result.ok``."""
    now = time.time()
    dest = Path(backup_dir) / regular_backup_name(now)
    if db.path == ":memory:":
        result = BackupResult(now, str(dest), 0, False, "cannot back up an in-memory database")
    else:
        try:
            size = await asyncio.to_thread(snapshot, db.path, dest)
            result = BackupResult(now, str(dest), size, True)
        except BackupError as exc:
            result = BackupResult(now, str(dest), 0, False, str(exc))
    if result.ok:
        try:
            await asyncio.to_thread(prune_backups, Path(backup_dir), keep)
        except OSError as exc:  # pragma: no cover - pruning is best effort
            log.warning("could not prune old backups in %s: %s", backup_dir, exc)
        log.info("Backup written to %s (%s)", result.path, format_size(result.size))
    else:
        log.error("Backup to %s FAILED: %s", result.path, result.reason)
    try:
        await db.set_meta(META_LAST, result.to_json())
        if result.ok:
            await db.set_meta(META_LAST_OK, result.to_json())
    except Exception:  # noqa: BLE001 - recording the outcome must not mask the result
        log.exception("could not record backup result")
    return result


async def backup_state(db: Database) -> tuple[BackupResult | None, BackupResult | None]:
    """(last attempt, last successful) as recorded by :func:`run_backup`."""
    return (
        BackupResult.from_json(await db.get_meta(META_LAST)),
        BackupResult.from_json(await db.get_meta(META_LAST_OK)),
    )


def is_stale(
    last_ok: BackupResult | None, now: float, max_age: float = STALE_AFTER_SECONDS
) -> bool:
    return last_ok is None or now - last_ok.at > max_age


def format_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"  # pragma: no cover


def format_age(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 3600:
        return f"{seconds / 60:.0f} min"
    if seconds < 48 * 3600:
        return f"{seconds / 3600:.0f} h"
    return f"{seconds / 86400:.1f} days"


def status_line(last: BackupResult | None, last_ok: BackupResult | None, now: float) -> str:
    """One line for /arbiter status."""

    def when(r: BackupResult) -> str:
        return datetime.fromtimestamp(r.at, UTC).strftime("%Y-%m-%d %H:%M UTC")

    if last is None and last_ok is None:
        return "Last backup: ⚠ none recorded yet"
    if last is not None and not last.ok:
        line = f"Last backup: {when(last)} ⚠ failed: {last.reason[:150]}"
        if last_ok is not None:
            line += f" · last good {when(last_ok)}"
    else:
        ref = last if last is not None else last_ok
        assert ref is not None  # noqa: S101
        line = f"Last backup: {when(ref)} ✓ {format_size(ref.size)}"
    if is_stale(last_ok, now):
        if last_ok is None:
            line += " · ⚠ no successful backup yet"
        else:
            line += f" · ⚠ last successful backup is {format_age(now - last_ok.at)} old"
    return line
