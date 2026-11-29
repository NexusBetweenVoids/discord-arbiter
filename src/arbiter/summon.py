"""Summon detection rules (SPEC §3.2) — pure logic, no Discord dependency."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from arbiter.ingest import explicit_mention, strip_bot_mentions
from arbiter.pipeline import ClarifyRegistry, PendingClarify, continue_clarified


@dataclass(frozen=True, slots=True)
class SummonDecision:
    summon: bool
    text: str = ""
    clarify: PendingClarify | None = None
    reply_to_bot: bool = False


NOT_A_SUMMON = SummonDecision(False)


def decide_summon(
    *,
    content: str,
    author_id: int,
    author_is_bot: bool,
    channel_id: int,
    bot_user_id: int,
    bot_role_ids: Iterable[int] = (),
    reply_to_id: int | None = None,
    reply_to_author_id: int | None = None,
    clarify: ClarifyRegistry | None = None,
) -> SummonDecision:
    """Decide whether a message summons Arbiter.

    * Only an explicit ``<@bot>`` (or the bot's managed role) in the *text* counts.
      Discord's automatic reply-ping (``message.mentions``) is ignored on purpose.
    * Exception: the asked user's reply to Arbiter's own clarifying question within 5 minutes
      continues that summon without a mention.

    The pending clarification is only *peeked* here; the caller consumes it
    (``ClarifyRegistry.consume``) once the pause/limit gates have passed, so a refused reply
    doesn't throw the clarification away.
    """
    if author_is_bot or author_id == bot_user_id:
        return NOT_A_SUMMON
    roles = list(bot_role_ids)
    reply_to_bot = reply_to_author_id == bot_user_id or (
        clarify is not None
        and reply_to_id is not None
        and clarify.peek(channel_id, author_id, reply_to_id) is not None
    )
    if explicit_mention(content, bot_user_id, roles):
        text = strip_bot_mentions(content, bot_user_id, roles)
        pending = None
        if reply_to_bot and clarify is not None:
            pending = clarify.peek(channel_id, author_id, reply_to_id)
            if pending is not None:
                text = continue_clarified(pending.original_text, text)
        return SummonDecision(True, text, pending, reply_to_bot)
    if reply_to_bot and clarify is not None:
        pending = clarify.peek(channel_id, author_id, reply_to_id)
        if pending is not None:
            return SummonDecision(
                True, continue_clarified(pending.original_text, content), pending, True
            )
    return NOT_A_SUMMON
