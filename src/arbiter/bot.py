"""Discord client: events, summons, progress messages, background tasks (thin layer)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import discord
from discord import app_commands

from arbiter import commands
from arbiter.aliases import AliasStore
from arbiter.config import Settings, build_info
from arbiter.db import Database, ImportJob
from arbiter.ingest import (
    HistoryImporter,
    Ingestor,
    RateLimitedError,
    gap_fill,
    is_thread,
    root_import_finished,
)
from arbiter.limits import LimitConfig, Limiter
from arbiter.llm import LLMClient
from arbiter.output import NO_MENTIONS, STATUS, filter_output
from arbiter.pipeline import Pipeline, PipelineConfig, PipelineResult, SummonRequest, import_notice
from arbiter.summon import decide_summon

log = logging.getLogger(__name__)

HEARTBEAT_INTERVAL = 30
BACKUP_HOUR_UTC = 3


def make_intents() -> discord.Intents:
    intents = discord.Intents.none()
    intents.guilds = True
    intents.guild_messages = True
    intents.message_content = True
    intents.members = True
    return intents


class MessageProgress:
    """Status reply to a mention summon, edited in place into the final answer."""

    def __init__(self, source: discord.Message) -> None:
        self.source = source
        self.message: discord.Message | None = None

    async def _show(self, text: str) -> None:
        if self.message is None:
            self.message = await self.source.reply(
                text, mention_author=False, allowed_mentions=NO_MENTIONS
            )
        else:
            await self.message.edit(content=text, allowed_mentions=NO_MENTIONS)

    async def status(self, text: str) -> None:
        await self._show(filter_output(text, STATUS))

    async def partial(self, text: str) -> None:
        with contextlib.suppress(discord.HTTPException):
            await self._show(text)

    async def final(self, text: str) -> int | None:
        await self._show(text)
        return self.message.id if self.message else None


class InteractionProgress:
    """Deferred slash-command response, edited in place."""

    def __init__(self, interaction: discord.Interaction) -> None:
        self.interaction = interaction

    async def status(self, text: str) -> None:
        await self.interaction.edit_original_response(
            content=filter_output(text, STATUS), allowed_mentions=NO_MENTIONS
        )

    async def partial(self, text: str) -> None:
        with contextlib.suppress(discord.HTTPException):
            await self.interaction.edit_original_response(
                content=text, allowed_mentions=NO_MENTIONS
            )

    async def final(self, text: str) -> int | None:
        msg = await self.interaction.edit_original_response(
            content=text, allowed_mentions=NO_MENTIONS
        )
        return msg.id


class ArbiterBot(discord.Client):
    def __init__(self, settings: Settings, db: Database) -> None:
        # Voice is out of scope (SPEC §14): silence discord.py's missing-voice-deps warnings.
        discord.VoiceClient.warn_nacl = False
        discord.VoiceClient.warn_dave = False
        super().__init__(
            intents=make_intents(),
            allowed_mentions=NO_MENTIONS,
            member_cache_flags=discord.MemberCacheFlags.from_intents(make_intents()),
        )
        self.settings = settings
        self.db = db
        self.tree = app_commands.CommandTree(self)
        self.aliases = AliasStore(db)
        self.selector_llm = LLMClient(
            base_url=settings.effective_selector_base_url,
            api_key=settings.effective_selector_api_key.get_secret_value(),
            model=settings.effective_selector_model,
            timeout=settings.llm_timeout_seconds,
            provider_prefs=settings.provider_prefs,
        )
        same = (
            settings.effective_selector_base_url == settings.llm_base_url
            and settings.effective_selector_api_key.get_secret_value()
            == settings.llm_api_key.get_secret_value()
            and settings.effective_selector_model == settings.llm_model
        )
        self.arbiter_llm = (
            self.selector_llm
            if same
            else LLMClient(
                base_url=settings.llm_base_url,
                api_key=settings.llm_api_key.get_secret_value(),
                model=settings.llm_model,
                timeout=settings.llm_timeout_seconds,
                provider_prefs=settings.provider_prefs,
            )
        )
        self.pipeline = Pipeline(
            db,
            PipelineConfig(
                window_hours=settings.context_window_hours,
                max_context_tokens=settings.max_context_tokens,
                selector_skip_messages=settings.selector_skip_messages,
                selector_skip_tokens=settings.selector_skip_tokens,
                verdict_cache_minutes=settings.verdict_cache_minutes,
                recall_max_tokens=settings.recall_max_tokens,
                tz=settings.tz,
            ),
            selector=self.selector_llm,
            arbiter=self.arbiter_llm,
            aliases=self.aliases,
        )
        self.limiter = Limiter(
            db,
            LimitConfig(
                enabled=settings.limits_enabled,
                user_cooldown=settings.user_cooldown_seconds,
                channel_cooldown=settings.channel_cooldown_seconds,
                guild_daily_cap=settings.guild_daily_request_cap,
            ),
        )
        self.ingestor = Ingestor(
            db, bot_user_id=0, trusted_bot_ids=settings.trusted_bot_id_set, aliases=self.aliases
        )
        self.importer = HistoryImporter(
            db, self.ingestor, self._fetch_page, on_finished=self._import_finished
        )
        self._tasks: list[asyncio.Task[Any]] = []
        self._announced_roots: set[int] = set()
        commands.register(self)

    # ------------------------------------------------------------------ lifecycle
    async def setup_hook(self) -> None:
        if self.settings.dev_guild_id:
            guild = discord.Object(self.settings.dev_guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log.info("Synced %d commands to dev guild %s", len(synced), self.settings.dev_guild_id)
        else:
            synced = await self.tree.sync()
            log.info("Synced %d global commands", len(synced))
        self._tasks.append(asyncio.create_task(self._heartbeat_loop(), name="heartbeat"))
        self._tasks.append(asyncio.create_task(self._backup_loop(), name="backup"))
        self._tasks.append(asyncio.create_task(self.importer.run_forever(), name="importer"))

    async def close(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        await super().close()
        await self.selector_llm.aclose()
        if self.arbiter_llm is not self.selector_llm:
            await self.arbiter_llm.aclose()

    async def on_ready(self) -> None:
        assert self.user is not None  # noqa: S101
        self.ingestor.bot_user_id = self.user.id
        log.info("Logged in as %s (%s) in %d guilds", self.user, self.user.id, len(self.guilds))
        self.write_heartbeat()
        self.importer.wake()
        asyncio.create_task(self._gap_fill_all(), name="gap-fill")  # noqa: RUF006

    def bot_role_ids(self, guild: discord.Guild | None) -> list[int]:
        if guild is None:
            return []
        role = guild.self_role
        return [role.id] if role is not None else []

    # ------------------------------------------------------------------ heartbeat / backup
    def write_heartbeat(self) -> None:
        path = self.settings.effective_heartbeat_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{time.time():.0f}\n")
        except OSError as exc:
            log.warning("cannot write heartbeat file %s: %s", path, exc)

    async def _heartbeat_loop(self) -> None:
        while True:
            if self.is_ready() and not self.is_closed():
                self.write_heartbeat()
            await asyncio.sleep(HEARTBEAT_INTERVAL)

    async def _backup_loop(self) -> None:
        while True:
            now = datetime.now(UTC)
            nxt = now.replace(hour=BACKUP_HOUR_UTC, minute=0, second=0, microsecond=0)
            if nxt <= now:
                nxt += timedelta(days=1)
            await asyncio.sleep((nxt - now).total_seconds())
            try:
                path = await run_backup(
                    self.db, self.settings.backup_dir, self.settings.backup_keep
                )
                log.info("Nightly backup written to %s", path)
            except Exception:
                log.exception("Nightly backup failed")

    # ------------------------------------------------------------------ ingestion events
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or self.user is None:
            return
        recorded = await self.ingestor.channel_is_recorded(message.channel)
        stored = await self.ingestor.on_message(message) if recorded else None
        trusted = message.author.id in self.settings.trusted_bot_id_set
        ref = message.reference
        reply_to_id = ref.message_id if ref is not None else None
        reply_author = None
        if ref is not None and isinstance(ref.resolved, discord.Message):
            reply_author = ref.resolved.author.id
        decision = decide_summon(
            content=message.content or "",
            author_id=message.author.id,
            author_is_bot=message.author.bot and not trusted,
            channel_id=message.channel.id,
            bot_user_id=self.user.id,
            bot_role_ids=self.bot_role_ids(message.guild),
            reply_to_id=reply_to_id,
            reply_to_author_id=reply_author,
            clarify=self.pipeline.clarify,
        )
        if not decision.summon:
            return
        if stored is not None and not stored.is_summon:
            await self.db.mark_summon(stored.id)
        if not recorded:
            with contextlib.suppress(discord.HTTPException):
                await message.reply(
                    NOT_WATCHED_HINT_ONE_LINE, mention_author=False, allowed_mentions=NO_MENTIONS
                )
            return
        paused, _ = await self.db.get_guild_settings(message.guild.id)
        if paused:
            return  # paused: record, but stay silent
        block = await self.limiter.check_and_record(
            message.guild.id, message.channel.id, message.author.id
        )
        if block:
            with contextlib.suppress(discord.HTTPException):
                await message.reply(block, mention_author=False, allowed_mentions=NO_MENTIONS)
            return
        req = SummonRequest(
            guild_id=message.guild.id,
            channel_id=message.channel.id,
            user_id=message.author.id,
            user_name=getattr(message.author, "display_name", message.author.name),
            text=decision.text,
            # Both lookups are channel-scoped and simply find nothing when not applicable.
            reply_to_id=reply_to_id,
            reply_to_bot_message_id=reply_to_id,
            clarified=decision.clarify is not None,
        )
        progress = MessageProgress(message)
        await self._run_summon(req, progress, typing_channel=message.channel)

    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        await self.ingestor.on_raw_edit(payload.message_id, dict(payload.data))

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        await self.ingestor.on_raw_delete([payload.message_id])

    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        await self.ingestor.on_raw_delete(payload.message_ids)

    async def on_thread_create(self, thread: discord.Thread) -> None:
        if thread.parent_id and await self.db.is_watched(thread.parent_id):
            await self.ingestor.watch_thread(thread)

    async def on_thread_update(self, before: discord.Thread, after: discord.Thread) -> None:
        if before.archived != after.archived and await self.db.get_watched(after.id):
            await self.db.set_archived(after.id, after.archived)
            if not after.archived:
                await gap_fill(self.db, self.ingestor, after.id, self._fetch_after)

    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if before.display_name != after.display_name or before.name != after.name:
            await self.db.upsert_member(after.guild.id, after.id, after.name, after.display_name)

    # ------------------------------------------------------------------ summons
    async def gate(self, guild_id: int, channel_id: int, user_id: int) -> str | None:
        paused, _ = await self.db.get_guild_settings(guild_id)
        if paused:
            return "⏸️ Arbiter is paused in this server."
        return await self.limiter.check_and_record(guild_id, channel_id, user_id)

    async def _run_summon(
        self,
        req: SummonRequest,
        progress: MessageProgress | InteractionProgress,
        *,
        typing_channel: Any = None,
    ) -> PipelineResult:
        cm = typing_channel.typing() if typing_channel is not None else contextlib.nullcontext()
        try:
            async with cm:
                result = await self.pipeline.run(req, progress)
        except discord.HTTPException as exc:
            log.warning("Discord error during summon: %s", exc.status)
            result = PipelineResult("⚠️ Discord error, try again", "error")
        except Exception:
            log.exception("summon failed")
            result = PipelineResult("⚠️ Something went wrong, try again", "error")
        await self._deliver(req.channel_id, req.user_id, req.text, result, progress)
        return result

    async def _deliver(
        self,
        channel_id: int,
        user_id: int,
        text: str,
        result: PipelineResult,
        progress: MessageProgress | InteractionProgress,
    ) -> None:
        try:
            msg_id = await progress.final(result.text)
        except discord.HTTPException as exc:
            log.warning("could not deliver answer: %s", exc.status)
            return
        if msg_id is None:
            return
        if result.kind == "verdict" and result.verdict_id is not None:
            await self.db.set_verdict_message(result.verdict_id, msg_id)
        elif result.kind == "clarify":
            self.pipeline.clarify.register(channel_id, user_id, msg_id, text)

    async def run_interaction_summon(
        self, interaction: discord.Interaction, req: SummonRequest
    ) -> None:
        await self._run_summon(req, InteractionProgress(interaction))

    async def run_interaction_appeal(self, interaction: discord.Interaction, argument: str) -> None:
        assert interaction.guild_id is not None and interaction.channel_id is not None  # noqa: S101
        progress = InteractionProgress(interaction)
        try:
            result = await self.pipeline.appeal(
                interaction.guild_id,
                interaction.channel_id,
                interaction.user.id,
                getattr(interaction.user, "display_name", interaction.user.name),
                argument,
                progress,
            )
        except Exception:
            log.exception("appeal failed")
            result = PipelineResult("⚠️ Something went wrong, try again", "error")
        await self._deliver(interaction.channel_id, interaction.user.id, argument, result, progress)

    # ------------------------------------------------------------------ watch / import
    async def watch(self, target: Any, by: int, *, notice_channel_id: int | None) -> bool:
        guild = target.guild
        if is_thread(target):
            newly = await self.db.watch_channel(
                target.id,
                guild.id,
                kind="thread",
                name=target.name,
                parent_id=target.parent_id,
                by=by,
                archived=bool(target.archived),
            )
        else:
            kind = "forum" if isinstance(target, discord.ForumChannel) else "channel"
            newly = await self.db.watch_channel(
                target.id, guild.id, kind=kind, name=target.name, by=by
            )
        if newly:
            asyncio.create_task(  # noqa: RUF006
                self._enqueue_imports(target, notice_channel_id), name=f"enqueue-{target.id}"
            )
        return newly

    async def _enqueue_imports(self, target: Any, notice_channel_id: int | None) -> None:
        stop_before = None
        if not self.settings.import_full_history:
            stop_before = time.time() - self.settings.context_window_hours * 3600
        root = target.id
        guild_id = target.guild.id
        if not isinstance(target, discord.ForumChannel):
            await self.db.upsert_import_job(
                target.id,
                guild_id,
                root,
                stop_before=stop_before,
                notice_channel_id=notice_channel_id,
            )
            self.importer.wake()
        if is_thread(target):
            return
        for thread in await self._all_threads(target):
            await self.db.watch_channel(
                thread.id,
                guild_id,
                kind="thread",
                name=thread.name,
                parent_id=target.id,
                archived=bool(thread.archived),
            )
            await self.db.upsert_import_job(
                thread.id,
                guild_id,
                root,
                stop_before=stop_before,
                notice_channel_id=notice_channel_id,
            )
        self.importer.wake()

    async def _all_threads(self, channel: Any) -> list[discord.Thread]:
        threads: dict[int, discord.Thread] = {t.id: t for t in getattr(channel, "threads", [])}
        for private in (False, True):
            try:
                async for t in channel.archived_threads(limit=None, private=private):
                    threads[t.id] = t
            except (discord.Forbidden, discord.HTTPException, AttributeError, TypeError):
                continue
        return list(threads.values())

    async def _resolve_channel(self, channel_id: int) -> Any:
        ch = self.get_channel(channel_id)
        if ch is None:
            try:
                ch = await self.fetch_channel(channel_id)
            except (discord.Forbidden, discord.NotFound) as exc:
                raise PermissionError(str(channel_id)) from exc
        return ch

    async def _fetch_page(
        self, channel_id: int, before_id: int | None, limit: int
    ) -> Sequence[Any]:
        ch = await self._resolve_channel(channel_id)
        if not hasattr(ch, "history"):
            return []
        before = discord.Object(before_id) if before_id else None
        try:
            return [m async for m in ch.history(limit=limit, before=before)]
        except discord.Forbidden as exc:
            raise PermissionError(str(channel_id)) from exc
        except discord.HTTPException as exc:
            if exc.status >= 500 or exc.status == 429:
                raise RateLimitedError(5.0) from exc
            raise

    async def _fetch_after(self, channel_id: int, after_id: int) -> AsyncIterator[Any]:
        ch = await self._resolve_channel(channel_id)
        if not hasattr(ch, "history"):
            return
        async for m in ch.history(limit=None, after=discord.Object(after_id), oldest_first=True):
            yield m

    async def _gap_fill_all(self) -> None:
        for w in await self.db.list_watched():
            if w.archived or w.kind == "forum":
                continue
            try:
                n = await gap_fill(self.db, self.ingestor, w.channel_id, self._fetch_after)
                if n:
                    log.info("Gap-filled %d messages in channel %s", n, w.channel_id)
            except PermissionError:
                log.warning("No access to channel %s for gap-fill", w.channel_id)
            except Exception:
                log.exception("gap-fill failed for channel %s", w.channel_id)

    async def _import_finished(self, job: ImportJob) -> None:
        done, total, oldest = await root_import_finished(self.db, job.root_id)
        if not done or job.root_id in self._announced_roots:
            return
        self._announced_roots.add(job.root_id)
        target_id = job.notice_channel_id or job.root_id
        ch = self.get_channel(target_id)
        text = import_notice(total, oldest, self.settings.tz)
        log.info("Import finished for root %s: %d messages", job.root_id, total)
        if ch is not None and hasattr(ch, "send"):
            with contextlib.suppress(discord.HTTPException):
                await ch.send(text, allowed_mentions=NO_MENTIONS)

    # ------------------------------------------------------------------ text for commands
    def version_text(self) -> str:
        version, commit = build_info()
        return commands.version_text(
            version, commit, self.settings.llm_model, self.settings.effective_selector_model
        )

    async def status_text(self, guild: discord.Guild) -> str:
        paused, _ = await self.db.get_guild_settings(guild.id)
        rows = []
        for w in await self.db.list_watched(guild.id):
            ch = guild.get_channel_or_thread(w.channel_id)
            name = f"#{ch.name}" if ch is not None else f"#{w.name or w.channel_id}"
            rows.append(
                (
                    w,
                    name,
                    await self.db.count_messages(w.channel_id),
                    await self.db.get_import_job(w.channel_id),
                )
            )
        return commands.status_text(
            paused=paused,
            limits_enabled=self.settings.limits_enabled,
            usage=await self.db.usage_today(guild.id),
            cap=await self.limiter.daily_cap(guild.id),
            model=self.settings.llm_model,
            selector_model=self.settings.effective_selector_model,
            channels=rows,
            tz=self.settings.tz,
        )


NOT_WATCHED_HINT_ONE_LINE = commands.NOT_WATCHED_HINT


def prune_backups(backup_dir: Path, keep: int) -> list[Path]:
    """Delete all but the newest ``keep`` backups; returns removed paths."""
    backups = sorted(backup_dir.glob("arbiter-*.sqlite3"))
    removed = backups[:-keep] if keep > 0 else []
    for old in removed:
        with contextlib.suppress(OSError):
            old.unlink()
    return removed


async def run_backup(db: Database, backup_dir: Path, keep: int = 7) -> Path:
    """`.backup` to the data volume (``Database.backup_to`` creates the dir), keep ``keep``."""
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    dest = backup_dir / f"arbiter-{stamp}.sqlite3"
    await db.backup_to(str(dest))
    await asyncio.to_thread(prune_backups, backup_dir, keep)
    return dest
