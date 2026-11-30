"""Entry point: load config, open the database, run the Discord bot."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
from typing import Any

import discord
from pydantic import ValidationError

from arbiter import logs
from arbiter.config import Settings, build_info

log = logging.getLogger("arbiter.main")

# Exit codes (documented in README "Development"): 0 clean stop, 1 unexpected crash,
# 2 invalid config, 3 Discord rejected the token, 4 privileged intents disabled,
# 5 storage unusable (lock held / DB not openable / pre-migration backup failed),
# 6 database corrupt (startup integrity check failed: restore a backup).
EXIT_CONFIG = 2
EXIT_AUTH = 3
EXIT_INTENTS = 4
EXIT_STORAGE = 5
EXIT_CORRUPT = 6

# Crash-loop guard: a run that did not end cleanly is recorded at the next start; after
# CRASH_THRESHOLD of them within CRASH_WINDOW the bot waits (doubling, capped) before it logs in
# again, so a crash loop can't burn Discord's daily IDENTIFY budget (1000/day; exceeding it
# resets the token) or hammer its API on every restart.
META_RUNNING = "process_running"
META_CRASHES = "recent_unclean_exits"
CRASH_WINDOW = 900.0
CRASH_THRESHOLD = 3
CRASH_BASE_DELAY = 30.0
CRASH_MAX_DELAY = 300.0


# Kept here for callers/tests; the logging setup lives in arbiter.logs.
QUIET_LOGGERS = logs.QUIET_LOGGERS


def harden_process() -> None:
    """Files we create (database, -wal/-shm, backups, copies) are owner-only: they hold
    private chat history and sit on a host bind mount / NAS."""
    os.umask(0o077)


def load_settings() -> Settings | None:
    try:
        return Settings()  # type: ignore[call-arg]
    except ValidationError as exc:
        # Messages only, never the input values (they may be secrets).
        problems = ", ".join(
            str(e["msg"]).removeprefix("Value error, ")
            if not e["loc"]
            else f"{str(e['loc'][0]).upper()} (missing)"
            if e["type"] == "missing"
            else f"{str(e['loc'][0]).upper()} ({e['msg']})"
            for e in exc.errors()
        )
        log.error("Invalid configuration (check .env): %s", problems)
        return None


SHUTDOWN_SIGNALS = (signal.SIGTERM, signal.SIGINT)


def install_signal_handlers(loop: asyncio.AbstractEventLoop, bot: Any) -> None:
    """SIGTERM (``docker stop``; we are PID 1 without an init) and SIGINT close the bot
    gracefully, so ``bot.start`` returns and the ``finally`` blocks below run. Without this,
    PID 1 ignores SIGTERM and Docker SIGKILLs the process after the stop timeout."""

    def on_signal(sig: signal.Signals) -> None:
        log.info("Received %s: shutting down", sig.name)
        if not bot.is_closed():
            task = loop.create_task(bot.close(), name="shutdown")
            _shutdown_tasks.add(task)
            task.add_done_callback(_shutdown_tasks.discard)

    for sig in SHUTDOWN_SIGNALS:
        loop.add_signal_handler(sig, on_signal, sig)


def remove_signal_handlers(loop: asyncio.AbstractEventLoop) -> None:
    for sig in SHUTDOWN_SIGNALS:
        with contextlib.suppress(Exception):
            loop.remove_signal_handler(sig)


_shutdown_tasks: set[asyncio.Task[Any]] = set()


def remove_heartbeat(settings: Settings) -> None:
    """After a clean stop, so ``admin restore`` can run right away."""
    with contextlib.suppress(OSError):
        settings.effective_heartbeat_path.unlink()


async def run_bot(settings: Settings) -> int:
    from arbiter.lockfile import InstanceLock, LockHeld, lock_path

    lock = InstanceLock(lock_path(settings.db_path))
    try:
        lock.acquire()
    except LockHeld:
        log.error(
            "Not starting: %s — another Arbiter (or an admin restore) is using this database.",
            lock.path,
        )
        return EXIT_STORAGE
    except OSError as exc:
        log.error("Cannot open database at %s: lock file %s: %s", settings.db_path, lock.path, exc)
        return EXIT_STORAGE
    try:
        return await _run_locked(settings)
    finally:
        lock.release()


async def crash_backoff(db: Any, now: float) -> float:
    """Record this start; seconds to wait before connecting to Discord (0 normally)."""
    try:
        previous_unclean = await db.get_meta(META_RUNNING) == "1"
        raw = await db.get_meta(META_CRASHES)
        saved: list[Any] = json.loads(raw) if raw else []
        stamps = [float(t) for t in saved]
        crashes = [t for t in stamps if now - t < CRASH_WINDOW]
        if previous_unclean:
            crashes.append(now)
        await db.set_meta(META_CRASHES, json.dumps(crashes))
        await db.set_meta(META_RUNNING, "1")
    except Exception as exc:  # noqa: BLE001 - never block startup on bookkeeping
        log.debug("crash-loop bookkeeping failed: %s", exc)
        return 0.0
    if not previous_unclean or len(crashes) < CRASH_THRESHOLD:
        return 0.0  # a clean stop (e.g. a deploy) before this start: never delayed
    return min(CRASH_MAX_DELAY, CRASH_BASE_DELAY * 2 ** (len(crashes) - CRASH_THRESHOLD))


async def mark_clean_exit(db: Any) -> None:
    """A clean stop also forgets earlier crashes: the loop (if any) is over."""
    with contextlib.suppress(Exception):
        await db.set_meta(META_RUNNING, "0")
        await db.set_meta(META_CRASHES, "[]")


async def wait_unless_closed(bot: Any, seconds: float, step: float = 1.0) -> bool:
    """Sleep ``seconds`` unless the bot is closed meanwhile (SIGTERM). True if closed."""
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while not bot.is_closed():
        left = end - loop.time()
        if left <= 0:
            return False
        await asyncio.sleep(min(step, left))
    return True


async def _run_locked(settings: Settings) -> int:
    import time

    from arbiter.backup import BackupError, tighten_copy_dir, tighten_permissions
    from arbiter.bot import ArbiterBot
    from arbiter.db import Database, DatabaseCorrupt

    # Local /data only here; BACKUP_COPY_DIR (often a NAS) is checked in the background.
    changed = await asyncio.to_thread(tighten_permissions, settings.backup_dir)
    if changed:
        log.info("Made %d backup file(s)/folder(s) owner-only", len(changed))
    try:
        db = await Database.open(
            settings.db_path,
            backup_dir=settings.backup_dir,
            startup_check=settings.db_startup_check,
        )
    except DatabaseCorrupt as exc:
        log.error(
            "Not starting: the database %s is damaged (%s). Nothing was changed. Stop the "
            "stack and restore the newest verified backup from %s with `python -m "
            "arbiter.admin restore <file>` (README: Backups & restore → Restore). "
            "DB_STARTUP_CHECK=off skips this check (only to inspect/salvage).",
            settings.db_path,
            exc,
            settings.backup_dir,
        )
        return EXIT_CORRUPT
    except BackupError as exc:
        log.error(
            "Not starting: %s. The database was NOT migrated. Backup dir: %s (must be writable "
            "by the bot user, uid 10001 in Docker).",
            exc,
            settings.backup_dir,
        )
        return EXIT_STORAGE
    except Exception as exc:  # noqa: BLE001 - report any storage problem in one line
        log.error("Cannot open database at %s: %s", settings.db_path, exc)
        return EXIT_STORAGE
    bot = ArbiterBot(settings, db)
    if settings.backup_copy_path is not None:
        bot.spawn(
            tighten_copy_dir(settings.backup_copy_path, settings.arbiter_instance),
            "copy-dir-perms",
        )
    loop = asyncio.get_running_loop()
    install_signal_handlers(loop, bot)
    clean = False
    try:
        delay = await crash_backoff(db, time.time())
        if delay:
            log.warning(
                "Restarted after %d unclean exits in %d min: waiting %.0fs before connecting "
                "to Discord (crash-loop guard)",
                CRASH_THRESHOLD,
                CRASH_WINDOW // 60,
                delay,
            )
            if await wait_unless_closed(bot, delay):
                clean = True
                return 0
        async with bot:
            await bot.start(settings.discord_token.get_secret_value())
        clean = True
    except discord.LoginFailure:
        log.error("Discord rejected DISCORD_TOKEN (login failed). Check the bot token in .env.")
        return EXIT_AUTH
    except discord.PrivilegedIntentsRequired:
        log.error(
            "Privileged intents not enabled. In the Developer Portal → Bot, enable "
            "'Message Content Intent' and 'Server Members Intent'."
        )
        return EXIT_INTENTS
    finally:
        if not bot.is_closed():
            await bot.close()
        if clean:
            await mark_clean_exit(db)
        await db.close()
        remove_signal_handlers(loop)
        remove_heartbeat(settings)
    log.info("Shut down cleanly")
    return 0


def main() -> int:
    harden_process()
    # LOG_FORMAT is read before Settings so a config error is logged in the chosen format.
    logs.configure("INFO", os.environ.get("LOG_FORMAT", "text").strip().lower() or "text")
    version, commit = build_info()
    settings = load_settings()
    if settings is None:
        return EXIT_CONFIG
    logs.configure(settings.log_level, settings.log_format)
    log.info(
        "Arbiter %s (%s) starting; provider %s; model %s; log format %s",
        version,
        commit,
        settings.llm_provider,
        settings.llm_model,
        settings.log_format,
    )
    try:
        return asyncio.run(run_bot(settings))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
