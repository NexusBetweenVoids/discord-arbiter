"""Entry point: load config, open the database, run the Discord bot."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
from typing import Any

import discord
from pydantic import ValidationError

from arbiter.config import Settings, build_info

log = logging.getLogger("arbiter")

EXIT_CONFIG = 2
EXIT_AUTH = 3
EXIT_INTENTS = 4
EXIT_STORAGE = 5


# Third-party loggers that log request bodies / SQL parameters (i.e. chat content) or gateway
# payloads at DEBUG: never below INFO, even with LOG_LEVEL=DEBUG.
QUIET_LOGGERS = ("discord", "openai", "httpx", "httpcore", "aiosqlite")


def harden_process() -> None:
    """Files we create (database, -wal/-shm, backups, copies) are owner-only: they hold
    private chat history and sit on a host bind mount / NAS."""
    os.umask(0o077)


def apply_log_level(level: str) -> None:
    root = logging.getLogger()
    root.setLevel(level.upper())
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(max(logging.INFO, root.level))


def load_settings() -> Settings | None:
    try:
        return Settings()  # type: ignore[call-arg]
    except ValidationError as exc:
        problems = ", ".join(
            f"{str(e['loc'][0]).upper()} ({e['msg']})"
            if e["type"] != "missing"
            else f"{str(e['loc'][0]).upper()} (missing)"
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


async def _run_locked(settings: Settings) -> int:
    from arbiter.backup import BackupError
    from arbiter.bot import ArbiterBot
    from arbiter.db import Database

    try:
        db = await Database.open(settings.db_path, backup_dir=settings.backup_dir)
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
    loop = asyncio.get_running_loop()
    install_signal_handlers(loop, bot)
    try:
        async with bot:
            await bot.start(settings.discord_token.get_secret_value())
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
        await db.close()
        remove_signal_handlers(loop)
        remove_heartbeat(settings)
    log.info("Shut down cleanly")
    return 0


def main() -> int:
    harden_process()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    version, commit = build_info()
    settings = load_settings()
    if settings is None:
        return EXIT_CONFIG
    apply_log_level(settings.log_level)
    log.info("Arbiter %s (%s) starting; model %s", version, commit, settings.llm_model)
    try:
        return asyncio.run(run_bot(settings))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
