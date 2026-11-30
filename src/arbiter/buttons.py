"""Buttons under verdict replies (VERDICT_BUTTONS, on by default).

* **Appeal** — only the parties the verdict went against (any party when there is no clear
  loser), once each; the existing appeal logic (``Pipeline.appeal``) decides server-side.
  Others get a private one-liner.
* **Why?** — a private one-line reason. Never an AI call: the reason was written by the
  arbiter into its hidden header at verdict time and stored (``verdict_extras``).

There is deliberately no button that deletes, hides or dismisses a verdict (owner decision
2026-11-30). Messages posted before that decision may still carry a 🗑 button with the retired
``arb:v:del:<id>`` custom id: a click only gets a private "no longer available" line and the
message's buttons are re-drawn without it — nothing is deleted.

The buttons are persistent: their custom ids encode the verdict id and a ``DynamicItem``
recreates them after a restart. They stop working after ``VERDICT_BUTTONS_HOURS`` and a
background sweep removes them from the message.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from typing import TYPE_CHECKING, Any

import discord

from arbiter import allowlist, parties, verdict_extras
from arbiter import messages as msg
from arbiter.commands import can_read_history, reply_private
from arbiter.limits import Ticket, refusal_reason
from arbiter.output import APPEAL_ARGUMENT_CHARS, NO_MENTIONS

if TYPE_CHECKING:
    from arbiter.bot import ArbiterBot
    from arbiter.pipeline import PipelineResult

log = logging.getLogger(__name__)

CUSTOM_ID = "arb:v:{action}:{vid}"
# "del" is a retired action: still matched so that stale buttons are answered (never acted on).
TEMPLATE = r"arb:v:(?P<action>appeal|why|del):(?P<vid>[0-9]{1,20})"
ACTIONS = ("appeal", "why")
SWEEP_INTERVAL = 600


def custom_id(action: str, verdict_id: int) -> str:
    return CUSTOM_ID.format(action=action, vid=verdict_id)


def parse_custom_id(cid: str) -> tuple[str, int] | None:
    m = re.fullmatch(TEMPLATE, cid)
    return (m["action"], int(m["vid"])) if m else None


def _button(action: str, verdict_id: int) -> discord.ui.Button[Any]:
    label = {"appeal": "Appeal", "why": "Why?"}.get(action, "—")
    return discord.ui.Button(
        label=label, style=discord.ButtonStyle.secondary, custom_id=custom_id(action, verdict_id)
    )


class VerdictButton(discord.ui.DynamicItem[discord.ui.Button[Any]], template=TEMPLATE):
    def __init__(self, action: str, verdict_id: int) -> None:
        super().__init__(_button(action, verdict_id))
        self.action = action
        self.verdict_id = verdict_id

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str], /
    ) -> VerdictButton:
        return cls(match["action"], int(match["vid"]))

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        return await allowlist.interaction_allowed(interaction.client.settings, interaction)  # type: ignore[attr-defined]

    async def callback(self, interaction: discord.Interaction) -> None:  # pragma: no cover
        await handle_click(interaction.client, interaction, self.action, self.verdict_id)  # type: ignore[arg-type]


def make_view(verdict_id: int, *, final: bool) -> discord.ui.View:
    """Buttons for one verdict message; a final (appeal) ruling has no Appeal button."""
    view = discord.ui.View(timeout=None)
    for action in ACTIONS:
        if action == "appeal" and final:
            continue
        view.add_item(VerdictButton(action, verdict_id))
    return view


async def view_for(bot: ArbiterBot, result: PipelineResult) -> discord.ui.View | None:
    """The view to attach to a reply, or None (feature off / not a new verdict)."""
    if not bot.settings.verdict_buttons or result.kind != "verdict" or not result.verdict_id:
        return None
    v = await bot.db.get_verdict(result.verdict_id)
    return make_view(result.verdict_id, final=bool(v and v.final))


async def safe_view_for(bot: ArbiterBot, result: PipelineResult) -> discord.ui.View | None:
    """``view_for`` that never raises: a buttons failure must not cost the verdict."""
    try:
        return await view_for(bot, result)
    except Exception:
        log.exception("could not build verdict buttons; posting without")
        return None


async def track(bot: ArbiterBot, result: PipelineResult) -> None:
    if bot.settings.verdict_buttons and result.kind == "verdict" and result.verdict_id:
        until = time.time() + bot.settings.verdict_buttons_hours * 3600
        await verdict_extras.track_buttons(bot.db, result.verdict_id, until)


# ---------------------------------------------------------------------------
# Click handling (plain functions; testable with fakes)
# ---------------------------------------------------------------------------
async def _private(interaction: discord.Interaction, text: str) -> None:
    await reply_private(interaction, text, ephemeral=True)


async def _strip_view(message: Any) -> None:
    if message is None:
        return
    with contextlib.suppress(discord.HTTPException, AttributeError):
        await message.edit(view=None, allowed_mentions=NO_MENTIONS)


async def _redraw_view(message: Any, verdict_id: int, *, final: bool) -> None:
    """Replace a stale message's buttons with the current set (drops a retired 🗑)."""
    if message is None:
        return
    with contextlib.suppress(discord.HTTPException, AttributeError):
        await message.edit(view=make_view(verdict_id, final=final), allowed_mentions=NO_MENTIONS)


async def handle_click(
    bot: ArbiterBot, interaction: discord.Interaction, action: str, verdict_id: int
) -> None:
    channel_id = interaction.channel_id
    message = interaction.message
    if not bot.settings.verdict_buttons:
        await _private(interaction, msg.BUTTONS_OFF)
        await _strip_view(message)
        return
    v = await bot.db.get_verdict(verdict_id, channel_id) if channel_id is not None else None
    # The button must sit on that verdict's own message (no replay onto other messages).
    if v is None or (
        message is not None and v.bot_message_id is not None and v.bot_message_id != message.id
    ):
        await _private(interaction, msg.VERDICT_GONE)
        return
    state = await verdict_extras.get_buttons(bot.db, verdict_id)
    until = state.until if state else v.created_at + bot.settings.verdict_buttons_hours * 3600
    if time.time() >= until:
        await _private(interaction, msg.BUTTONS_EXPIRED)
        await _strip_view(message)
        await verdict_extras.untrack_buttons(bot.db, verdict_id)
        return
    user_id = interaction.user.id
    if action == "why":
        reason = await verdict_extras.get_reason(bot.db, verdict_id)
        await _private(interaction, msg.verdict_reason(reason) if reason else msg.NO_REASON)
    elif action == "appeal":
        refusal = await appeal_refusal(bot, v, user_id)
        if refusal:
            await _private(interaction, refusal)
            return
        await interaction.response.send_modal(AppealModal(bot, verdict_id))
    else:
        # A retired action (the old 🗑 "del"): answer privately and re-draw the message's
        # buttons without it. Never deletes, edits the text of, or hides the verdict.
        await _private(interaction, msg.BUTTON_RETIRED)
        await _redraw_view(message, verdict_id, final=bool(v.final))


async def appeal_refusal(bot: ArbiterBot, v: Any, user_id: int) -> str | None:
    """Early private answer for a click that can't appeal (the pipeline re-checks all of it)."""
    if v.kind == "appeal" or v.final or await bot.db.has_appeal_ruling(v.id):
        return msg.APPEAL_FINAL
    if not parties.may_appeal(v, user_id):
        return msg.APPEAL_NOT_PARTY_HERE
    if await bot.db.has_appealed(v.id, user_id):
        return msg.APPEAL_ALREADY
    return None


class AppealModal(discord.ui.Modal, title=msg.APPEAL_MODAL_TITLE):
    argument: discord.ui.TextInput[Any] = discord.ui.TextInput(
        label=msg.APPEAL_MODAL_LABEL,
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=APPEAL_ARGUMENT_CHARS,
    )

    def __init__(self, bot: ArbiterBot, verdict_id: int) -> None:
        super().__init__(timeout=600)
        self.bot = bot
        self.verdict_id = verdict_id

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        return await allowlist.interaction_allowed(self.bot.settings, interaction)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await submit_appeal(self.bot, interaction, self.verdict_id, str(self.argument.value or ""))

    async def on_error(self, interaction: discord.Interaction, error: Exception, /) -> None:
        log.error("appeal button failed", exc_info=error)
        with contextlib.suppress(discord.HTTPException):
            await reply_private(interaction, msg.INTERNAL_ERROR, ephemeral=False)


async def submit_appeal(
    bot: ArbiterBot, interaction: discord.Interaction, verdict_id: int, argument: str
) -> None:
    """Same gate as /appeal (watched, paused, daily cap; cooldown-exempt), then the existing
    appeal pipeline for this verdict: the argument and the ruling are public, refusals private.
    Without Read Message History the appeal still runs on the appellant's own messages only."""
    await interaction.response.defer(thinking=True)
    ch = interaction.channel
    gid, cid = interaction.guild_id or 0, interaction.channel_id or 0
    refusal: str | None = None
    reason = ""
    ticket: str | Ticket | None = None
    if ch is None or not gid or not cid:
        refusal, reason = msg.VERDICT_GONE, "gone"
    elif not await bot.ingestor.channel_is_recorded(ch):
        refusal, reason = msg.NOT_WATCHED, "not_watched"
    else:
        ticket = await bot.gate(gid, cid, interaction.user.id, exempt=True)
        if isinstance(ticket, str):
            refusal, reason = ticket, refusal_reason(ticket)
    if refusal is not None:
        bot.note_refusal("appeal", gid, cid, reason)
        await reply_private(interaction, refusal, ephemeral=False)
        return
    assert not isinstance(ticket, str)  # noqa: S101 - a str ticket is a refusal (handled above)
    await bot.run_interaction_appeal(
        interaction,
        argument,
        ticket,
        verdict_id=verdict_id,
        history_restricted=not can_read_history(interaction.permissions),
    )


# ---------------------------------------------------------------------------
# Startup + expiry sweep
# ---------------------------------------------------------------------------
def setup(bot: ArbiterBot) -> None:
    """Always register the dynamic item (old buttons answer "turned off" instead of failing
    when the feature was switched off); sweep expired buttons only while it's on."""
    bot.add_dynamic_items(VerdictButton)
    if bot.settings.verdict_buttons:
        bot.spawn(sweep_forever(bot), "verdict-buttons-sweep")


async def sweep_once(bot: ArbiterBot, now: float | None = None) -> int:
    """Remove expired buttons from their messages. Returns how many were handled."""
    now = time.time() if now is None else now
    n = 0
    for st in await verdict_extras.expired_buttons(bot.db, now):
        v = await bot.db.get_verdict(st.verdict_id)
        if v is not None and not bot.settings.guild_allowed(v.guild_id):
            continue  # ALLOWED_GUILD_IDS: left alone (still tracked) until allowed again
        if v is not None and v.bot_message_id:
            ch: Any = bot.get_channel(v.channel_id)
            if ch is None or not hasattr(ch, "get_partial_message"):
                # Uncached (e.g. archived thread): a partial channel can still edit the message.
                ch = bot.get_partial_messageable(v.channel_id)
            await _strip_view(ch.get_partial_message(v.bot_message_id))
        await verdict_extras.untrack_buttons(bot.db, st.verdict_id)
        n += 1
    return n


async def sweep_forever(bot: ArbiterBot) -> None:
    while True:
        try:
            await sweep_once(bot)
        except Exception:
            log.exception("verdict button sweep failed")
        await asyncio.sleep(SWEEP_INTERVAL)
