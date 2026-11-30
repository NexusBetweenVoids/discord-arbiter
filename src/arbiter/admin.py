"""Admin maintenance CLI (SPEC §6) — run on the Docker host, not exposed as slash commands.

python -m arbiter.admin purge-channel <channel_id> --yes
python -m arbiter.admin set-cap <guild_id> <n|default>
python -m arbiter.admin backup [--keep N]
python -m arbiter.admin verify-backup <file>
python -m arbiter.admin restore <file> [--force]   (bot stopped)
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
from pathlib import Path

from arbiter import backup
from arbiter.config import validate_instance
from arbiter.db import MIGRATIONS, Database, default_backup_dir
from arbiter.lockfile import InstanceLock, LockHeld, lock_path

DEFAULT_BACKUP_KEEP = 7
# The bot touches its heartbeat every 30 s while connected (and removes it on a clean stop).
RUNNING_HEARTBEAT_SECONDS = 120


def backup_copy_dir_from_env() -> Path | None:
    raw = os.environ.get("BACKUP_COPY_DIR", "").strip()
    return Path(raw) if raw else None


def instance_from_env() -> str:
    return validate_instance(os.environ.get("ARBITER_INSTANCE", ""))


def heartbeat_file(db_path: str) -> Path:
    explicit = os.environ.get("HEARTBEAT_PATH", "").strip()
    return Path(explicit) if explicit else Path(db_path).parent / "heartbeat"


def bot_seems_running(path: Path, now: float | None = None) -> float | None:
    """Age in seconds of a fresh heartbeat (bot probably running), else None."""
    try:
        beat = float(path.read_text().strip())
    except (OSError, ValueError):
        return None
    age = (time.time() if now is None else now) - beat
    return age if age < RUNNING_HEARTBEAT_SECONDS else None


STOP_FIRST = (
    "Stop the stack first (Dockhand: Stop, or `docker compose stop arbiter`), then run\n"
    "  docker compose run --rm --no-deps arbiter python -m arbiter.admin restore <file>"
)


def _restore(args: argparse.Namespace, db_path: str) -> int:
    # The instance lock is authoritative (held by the bot for its whole lifetime, even while
    # disconnected from Discord) and is never overridden, not even by --force.
    lock = InstanceLock(lock_path(db_path))
    try:
        lock.acquire()
    except LockHeld:
        print(
            f"REFUSED: the bot is running ({lock.path} is locked by another process).\n"
            f"{STOP_FIRST}\n--force does not override this."
        )
        return 3
    except OSError as exc:
        print(f"FAILED: cannot create lock file {lock.path}: {exc}")
        return 1
    try:
        return _restore_locked(args, db_path)
    finally:
        lock.release()


def _restore_locked(args: argparse.Namespace, db_path: str) -> int:
    hb = heartbeat_file(db_path)
    age = bot_seems_running(hb)
    if age is not None and not args.force:
        print(
            f"REFUSED: the bot appears to be running (heartbeat {hb} is {age:.0f}s old).\n"
            f"{STOP_FIRST}\n"
            "If the bot was killed (no clean shutdown), wait 2 minutes or pass --force."
        )
        return 3
    try:
        r = backup.restore(
            args.file,
            db_path,
            default_backup_dir(db_path),
            max_schema=len(MIGRATIONS),
            force=args.force,
        )
    except backup.BackupError as exc:
        print(f"FAILED: {exc}")
        return 1
    if r.pre_restore is None:
        print("No existing database: nothing to snapshot first.")
    elif r.pre_restore_raw:
        print(f"WARNING: current database could not be verified; raw copy kept at {r.pre_restore}")
    else:
        print(f"Previous database saved to {r.pre_restore} (verified; never auto-pruned).")
    pending = len(MIGRATIONS) - r.schema_version
    note = (
        f" It will be migrated v{r.schema_version} -> v{len(MIGRATIONS)} on the next start."
        if pending
        else ""
    )
    print(
        f"OK: restored {r.restored_from} -> {r.db_path} (schema v{r.schema_version}, "
        f"{r.messages:,} messages, {backup.format_size(r.size)}).{note} Start the stack again."
    )
    return 0


def backup_keep_from_env() -> int:
    """$BACKUP_KEEP; empty (compose passes unset variables as "") means the default."""
    raw = os.environ.get("BACKUP_KEEP", "").strip()
    if not raw:
        return DEFAULT_BACKUP_KEEP
    try:
        return int(raw)
    except ValueError:
        print(f"Ignoring invalid BACKUP_KEEP={raw!r}; using {DEFAULT_BACKUP_KEEP}.")
        return DEFAULT_BACKUP_KEEP


def parse_cap(raw: str) -> int | None | bool:
    """set-cap value: a positive integer, or 'default' (None). False if invalid — a cap of 0
    or below would silently refuse every summon in the guild."""
    if raw.strip().lower() == "default":
        return None
    try:
        cap = int(raw)
    except ValueError:
        return False
    return cap if cap >= 1 else False


async def _run(args: argparse.Namespace) -> int:
    db_path = args.db or os.environ.get("DB_PATH", "/data/arbiter.sqlite3")
    if args.cmd == "verify-backup":
        # Never opened through Database.open: that would migrate the backup file.
        v = await asyncio.to_thread(backup.verify_backup, args.file)
        if not v.ok:
            print(f"FAILED: {args.file}: {v.integrity}")
            return 1
        print(
            f"OK: {args.file}: integrity ok · schema v{v.schema_version} · {v.messages:,} messages"
        )
        return 0
    if args.cmd == "restore":
        return await asyncio.to_thread(_restore, args, db_path)
    bdir = default_backup_dir(db_path)
    db = await Database.open(db_path, backup_dir=bdir)
    try:
        if args.cmd == "purge-channel":
            if not args.yes:
                print("Refusing without --yes (this permanently deletes stored messages).")
                return 2
            n = await db.purge_channel(args.channel_id)
            print(f"Purged {n} messages from channel {args.channel_id} and its threads.")
        elif args.cmd == "set-cap":
            cap = parse_cap(args.cap)
            if cap is False:
                print(f"Invalid cap {args.cap!r}: give a positive number or 'default'.")
                return 2
            await db.set_daily_cap(args.guild_id, cap)
            print(f"Daily cap for guild {args.guild_id}: {cap if cap is not None else 'default'}")
        elif args.cmd == "backup":
            keep = args.keep if args.keep is not None else backup_keep_from_env()
            r = await backup.run_backup(
                db, bdir, keep, backup_copy_dir_from_env(), instance_from_env()
            )
            if not r.ok:
                print(f"FAILED: {r.path}: {r.reason}")
                return 1
            print(f"OK: {r.path} ({backup.format_size(r.size)}, integrity ok)")
    finally:
        await db.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)  # backups / restored databases hold private chat history
    p = argparse.ArgumentParser(prog="python -m arbiter.admin")
    p.add_argument("--db", help="SQLite path (default: $DB_PATH)")
    sub = p.add_subparsers(dest="cmd", required=True)
    purge = sub.add_parser("purge-channel", help="Delete all stored data of a channel")
    purge.add_argument("channel_id", type=int)
    purge.add_argument("--yes", action="store_true")
    cap = sub.add_parser("set-cap", help="Per-guild daily request cap override")
    cap.add_argument("guild_id", type=int)
    cap.add_argument("cap", help="number, or 'default' to clear the override")
    bk = sub.add_parser("backup", help="Write a verified backup now")
    bk.add_argument("--keep", type=int, default=None, help="regular backups to keep ($BACKUP_KEEP)")
    vb = sub.add_parser("verify-backup", help="integrity_check + schema version + message count")
    vb.add_argument("file")
    rs = sub.add_parser("restore", help="Replace the database with a backup (stop the bot first)")
    rs.add_argument("file")
    rs.add_argument(
        "--force",
        action="store_true",
        help="skip the heartbeat check (never the instance lock); if the current DB cannot be "
        "snapshotted, keep a raw copy",
    )
    return asyncio.run(_run(p.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
