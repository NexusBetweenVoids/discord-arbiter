"""Reaction summon: reacting with ⚖️ on a message in a watched channel summons a judgement
anchored at that message — exactly like replying to it with ``@Arbiter who's right?``.

* Off unless ``REACTION_SUMMON=true``; the emoji is ``REACTION_SUMMON_EMOJI`` (default ⚖️).
  When on, the bot subscribes to the (non-privileged) **Guild Message Reactions** intent.
* The reactor is the summoner: same pause rule (silent), cooldowns and daily cap as a mention
  summon; refusals are posted as a reply to the anchored message, as for a mention.
* Bots (other than ``TRUSTED_BOT_IDS``) are ignored, as are reactions on Arbiter's own messages
  and on messages older than :data:`DEDUPE_TTL`.
* Only the first ⚖️ per message triggers. The claim is persisted in the ``meta`` table
  (``reaction_summon:<channel>:<message>``) so it survives restarts; claims older than
  :data:`DEDUPE_TTL` are pruned (and such old messages are ignored anyway). A refused reaction
  (cooldown, cap) does not claim the message, so someone can try again later.
"""

from __future__ import annotations

import contextlib
import logging
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import discord

from arbiter.config import Settings
from arbiter.db import Database
from arbiter.limits import refusal_reason
from arbiter.output import NO_MENTIONS
from arbiter.pipeline import SummonRequest
from arbiter.progress import MessageProgress

if TYPE_CHECKING:
    from arbiter.bot import ArbiterBot

log = logging.getLogger(__name__)

KEY_PREFIX = "reaction_summon:"
DEDUPE_TTL = 7 * 86400.0
VARIATION_SELECTORS = ("️", "︎")


def apply_intents(intents: discord.Intents, settings: Settings) -> discord.Intents:
    """Guild reactions are only subscribed to when the feature is on."""
    if settings.reaction_summon:
        intents.guild_reactions = True
    return intents


def _bare(emoji: str) -> str:
    for vs in VARIATION_SELECTORS:
        emoji = emoji.replace(vs, "")
    return emoji.strip()


def emoji_matches(reacted: Any, configured: str) -> bool:
    """``⚖`` and ``⚖️`` (with/without variation selector) are the same emoji. Custom emoji
    can be configured as ``<:name:id>``, ``name:id`` or just their name."""
    want = _bare(configured)
    if not want:
        return False
    got = _bare(str(reacted))
    if got == want:
        return True
    name = getattr(reacted, "name", None)
    eid = getattr(reacted, "id", None)
    if eid is not None:  # custom emoji; str() of it is "<:name:id>" (compared above)
        return want in (str(eid), f"{name}:{eid}", f":{name}:", name)
    return False


def dedupe_key(channel_id: int, message_id: int) -> str:
    return f"{KEY_PREFIX}{channel_id}:{message_id}"


async def already_claimed(db: Database, channel_id: int, message_id: int) -> bool:
    return await db.get_meta(dedupe_key(channel_id, message_id)) is not None


async def claim(db: Database, channel_id: int, message_id: int, now: float) -> bool:
    """Atomically claim the message for a reaction summon. False if it was claimed before."""
    return await db.add_meta(dedupe_key(channel_id, message_id), "1", now)


async def prune(db: Database, now: float) -> int:
    return await db.prune_meta(KEY_PREFIX, now - DEDUPE_TTL)


class ReactionSummoner:
    def __init__(self, bot: ArbiterBot) -> None:
        self.bot = bot

    async def handle(self, payload: Any, *, now: float | None = None) -> bool:
        """Handle a raw reaction-add event. Returns True if a summon ran."""
        bot = self.bot
        s = bot.settings
        me = bot.user
        # Off, a DM, not logged in yet, or a guild outside ALLOWED_GUILD_IDS.
        guild_id = payload.guild_id
        if not s.reaction_summon or guild_id is None or me is None or not s.guild_allowed(guild_id):
            return False
        if not emoji_matches(payload.emoji, s.reaction_summon_emoji):
            return False
        member = payload.member
        if payload.user_id == me.id or member is None:
            return False
        if getattr(member, "bot", False) and member.id not in s.trusted_bot_id_set:
            return False
        if getattr(payload, "message_author_id", None) == me.id:
            return False  # ⚖️ on Arbiter's own reply
        now = time.time() if now is None else now
        if now - discord.utils.snowflake_time(payload.message_id).timestamp() > DEDUPE_TTL:
            return False
        db = bot.db
        if await already_claimed(db, payload.channel_id, payload.message_id):
            return False
        # Duck-typed like the rest of the event handlers: a text channel, thread or voice chat.
        channel: Any = bot.get_channel(payload.channel_id)
        if channel is None or not await bot.ingestor.channel_is_recorded(channel):
            return False  # unwatched: stay silent (reactions are casual, unlike a mention)
        paused, _ = await db.get_guild_settings(payload.guild_id)
        if paused:
            bot.note_refusal("question", payload.guild_id, payload.channel_id, "paused")
            return False
        try:
            message = await channel.fetch_message(payload.message_id)
        except discord.HTTPException as exc:
            log.info("reaction summon: cannot fetch message (%s)", exc.status)
            return False
        if message.author.id == me.id:
            return False
        # Same rule as a mention: without Read Message History the model only sees the
        # reactor's own messages and the reacted-on one (open question 10).
        restricted = not await bot.member_can_read_history(
            SimpleNamespace(channel=channel, author=member)
        )
        ticket = await bot.limiter.acquire(payload.guild_id, payload.channel_id, member.id)
        if isinstance(ticket, str):
            reason = refusal_reason(ticket)
            bot.note_refusal("question", payload.guild_id, payload.channel_id, reason)
            with contextlib.suppress(discord.HTTPException):
                await message.reply(ticket, mention_author=False, allowed_mentions=NO_MENTIONS)
            return False
        if not await claim(db, payload.channel_id, payload.message_id, now):
            await bot.limiter.finish(ticket, ok=False)  # lost a race with another ⚖️
            return False
        await prune(db, now)
        req = SummonRequest(
            guild_id=payload.guild_id,
            channel_id=payload.channel_id,
            user_id=member.id,
            user_name=getattr(member, "display_name", None) or member.name,
            text="",
            ruling=True,  # ⚖️ asks for a ruling; a bare mention doesn't
            # Same as replying to the message with a mention: the reacted message is the
            # anchor (both lookups are channel-scoped).
            reply_to_id=message.id,
            reply_to_bot_message_id=message.id,
            history_restricted=restricted,
        )
        await bot.run_summon(req, MessageProgress(message), ticket, typing_channel=channel)
        return True
