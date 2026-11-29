"""Entry point: load config, open the database, run the Discord bot."""

from __future__ import annotations

import asyncio
import logging
import sys

import discord
from pydantic import ValidationError

from arbiter.config import Settings, build_info

log = logging.getLogger("arbiter")

EXIT_CONFIG = 2
EXIT_AUTH = 3
EXIT_INTENTS = 4
EXIT_STORAGE = 5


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


async def run_bot(settings: Settings) -> int:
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
    return 0


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    version, commit = build_info()
    settings = load_settings()
    if settings is None:
        return EXIT_CONFIG
    logging.getLogger().setLevel(settings.log_level.upper())
    # discord.py is chatty at DEBUG; keep it at INFO unless explicitly asked.
    logging.getLogger("discord").setLevel(max(logging.INFO, logging.getLogger().level))
    log.info("Arbiter %s (%s) starting; model %s", version, commit, settings.llm_model)
    try:
        return asyncio.run(run_bot(settings))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
