"""Admin maintenance CLI (SPEC §6) — run on the Docker host, not exposed as slash commands.

python -m arbiter.admin purge-channel <channel_id> --yes
python -m arbiter.admin set-cap <guild_id> <n|default>
python -m arbiter.admin backup [--keep N]
python -m arbiter.admin verify-backup <file>
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

from arbiter import backup
from arbiter.db import Database, default_backup_dir

DEFAULT_BACKUP_KEEP = 7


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
            cap = None if args.cap == "default" else int(args.cap)
            await db.set_daily_cap(args.guild_id, cap)
            print(f"Daily cap for guild {args.guild_id}: {cap if cap is not None else 'default'}")
        elif args.cmd == "backup":
            keep = args.keep if args.keep is not None else backup_keep_from_env()
            r = await backup.run_backup(db, bdir, keep)
            if not r.ok:
                print(f"FAILED: {r.path}: {r.reason}")
                return 1
            print(f"OK: {r.path} ({backup.format_size(r.size)}, integrity ok)")
    finally:
        await db.close()
    return 0


def main(argv: list[str] | None = None) -> int:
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
    return asyncio.run(_run(p.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
