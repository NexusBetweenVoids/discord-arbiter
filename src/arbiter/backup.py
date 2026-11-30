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
``pre-restore-*.sqlite3`` (the live database as it was right before ``admin restore``) are
never pruned either.

Optional second copy: when ``BACKUP_COPY_DIR`` is set, every successful regular backup is also
copied there (atomically, verified, same retention). A failed copy is logged and shown in
``/arbiter status`` but never fails the backup itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import sqlite3
import stat
import threading
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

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
META_COPY_LAST = "backup.copy_last"
PRE_RESTORE_PREFIX = "pre-restore-"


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


def pre_restore_name(now: float | None = None) -> str:
    return f"{PRE_RESTORE_PREFIX}{stamp(now)}Z.sqlite3"


# ---------------------------------------------------------------------------
# Low-level, synchronous (run in a worker thread)
# ---------------------------------------------------------------------------
def _query_ro(path: str | Path, *sql: str) -> list[list[tuple[Any, ...]]]:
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


# Databases and backups hold private chat history: owner-only, whatever the umask
# (also on a shared BACKUP_COPY_DIR / NAS and the host's bind mount).
PRIVATE_MODE = 0o600


def make_private(path: str | Path, *, sidecars: bool = False) -> None:
    """chmod 600 ``path`` (and its -wal/-shm/-journal with ``sidecars``); best effort: a
    file we don't own (e.g. an operator's copy) is left alone."""
    parts = [Path(path)]
    if sidecars:
        parts += [Path(f"{path}{s}") for s in ("-wal", "-shm", "-journal")]
    for p in parts:
        with contextlib.suppress(OSError):
            if p.exists() and (p.stat().st_mode & 0o777) != PRIVATE_MODE:
                os.chmod(p, PRIVATE_MODE)


PRIVATE_DIR_MODE = 0o700


def tighten_permissions(
    backup_dir: Path, copy_dir: Path | None = None, instance: str = "arbiter"
) -> list[Path]:
    """Startup, best effort: backups written before round 10 may still be 644 in a 755
    folder. ``backup_dir`` becomes 700 and every ``*.sqlite3`` in it and in
    ``copy_dir/instance`` 600. Symlinks and files we don't own are left alone (OSError is
    ignored). Returns the paths changed."""
    changed: list[Path] = []

    def fix(p: Path, mode: int) -> None:
        with contextlib.suppress(OSError):
            st = p.lstat()
            if stat.S_ISLNK(st.st_mode) or (st.st_mode & 0o777) == mode:
                return
            os.chmod(p, mode)
            changed.append(p)

    backup_dir = Path(backup_dir)
    if backup_dir.is_dir():
        fix(backup_dir, PRIVATE_DIR_MODE)
    dirs = [backup_dir] + ([Path(copy_dir) / instance] if copy_dir is not None else [])
    for d in dirs:
        with contextlib.suppress(OSError):
            if not d.is_dir():
                continue
            for f in d.glob("*.sqlite3"):
                fix(f, PRIVATE_MODE)
    return changed


COPY_DIR_PERMS_TIMEOUT = 30.0


async def tighten_copy_dir(
    copy_dir: Path, instance: str, wait: float = COPY_DIR_PERMS_TIMEOUT
) -> list[Path] | None:
    """:func:`tighten_permissions` for ``copy_dir/instance`` (often a NAS mount) in a daemon
    thread, waited for at most ``wait`` s: a stuck mount can neither block startup nor
    keep the process from exiting. Logs only when a mode actually changed. None on timeout."""
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[list[Path]] = loop.create_future()

    def work() -> None:
        try:
            res: list[Path] | BaseException = _tighten_files(Path(copy_dir) / instance)
        except BaseException as exc:  # noqa: BLE001 - handed to the loop
            res = exc
        with contextlib.suppress(RuntimeError):  # loop already closed
            loop.call_soon_threadsafe(_settle, fut, res)

    threading.Thread(target=work, name="copy-dir-perms", daemon=True).start()
    try:
        changed = await asyncio.wait_for(asyncio.shield(fut), wait)
    except TimeoutError:
        log.warning(
            "BACKUP_COPY_DIR %s: permission check still running after %.0fs (stuck mount?); "
            "not waiting for it",
            copy_dir,
            wait,
        )
        return None
    except Exception as exc:  # noqa: BLE001 - best effort
        log.warning("BACKUP_COPY_DIR %s: permission check failed: %s", copy_dir, exc)
        return None
    if changed:
        log.info("Made %d backup copy file(s) in %s owner-only", len(changed), copy_dir)
    return changed


def _settle(fut: asyncio.Future[list[Path]], res: object) -> None:
    if fut.done():
        return
    if isinstance(res, BaseException):
        fut.set_exception(res)
    else:
        fut.set_result(res)  # type: ignore[arg-type]


def _tighten_files(d: Path) -> list[Path]:
    changed: list[Path] = []
    with contextlib.suppress(OSError):
        if not d.is_dir():
            return changed
        for f in d.glob("*.sqlite3"):
            with contextlib.suppress(OSError):
                st = f.lstat()
                if stat.S_ISLNK(st.st_mode) or (st.st_mode & 0o777) == PRIVATE_MODE:
                    continue
                os.chmod(f, PRIVATE_MODE)
                changed.append(f)
    return changed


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
        os.chmod(tmp, PRIVATE_MODE)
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
    removed: list[Path] = []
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


DEFAULT_INSTANCE = "arbiter"


def copy_to_dir(
    src: str | Path, copy_root: str | Path, keep: int, instance: str = DEFAULT_INSTANCE
) -> Path:
    """Copy a verified backup file into ``copy_root/<instance>/`` (``BACKUP_COPY_DIR`` /
    ``ARBITER_INSTANCE``) atomically and prune that subfolder to the newest ``keep`` regular
    backups. Returns the destination.

    Pruning only ever looks inside this instance's own subfolder, so a shared NAS folder never
    loses another instance's files. ``copy_root`` must already exist: it is meant to be a
    separate bind mount (NAS, another disk), and silently creating it inside the container would
    hide a missing mount. Raises :class:`BackupError` on any failure; the temp file is
    removed."""
    src, copy_root = Path(src), Path(copy_root)
    if not copy_root.is_dir():
        raise BackupError(f"copy dir {copy_root} does not exist (is the volume mounted?)")
    copy_dir = copy_root / instance
    dest = copy_dir / src.name
    tmp = copy_dir / f".{src.name}.tmp"
    try:
        copy_dir.mkdir(exist_ok=True)
        sweep_stale_temps(copy_dir)
        _cleanup(tmp)
        shutil.copyfile(src, tmp)
        if tmp.stat().st_size != src.stat().st_size:
            raise BackupError("size mismatch after copying")
        result = integrity_check(tmp)
        if result != "ok":
            raise BackupError(f"integrity_check failed on the copy: {result}")
        # Best effort: NFS all_squash / sshfs / SMB mounts may refuse chmod (EPERM); the copy
        # itself matters more than its mode there.
        with contextlib.suppress(OSError):
            os.chmod(tmp, PRIVATE_MODE)
        _fsync_path(tmp)
        os.replace(tmp, dest)
        _fsync_path(copy_dir, directory=True)
    except BackupError:
        _cleanup(tmp)
        raise
    except (OSError, sqlite3.Error) as exc:
        _cleanup(tmp)
        raise BackupError(f"{type(exc).__name__}: {exc}") from exc
    prune_backups(copy_dir, keep)
    return dest


# ---------------------------------------------------------------------------
# Restore (admin CLI, bot stopped)
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class RestoreResult:
    restored_from: Path
    db_path: Path
    schema_version: int
    messages: int
    size: int
    pre_restore: Path | None  # snapshot of the replaced database (None: there was none)
    pre_restore_raw: bool = False  # True: raw file copy (the old DB could not be snapshotted)


def _raw_copy(db: Path, dest: Path) -> None:
    """Byte copy of a database and its -wal/-shm (used only when a verified snapshot of a
    damaged database is impossible and the operator forced the restore)."""
    for suffix in ("", "-wal", "-shm"):
        part = Path(f"{db}{suffix}")
        if part.exists():
            shutil.copyfile(part, Path(f"{dest}{suffix}"))
            make_private(Path(f"{dest}{suffix}"))


def restore(
    src: str | Path,
    db_path: str | Path,
    backup_dir: str | Path,
    *,
    max_schema: int,
    force: bool = False,
    now: float | None = None,
) -> RestoreResult:
    """Replace the database at ``db_path`` with the backup ``src``. The bot must be stopped.

    1. ``src`` is verified (integrity, readable schema version not newer than ``max_schema``).
    2. The current database (if any) is snapshotted to ``backup_dir/pre-restore-<UTC>Z.sqlite3``
       (verified, never pruned). If that is impossible (damaged DB), the restore is refused
       unless ``force``, in which case the raw files are copied there instead.
    3. ``src`` is copied next to the database, checked again, fsynced, the old ``-wal``/``-shm``
       are removed and the copy is renamed over the database (atomic).

    The caller must hold the instance lock (:mod:`arbiter.lockfile`), i.e. the bot is stopped.

    Raises :class:`BackupError` with an operator-readable reason; the live DB is untouched then.
    """
    src, db, bdir = Path(src), Path(db_path), Path(backup_dir)
    if db.exists() and src.resolve() == db.resolve():
        raise BackupError("the backup file is the live database itself")
    v = verify_backup(src)
    if not v.ok:
        raise BackupError(f"backup failed verification: {v.integrity}")
    assert v.schema_version is not None  # noqa: S101
    assert v.messages is not None  # noqa: S101
    if v.schema_version < 1:
        raise BackupError("backup has no schema version: not an Arbiter database")
    if v.schema_version > max_schema:
        raise BackupError(
            f"backup is schema v{v.schema_version} but this version of Arbiter only knows "
            f"v{max_schema}: restore it with a newer image"
        )

    pre: Path | None = None
    raw = False
    if db.exists():
        pre = bdir / pre_restore_name(now)
        try:
            snapshot(str(db), pre)
        except BackupError as exc:
            if not force:
                raise BackupError(
                    f"could not snapshot the current database first ({exc}); nothing was "
                    "changed. Re-run with --force to restore anyway (its raw files are then "
                    f"copied to {pre})"
                ) from exc
            try:
                bdir.mkdir(parents=True, exist_ok=True)
                _raw_copy(db, pre)
            except OSError as raw_exc:
                raise BackupError(f"could not copy the current database: {raw_exc}") from raw_exc
            raw = True

    db.parent.mkdir(parents=True, exist_ok=True)
    tmp = db.with_name(f".{db.name}.restore.tmp")
    try:
        _cleanup(tmp)
        shutil.copyfile(src, tmp)
        result = integrity_check(tmp)
        for suffix in ("-wal", "-shm"):  # a read-only check of a WAL-mode copy may leave these
            with contextlib.suppress(OSError):
                Path(f"{tmp}{suffix}").unlink()
        if result != "ok":
            raise BackupError(f"integrity_check failed on the copied file: {result}")
        os.chmod(tmp, PRIVATE_MODE)
        if db.exists() and os.geteuid() == 0:  # pragma: no cover - keep the bot's ownership
            st = db.stat()
            os.chown(tmp, st.st_uid, st.st_gid)
        _fsync_path(tmp)
        # Unlink the old -wal/-shm BEFORE the rename (and with the instance lock held, so no
        # connection is open). SQLite does not tie a WAL file to a particular database file:
        # recovery would replay any frames with valid checksums onto whatever main file sits
        # next to it. If we renamed first and crashed before unlinking, the next open would
        # apply the old database's WAL to the restored file and corrupt it. Unlinking first
        # risks only the old database's recent commits on a crash in between, and those are in
        # the pre-restore snapshot taken above.
        for suffix in ("-wal", "-shm", "-journal"):
            with contextlib.suppress(FileNotFoundError):
                Path(f"{db}{suffix}").unlink()
        os.replace(tmp, db)
        _fsync_path(db.parent, directory=True)
    except BackupError:
        _cleanup(tmp)
        raise
    except (OSError, sqlite3.Error) as exc:
        _cleanup(tmp)
        raise BackupError(f"{type(exc).__name__}: {exc}") from exc
    return RestoreResult(src, db, v.schema_version, v.messages, db.stat().st_size, pre, raw)


@dataclass(frozen=True, slots=True)
class CopyResult:
    at: float
    path: str
    ok: bool
    reason: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: str | None) -> CopyResult | None:
        if not raw:
            return None
        try:
            d = json.loads(raw)
            return cls(float(d["at"]), str(d["path"]), bool(d["ok"]), str(d.get("reason", "")))
        except (ValueError, KeyError, TypeError):
            return None


# ---------------------------------------------------------------------------
# High level (async, records the outcome in the database)
# ---------------------------------------------------------------------------
async def run_backup(
    db: Database,
    backup_dir: Path,
    keep: int = 7,
    copy_dir: Path | None = None,
    instance: str = DEFAULT_INSTANCE,
) -> BackupResult:
    """Regular backup: verified snapshot to ``backup_dir/arbiter-<UTC stamp>.sqlite3``, prune to
    ``keep`` regular files, and record the outcome. With ``copy_dir`` the verified file is also
    copied there (failures are logged and recorded, never fail the backup). Never raises for
    backup problems: check ``result.ok``."""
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
        if copy_dir is not None:
            await _copy_backup(db, Path(result.path), Path(copy_dir), keep, instance)
    else:
        log.error("Backup to %s FAILED: %s", result.path, result.reason)
    try:
        await db.set_meta(META_LAST, result.to_json())
        if result.ok:
            await db.set_meta(META_LAST_OK, result.to_json())
    except Exception:  # recording the outcome must not mask the result
        log.exception("could not record backup result")
    return result


async def _copy_backup(
    db: Database, src: Path, copy_dir: Path, keep: int, instance: str
) -> CopyResult:
    try:
        dest = await asyncio.to_thread(copy_to_dir, src, copy_dir, keep, instance)
        copy = CopyResult(time.time(), str(dest), True)
        log.info("Backup copied to %s", dest)
    except (BackupError, OSError) as exc:
        copy = CopyResult(time.time(), str(copy_dir / instance / src.name), False, str(exc))
        log.warning("Could not copy backup to BACKUP_COPY_DIR %s: %s", copy_dir, exc)
    try:
        await db.set_meta(META_COPY_LAST, copy.to_json())
    except Exception:
        log.exception("could not record backup copy result")
    return copy


async def copy_state(db: Database) -> CopyResult | None:
    return CopyResult.from_json(await db.get_meta(META_COPY_LAST))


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


def status_line(
    last: BackupResult | None,
    last_ok: BackupResult | None,
    now: float,
    copy: CopyResult | None = None,
) -> str:
    """One line for /arbiter status. ``copy``: last BACKUP_COPY_DIR result (only passed when a
    copy dir is configured)."""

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
    if copy is not None:
        line += " · copy ✓" if copy.ok else f" · ⚠ copy failed: {copy.reason[:120]}"
    return line
