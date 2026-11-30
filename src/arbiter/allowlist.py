"""Guild allowlist (``ALLOWED_GUILD_IDS``; empty = every guild, the default).

With an allowlist set, Arbiter only works in those guilds:

* message events (mentions, replies, ingestion), reaction summons and thread/member events
  from other guilds — and DMs — are ignored (``ArbiterBot.on_message`` & co.);
* slash commands, autocomplete and component/modal interactions from elsewhere get one
  private "not enabled" line and nothing else (``GatedCommandTree`` for the command tree,
  ``interaction_allowed`` from the verdict buttons and the appeal modal);
* joining a guild that is not on the list logs it and leaves (no welcome message);
* at startup, guilds the bot is already in but that are not on the list are logged as a
  WARNING and **not** left (a typo in the list must not make the bot kick itself out);
* background work (startup gap-fill, history import, verdict-button sweep) skips them.

Message edits and deletions are still applied to already stored rows from any guild: a
deletion on Discord should always reach the database.
"""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands

from arbiter import messages as msg
from arbiter.output import NO_MENTIONS

if TYPE_CHECKING:
    from arbiter.bot import ArbiterBot
    from arbiter.config import Settings

log = logging.getLogger(__name__)


def describe(settings: Settings) -> str:
    ids = sorted(settings.allowed_guild_id_set)
    return ", ".join(str(i) for i in ids) if ids else "(none: every guild)"


async def interaction_allowed(settings: Settings, interaction: discord.Interaction) -> bool:
    """True if the interaction comes from an allowed guild. Otherwise it is answered (a
    private "not enabled" line, or no autocomplete choices) and False is returned."""
    if settings.guild_allowed(interaction.guild_id):
        return True
    log.info(
        "Ignoring an interaction from guild %s: not in ALLOWED_GUILD_IDS",
        interaction.guild_id if interaction.guild_id is not None else "DM",
    )
    with contextlib.suppress(discord.HTTPException):
        if interaction.type is discord.InteractionType.autocomplete:
            await interaction.response.autocomplete([])
        elif not interaction.response.is_done():
            await interaction.response.send_message(
                msg.NOT_ENABLED, ephemeral=True, allowed_mentions=NO_MENTIONS
            )
    return False


class GatedCommandTree(app_commands.CommandTree[Any]):
    """The command tree, with the allowlist checked once for every slash command, context
    menu and autocomplete before anything runs."""

    def __init__(self, client: discord.Client, settings: Settings) -> None:
        super().__init__(client)
        self.settings = settings

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        return await interaction_allowed(self.settings, interaction)


async def on_guild_join(bot: ArbiterBot, guild: Any) -> bool:
    """Leave a newly joined guild that is not allowed. True if it was left."""
    if bot.settings.guild_allowed(guild.id):
        return False
    log.warning(
        "Joined guild %s (%s), which is not in ALLOWED_GUILD_IDS: leaving it",
        guild.id,
        getattr(guild, "name", "?"),
    )
    try:
        await guild.leave()
    except discord.HTTPException as exc:
        log.error("could not leave guild %s: %s", guild.id, exc.status)
    return True


def log_startup(bot: ArbiterBot) -> list[int]:
    """Log the active allowlist and warn about current guilds not on it (never leaves them).
    Returns the ids of those guilds."""
    s = bot.settings
    if not s.allowed_guild_id_set:
        return []
    log.info("ALLOWED_GUILD_IDS active: %s", describe(s))
    outside = sorted(g.id for g in bot.guilds if not s.guild_allowed(g.id))
    if outside:
        log.warning(
            "In %d guild(s) not in ALLOWED_GUILD_IDS (ignored there, not left): %s",
            len(outside),
            ", ".join(str(g) for g in outside),
        )
    return outside
