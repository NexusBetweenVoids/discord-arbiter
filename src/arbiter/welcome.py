"""One-time welcome message per guild (``WELCOME_MESSAGE=true``, default off).

Posted at most once per guild, ever:

* when the bot joins a guild (``on_guild_join``) — in the system channel, or else the first
  text channel it can post in;
* otherwise on the guild's first ``/watch`` (a guild with no watched-channel rows at all) —
  in the channel that was just watched (for a forum: the notice post).

The "posted" flag lives in the ``meta`` table (``welcome:posted:<guild_id>``) and is claimed
atomically before sending, released again if the send fails. A guild that already had watched
channels when the feature arrived is marked as done on its next /watch, without a post.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord

from arbiter import messages as msg
from arbiter.db import Database
from arbiter.output import NO_MENTIONS

if TYPE_CHECKING:
    from arbiter.bot import ArbiterBot

log = logging.getLogger(__name__)

META_KEY = "welcome:posted:{guild_id}"


def _key(guild_id: int) -> str:
    return META_KEY.format(guild_id=guild_id)


async def already_posted(db: Database, guild_id: int) -> bool:
    return await db.get_meta(_key(guild_id)) is not None


async def claim(db: Database, guild_id: int, value: str = "posted") -> bool:
    """Atomically take the guild's single welcome. False if it was taken before."""
    return await db.add_meta(_key(guild_id), value)


async def release(db: Database, guild_id: int) -> None:
    await db.delete_meta(_key(guild_id))


async def guild_never_watched(db: Database, guild_id: int) -> bool:
    """True if no channel of this guild was ever watched (call before ``bot.watch``)."""
    return not await db.guild_ever_watched(guild_id)


async def post_once(bot: ArbiterBot, guild_id: int, channel: Any) -> bool:
    """Post the welcome in ``channel`` unless this guild already got one. True if posted."""
    if not bot.settings.welcome_message or channel is None or not hasattr(channel, "send"):
        return False
    if not await claim(bot.db, guild_id):
        return False
    try:
        await channel.send(msg.WELCOME, allowed_mentions=NO_MENTIONS)
    except discord.HTTPException as exc:
        log.info("welcome message not posted in %s: %s", getattr(channel, "id", "?"), exc.status)
        await release(bot.db, guild_id)
        return False
    log.info("Posted welcome message in guild %s", guild_id)
    return True


def _can_post(channel: Any, me: Any) -> bool:
    if me is None or not hasattr(channel, "permissions_for"):
        return False
    perms = channel.permissions_for(me)
    return bool(getattr(perms, "view_channel", False) and getattr(perms, "send_messages", False))


def pick_join_channel(guild: Any) -> Any:
    """The system channel if we can post there, else the first postable text channel."""
    me = getattr(guild, "me", None)
    system = getattr(guild, "system_channel", None)
    if system is not None and _can_post(system, me):
        return system
    channels = sorted(getattr(guild, "text_channels", []), key=lambda c: (c.position, c.id))
    return next((c for c in channels if _can_post(c, me)), None)


async def on_guild_join(bot: ArbiterBot, guild: Any) -> bool:
    if not bot.settings.welcome_message:
        return False
    return await post_once(bot, guild.id, pick_join_channel(guild))


async def after_watch(
    bot: ArbiterBot, target: Any, notice_channel_id: int | None, *, first: bool
) -> bool:
    """After a successful /watch. ``first``: the guild had no watched channels before."""
    if not bot.settings.welcome_message:
        return False
    guild_id = target.guild.id
    if not first:
        # Watched before (e.g. before this feature existed): that was the first /watch.
        await claim(bot.db, guild_id, "skipped")
        return False
    channel = target
    if notice_channel_id is not None and notice_channel_id != target.id:
        channel = bot.get_channel(notice_channel_id) or target  # forum: the notice post
    return await post_once(bot, guild_id, channel)
