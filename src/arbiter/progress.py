"""Per-summon progress output on Discord (SPEC §3.4): status lines and streamed partials
edited in place into the final answer, plus the typing indicator."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import discord

from arbiter import commands
from arbiter.output import NO_MENTIONS, STATUS, filter_output

log = logging.getLogger(__name__)


# Progress edits are spaced at least this far apart: with the final edit that keeps a summon
# within Discord's ~5 edits / 5 s per channel, so discord.py never sits out a 429.
EDIT_MIN_INTERVAL = 1.25
# Discord's message length limit.
DISCORD_MAX_CHARS = 2000


class ProgressEditor:
    """Per-summon progress output that never blocks the pipeline (SPEC §3.4).

    ``status``/``partial`` only record the newest text and return at once; one background
    task sends it (superseded texts are dropped, order is kept). ``final`` stops further
    progress output, waits for an edit already in flight (so it can't land after the answer)
    and then sends the answer itself — the final text always wins and nothing is edited
    after it. A failed progress edit is logged, never fatal."""

    min_interval = EDIT_MIN_INTERVAL

    def __init__(self) -> None:
        self._pending: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._closed = False
        self._sending = False
        self._last_sent: float | None = None

    async def _send(self, text: str) -> Any:  # pragma: no cover - abstract
        raise NotImplementedError

    def _submit(self, text: str) -> None:
        if self._closed:
            return
        self._pending = text
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._drain(), name="progress-editor")

    async def _drain(self) -> None:
        while self._pending is not None and not self._closed:
            if self._last_sent is not None:
                wait = self._last_sent + self.min_interval - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)  # newer texts keep replacing _pending meanwhile
                    continue
            text, self._pending = self._pending, None
            self._sending = True
            try:
                await self._send(text)
            except Exception as exc:  # noqa: BLE001 - progress output is best effort
                log.debug("progress edit failed: %s", getattr(exc, "status", exc))
            finally:
                self._sending = False
                self._last_sent = time.monotonic()

    async def status(self, text: str) -> None:
        self._submit(filter_output(text, STATUS))

    async def partial(self, text: str) -> None:
        self._submit(text)

    async def _close(self) -> None:
        self._closed = True
        self._pending = None
        task = self._task
        if task is not None and not task.done():
            if not self._sending:
                task.cancel()  # only waiting for its edit slot: the final goes now
            # asyncio.wait never raises the task's own cancellation/exception, but a
            # cancellation of *this* coroutine (e.g. bot shutdown) still propagates.
            await asyncio.wait({task})


class MessageProgress(ProgressEditor):
    """Status reply to a mention summon, edited in place into the final answer."""

    def __init__(self, source: discord.Message) -> None:
        super().__init__()
        self.source = source
        self.message: discord.Message | None = None

    async def _send(self, text: str, view: discord.ui.View | None = None) -> None:
        if self.message is None:
            if view is None:
                self.message = await self.source.reply(
                    text, mention_author=False, allowed_mentions=NO_MENTIONS
                )
            else:
                self.message = await self.source.reply(
                    text, mention_author=False, allowed_mentions=NO_MENTIONS, view=view
                )
        elif view is None:
            await self.message.edit(content=text, allowed_mentions=NO_MENTIONS)
        else:
            await self.message.edit(content=text, allowed_mentions=NO_MENTIONS, view=view)

    async def final(
        self, text: str, *, private: bool = False, view: discord.ui.View | None = None
    ) -> int | None:
        """``view``: components under the answer (VERDICT_BUTTONS)."""
        # A message can't be private: refusals/errors are replies like any answer.
        await self._close()
        await self._send(text, view)
        return self.message.id if self.message else None


class InteractionProgress(ProgressEditor):
    """Deferred slash-command response, edited in place."""

    def __init__(
        self, interaction: discord.Interaction, *, ephemeral: bool = False, header: str = ""
    ) -> None:
        """``header``: a public line kept above every status, partial and the final answer
        (an appeal's "who appealed and what they argued"). Refusals and errors go through
        ``commands.reply_private`` and never show it."""
        super().__init__()
        self.interaction = interaction
        self.ephemeral = ephemeral
        self.header = header

    async def _send(self, text: str, view: discord.ui.View | None = None) -> Any:
        if self.header:
            text = f"{self.header}\n\n{text}"[:DISCORD_MAX_CHARS]
        if view is None:
            return await self.interaction.edit_original_response(
                content=text, allowed_mentions=NO_MENTIONS
            )
        return await self.interaction.edit_original_response(
            content=text, allowed_mentions=NO_MENTIONS, view=view
        )

    async def final(
        self, text: str, *, private: bool = False, view: discord.ui.View | None = None
    ) -> int | None:
        """``private``: a refusal/error line — only the invoker sees it, even when the
        command's answer would have been public (commands.reply_private). ``view``:
        components under the answer (VERDICT_BUTTONS)."""
        await self._close()
        if private and not self.ephemeral:
            await commands.reply_private(self.interaction, text, ephemeral=False)
            return None
        sent = await self._send(text, view)
        commands.mark_answered(self.interaction)
        return sent.id


async def keep_typing(channel: Any) -> None:
    """Typing indicator as a background task: started without waiting for Discord, cancelled
    when the summon is done. A failure only loses the indicator, never the summon."""
    try:
        async with channel.typing():
            await asyncio.Event().wait()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.debug("typing indicator failed: %s", getattr(exc, "status", exc))
