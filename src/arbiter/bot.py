"""Discord client: events, summons, delivery and background tasks (thin layer)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import sqlite3
import sys
import time
from collections import OrderedDict
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine, Generator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import discord

from arbiter import (
    allowlist,
    backup,
    buttons,
    commands,
    ledger,
    logs,
    maintenance,
    personality,
    reaction_summon,
    telemetry,
    welcome,
)
from arbiter import messages as msg
from arbiter.aliases import AliasStore
from arbiter.anthropic_llm import AnthropicClient, price_for
from arbiter.anthropic_llm import build_clients as build_anthropic_clients
from arbiter.config import Settings, build_info, is_openrouter
from arbiter.db import (
    METRICS_CARRY_DAY,
    STORAGE_GUIDANCE,
    Database,
    ImportJob,
    classify_sqlite_error,
)
from arbiter.ingest import (
    ChannelGoneError,
    HistoryImporter,
    Ingestor,
    gap_fill,
    is_thread,
    root_import_finished,
)
from arbiter.limits import LimitConfig, Limiter, Refusal, Ticket, refusal_reason
from arbiter.llm import CALL_DEADLINE_CAP, LLMClient
from arbiter.output import APPEAL_ARGUMENT_CHARS, NAME_CHARS, NO_MENTIONS, public_user_text
from arbiter.pipeline import (
    KeyedLocks,
    Pipeline,
    PipelineConfig,
    PipelineResult,
    QueueTimeout,
    SummonRequest,
    import_notice,
)
from arbiter.progress import (
    EDIT_MIN_INTERVAL,
    InteractionProgress,
    MessageProgress,
    ProgressEditor,
    keep_typing,
)
from arbiter.resilience import CircuitBreaker, ResilientChat
from arbiter.summon import decide_summon
from arbiter.supervisor import (
    SUPERVISOR_BASE_DELAY,
    SUPERVISOR_HEALTHY_AFTER,
    SUPERVISOR_MAX_DELAY,
    supervise,
)

log = logging.getLogger(__name__)

HEARTBEAT_INTERVAL = 30
SYNC_CONCURRENCY = 4  # channels gap-filled in parallel after (re)connecting
BACKUP_HOUR_UTC = 3
FOLLOW_UP_MEMORY = 10_000
HINT_INTERVAL = 600.0  # seconds between two hint replies (not watched / paused) per user
# The one cooldown-free follow-up per verdict: only its parties and summoner, and only this
# soon after the verdict (owner decision 2026-11-30, open question 9).
FREE_FOLLOW_UP_SECONDS = 1800.0
# Summons in one channel run one at a time (open question 8); one that can't start within
# this long gets a short "busy, try again" line instead.
SUMMON_QUEUE_SECONDS = 60.0
# Event-handler errors of the same kind (e.g. "disk full" on every message) log one line at
# most this often instead of a traceback per event.
EVENT_ERROR_LOG_INTERVAL = 300.0
META_COMMANDS_HASH = "commands_synced"
COMMAND_SYNC_MAX_AGE = 86400.0
# Results that are refusals, not answers: on a public slash command only the invoker sees
# them (a mention summon has no private channel and replies as usual). Failures ("error":
# the AI provider timed out, …) of a public command are public like its answer would have
# been (owner decision 2026-11-30, open question 17).
PRIVATE_RESULT_KINDS = frozenset({"info"})
METRICS_FLUSH_INTERVAL = 60.0  # seconds between writes of the daily usage rollups
SHUTDOWN_SUMMON_GRACE = 5.0  # close() waits this long for summons in flight (stop grace: 30 s)


def requested_kind(req: SummonRequest) -> str:
    """The summon kind before the pipeline decides (it refines it as it goes)."""
    if req.mode in ("tldr", "summary", "recall"):
        return req.mode
    return "clarify" if req.clarified else "question"


async def _stop_typing(typing: asyncio.Task[None] | None) -> None:
    if typing is not None and not typing.done():
        typing.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await typing


def make_intents() -> discord.Intents:
    intents = discord.Intents.none()
    intents.guilds = True
    intents.guild_messages = True
    intents.message_content = True
    intents.members = True
    return intents


# Re-exported: progress output and the loop supervisor moved to their own modules in round 16.
__all__ = [
    "EDIT_MIN_INTERVAL",
    "SUPERVISOR_BASE_DELAY",
    "SUPERVISOR_HEALTHY_AFTER",
    "SUPERVISOR_MAX_DELAY",
    "ArbiterBot",
    "InteractionProgress",
    "MessageProgress",
    "ProgressEditor",
    "keep_typing",
    "make_intents",
    "requested_kind",
    "supervise",
]


class ArbiterBot(discord.Client):
    def __init__(self, settings: Settings, db: Database) -> None:
        # Voice is out of scope (SPEC §14): silence discord.py's missing-voice-deps warnings.
        discord.VoiceClient.warn_nacl = False
        discord.VoiceClient.warn_dave = False
        intents = reaction_summon.apply_intents(make_intents(), settings)
        super().__init__(
            intents=intents,
            allowed_mentions=NO_MENTIONS,
            member_cache_flags=discord.MemberCacheFlags.from_intents(intents),
        )
        self.settings = settings
        self.db = db
        # ALLOWED_GUILD_IDS is checked once for every command (arbiter.allowlist).
        self.tree = allowlist.GatedCommandTree(self)
        self.aliases = AliasStore(db)
        self.arbiter_llm: LLMClient | AnthropicClient
        self.selector_llm: LLMClient | AnthropicClient
        self.fallback_llm: LLMClient | AnthropicClient | None = None
        if settings.llm_provider == "anthropic":
            # One provider, one key, one connection pool; the fallback is another Claude model.
            clients = build_anthropic_clients(settings)
            self.arbiter_llm, self.selector_llm = clients.arbiter, clients.selector
            self.fallback_llm = clients.fallback
            same_endpoint = True
        else:
            reasoning = settings.reasoning
            self.arbiter_llm = LLMClient(
                base_url=settings.llm_base_url,
                api_key=settings.openrouter_api_key.get_secret_value(),
                model=settings.llm_model,
                timeout=settings.llm_timeout_seconds,
                provider_prefs=settings.provider_prefs,
                reasoning=reasoning,
                max_retries=0,  # arbiter.resilience retries (bounded, jittered, Retry-After)
                deadline=settings.llm_deadline_seconds or None,
                deadline_cap=CALL_DEADLINE_CAP,
                first_text_deadline=settings.first_text_deadline,
                usage_accounting=is_openrouter(settings.llm_base_url),
            )
            same_endpoint = (
                settings.effective_selector_base_url == settings.llm_base_url
                and settings.effective_selector_api_key.get_secret_value()
                == settings.openrouter_api_key.get_secret_value()
            )
            # Selector + recall planner fail fast (own timeout, no HTTP retries: the pipeline
            # retries once and falls back). On the same endpoint it shares the arbiter's
            # connection pool, so the selector call leaves a warm connection for the arbiter.
            self.selector_llm = LLMClient(
                base_url=settings.effective_selector_base_url,
                api_key=settings.effective_selector_api_key.get_secret_value(),
                model=settings.effective_selector_model,
                timeout=min(settings.selector_timeout_seconds, settings.llm_timeout_seconds),
                **settings.endpoint_params(settings.effective_selector_base_url),
                client=self.arbiter_llm.client if same_endpoint else None,
                max_retries=0,
                deadline=settings.selector_deadline,
            )
            if settings.llm_fallback_model:
                fb_same = (
                    settings.effective_fallback_base_url == settings.llm_base_url
                    and settings.effective_fallback_api_key.get_secret_value()
                    == settings.openrouter_api_key.get_secret_value()
                )
                self.fallback_llm = LLMClient(
                    base_url=settings.effective_fallback_base_url,
                    api_key=settings.effective_fallback_api_key.get_secret_value(),
                    model=settings.llm_fallback_model,
                    timeout=settings.llm_timeout_seconds,
                    **settings.endpoint_params(
                        settings.effective_fallback_base_url, settings.llm_fallback_reasoning
                    ),
                    client=self.arbiter_llm.client if fb_same else None,
                    max_retries=0,
                    deadline=settings.llm_deadline_seconds or None,
                    deadline_cap=CALL_DEADLINE_CAP,
                )

        def breaker(name: str) -> CircuitBreaker:
            return CircuitBreaker(
                settings.llm_breaker_threshold,
                settings.llm_breaker_window_seconds,
                settings.llm_breaker_cooldown_seconds,
                name=name,
            )

        arbiter_breaker = breaker("arbiter")
        # Same endpoint and model: one provider, one breaker (selector failures count too).
        shared = same_endpoint and settings.effective_selector_model == settings.llm_model
        self.arbiter_chat = ResilientChat(
            self.arbiter_llm,
            fallback=self.fallback_llm,
            breaker=arbiter_breaker,
            fallback_breaker=breaker("fallback") if self.fallback_llm is not None else None,
            retries=1,
            name="arbiter",
        )
        # The selector has no fallback model: it falls back to the recent window as before.
        self.selector_chat = ResilientChat(
            self.selector_llm,
            breaker=arbiter_breaker if shared else breaker("selector"),
            retries=0,
            name="selector",
        )
        self.pipeline = Pipeline(
            db,
            PipelineConfig(
                window_hours=settings.context_window_hours,
                max_context_tokens=settings.max_context_tokens,
                selector_skip_messages=settings.selector_skip_messages,
                selector_skip_tokens=settings.selector_skip_tokens,
                verdict_cache_minutes=settings.verdict_cache_minutes,
                summary_gap_minutes=settings.summary_gap_minutes,
                summary_max_tokens=settings.summary_max_tokens,
                summon_deadline_seconds=settings.summon_deadline,
                question_max_msgs=settings.question_max_msgs,
                question_max_tokens=settings.question_max_tokens,
                question_tone_msgs=settings.question_tone_msgs,
                recall_max_tokens=settings.recall_max_tokens,
                tz=settings.tz,
                evidence_links=settings.evidence_links,
                verdict_reason=settings.verdict_buttons,
                personality_default=personality.parse(settings.personality_default),
            ),
            selector=self.selector_chat,
            arbiter=self.arbiter_chat,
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
            db,
            bot_user_id=0,
            trusted_bot_ids=settings.trusted_bot_id_set,
            aliases=self.aliases,
            role_ids_for=self.bot_role_ids_for,
            on_thread_watched=self._on_thread_watched,
        )
        self.importer = HistoryImporter(
            db,
            self.ingestor,
            self._fetch_page,
            on_finished=self._import_finished,
            guild_allowed=self.guild_allowed,
        )
        self._tasks: set[asyncio.Task[Any]] = set()
        # (verdict id, user id) pairs that already used their cooldown-free follow-up.
        self._follow_ups: OrderedDict[tuple[int, int], None] = OrderedDict()
        # (channel id, user id) -> when the "need Read Message History" hint was last sent.
        self._hints: OrderedDict[tuple[str, int, int], float] = OrderedDict()
        # Roots of a /watch whose thread import jobs are still being created.
        self._enumerating: set[int] = set()
        self._sync_task: asyncio.Task[Any] | None = None
        self._sync_again = False
        self._allowlist_logged = False
        self._event_errors: dict[str, float] = {}
        self._heartbeat_failing = False
        self.metrics = telemetry.Metrics()
        self._summons: set[asyncio.Task[Any]] = set()  # tasks running a summon right now
        # One summon (or appeal) at a time per channel, from the AI call to the reply.
        self._channel_slots = KeyedLocks()
        commands.register(self)
        ledger.register(self)  # /record, /leaderboard, /arbiter ledger (feature/ledger)
        self.reaction_summoner = reaction_summon.ReactionSummoner(self)

    # ------------------------------------------------------------------ tasks
    def spawn(self, coro: Coroutine[Any, Any, Any], name: str) -> asyncio.Task[Any]:
        """Start a background task, keep a reference and log (never swallow) its failure."""
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("background task %s failed", task.get_name(), exc_info=exc)

    def spawn_supervised(
        self, factory: Callable[[], Coroutine[Any, Any, Any]], name: str
    ) -> asyncio.Task[Any]:
        """A long-lived loop that must never silently die: restarted after a crash (or an
        unexpected return) with exponential backoff + jitter; cancelled cleanly on close."""
        return self.spawn(supervise(factory, name), name)

    # ------------------------------------------------------------------ lifecycle
    async def setup_hook(self) -> None:
        # Runs after login: our user id is known before any history is imported, so past
        # summons in imported history are recognised and kept out of context windows.
        if self.user is not None:
            self.ingestor.bot_user_id = self.user.id
        await self.sync_commands()
        self.spawn_supervised(self._heartbeat_loop, "heartbeat")
        self.spawn_supervised(self._backup_loop, "backup")
        self.spawn_supervised(self.importer.run_forever, "importer")
        self.spawn_supervised(self._metrics_loop, "metrics")
        self.spawn(self.warm_up_llm(), "llm-warm-up")
        buttons.setup(self)

    def commands_hash(self) -> str:
        version, commit = build_info()
        state = {
            "application_id": self.application_id,  # another bot token/app: sync again
            "guild": self.settings.dev_guild_id,
            "version": version,  # an older/newer build always syncs once
            "commit": commit,
            "commands": [c.to_dict(self.tree) for c in self.tree.get_commands()],
        }
        raw = json.dumps(state, sort_keys=True, default=str)
        return hashlib.sha256(raw.encode()).hexdigest()[:32]

    async def sync_commands(self) -> bool:
        """Register the slash commands — only when they changed (or once a day): a crash loop
        must not hammer Discord's command endpoint on every restart. A failed sync is logged
        and the bot keeps running with the commands registered last time."""
        digest = self.commands_hash()
        try:
            raw = await self.db.get_meta(META_COMMANDS_HASH)
            prev: Any = json.loads(raw) if raw else None
        except Exception:  # noqa: BLE001 - unreadable state: just sync
            prev = None
        now = time.time()
        if (
            not self.settings.force_command_sync
            and isinstance(prev, dict)
            and cast("dict[str, Any]", prev).get("hash") == digest
            and now - float(cast("dict[str, Any]", prev).get("at", 0)) < COMMAND_SYNC_MAX_AGE
        ):
            log.info("Slash commands unchanged since last sync; not re-registering")
            return False
        try:
            if self.settings.dev_guild_id:
                guild = discord.Object(self.settings.dev_guild_id)
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
                log.info(
                    "Synced %d commands to dev guild %s", len(synced), self.settings.dev_guild_id
                )
            else:
                synced = await self.tree.sync()
                log.info("Synced %d global commands", len(synced))
        except (discord.HTTPException, OSError, TimeoutError) as exc:
            log.error(
                "Slash command sync failed (%s); keeping the previously registered commands",
                getattr(exc, "status", type(exc).__name__),
            )
            return False
        try:
            await self.db.set_meta(META_COMMANDS_HASH, json.dumps({"hash": digest, "at": now}))
        except Exception as exc:  # noqa: BLE001
            log.warning("could not record the command sync: %s", exc)
        return True

    async def warm_up_llm(self) -> None:
        """Open the LLM endpoint connection(s) in the background (no tokens spent), so the
        first summon doesn't pay DNS + TCP + TLS."""
        # A selector sharing the arbiter's pool has nothing of its own to warm (returns False).
        await asyncio.gather(self.arbiter_llm.warm_up(), self.selector_llm.warm_up())

    async def close(self) -> None:
        await self.wait_for_summons()
        for t in list(self._tasks):
            t.cancel()
        for t in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        maintenance.request_stop()  # end a running FTS merge step loop promptly
        await self.flush_metrics()
        await super().close()
        await self.selector_llm.aclose()  # no-op when it shares the arbiter's pool
        if self.fallback_llm is not None:
            await self.fallback_llm.aclose()
        await self.arbiter_llm.aclose()

    async def on_ready(self) -> None:
        assert self.user is not None  # noqa: S101
        self.ingestor.bot_user_id = self.user.id
        log.info("Logged in as %s (%s) in %d guilds", self.user, self.user.id, len(self.guilds))
        if not self._allowlist_logged:  # on_ready can fire again after a reconnect
            self._allowlist_logged = True
            allowlist.log_startup(self)
        # New gateway session: nothing is known to be continuous until gap-filled again.
        self.ingestor.synced.clear()
        self.write_heartbeat()
        self.importer.wake()
        self.request_sync("ready")

    async def on_resumed(self) -> None:
        """Session resumed: Discord replays the missed events, but a gap-fill pass is cheap
        (channels with nothing new need no REST call) and catches anything lost."""
        log.info("Gateway session resumed")
        self.write_heartbeat()
        self.importer.wake()
        self.request_sync("resumed")

    def request_sync(self, why: str) -> None:
        """Single-flight startup sync: a reconnect while a sync runs queues exactly one more
        pass instead of a second concurrent one (no duplicate gap-fills/imports)."""
        if self._sync_task is not None and not self._sync_task.done():
            log.debug("sync already running; another pass queued (%s)", why)
            self._sync_again = True
            return
        self._sync_again = False
        self._sync_task = self.spawn(self._sync_loop(), "startup-sync")

    async def _sync_loop(self) -> None:
        while True:
            await self.startup_sync()
            if not self._sync_again:
                return
            self._sync_again = False

    async def on_error(self, event_method: str, /, *args: Any, **kwargs: Any) -> None:
        """Event handler failures: a storage problem (disk full, locked, read-only) that would
        repeat on every message is logged as one line, rate-limited; anything else keeps
        discord.py's full traceback."""
        exc = sys.exc_info()[1]
        if isinstance(exc, sqlite3.Error):
            kind = classify_sqlite_error(exc)
            now = time.monotonic()
            last = self._event_errors.get(kind)
            if last is None or now - last >= EVENT_ERROR_LOG_INTERVAL:
                self._event_errors[kind] = now
                log.error(
                    "%s failed: database %s (%s) — %s",
                    event_method,
                    kind,
                    exc,
                    STORAGE_GUIDANCE.get(kind, ""),
                )
            return
        # discord.py calls on_error from inside its except block, so exc_info is set.
        log.exception("Ignoring exception in %s", event_method)  # noqa: LOG004

    def guild_allowed(self, guild_id: int | None) -> bool:
        """ALLOWED_GUILD_IDS check against the current settings (arbiter.allowlist)."""
        return self.settings.guild_allowed(guild_id)

    def bot_role_ids_for(self, guild_id: int) -> list[int]:
        guild = self.get_guild(guild_id)
        if guild is None:
            return []
        role = guild.self_role
        return [role.id] if role is not None else []

    # ------------------------------------------------------------------ metrics
    async def flush_metrics(self) -> None:
        """Persist the daily usage rollups (kept in memory and retried if the DB fails)."""
        try:
            await self.metrics.flush(self.db)
        except Exception as exc:  # noqa: BLE001 - the deltas stay pending; DB errors are logged
            log.warning("could not persist usage metrics: %s", type(exc).__name__)

    async def _metrics_loop(self) -> None:
        while True:
            await asyncio.sleep(METRICS_FLUSH_INTERVAL)
            logs.flush_suppressed()  # "(repeated N×)" summaries of quiet-again warnings
            await self.flush_metrics()

    @contextlib.contextmanager
    def _tracking_summon(self) -> Generator[None]:
        task = asyncio.current_task()
        if task is not None:
            self._summons.add(task)
        try:
            yield
        finally:
            if task is not None:
                self._summons.discard(task)

    async def wait_for_summons(self, grace: float = SHUTDOWN_SUMMON_GRACE) -> None:
        """On shutdown: give summons in flight a moment to deliver and log their line
        before the final metrics flush (bounded; they are not cancelled here)."""
        me = asyncio.current_task()
        pending = [t for t in self._summons if t is not me and not t.done()]
        if not pending:
            return
        log.info("Waiting up to %.0fs for %d summon(s) in flight", grace, len(pending))
        _, still = await asyncio.wait(pending, timeout=grace)
        if still:
            log.warning("%d summon(s) still running at shutdown", len(still))

    def note_refusal(self, kind: str, guild_id: int, channel_id: int, reason: str) -> None:
        """A summon refused before the pipeline (not watched, cooldown, cap, …): it still
        gets its summon line and counts in the metrics."""
        with telemetry.summon(kind, guild_id, channel_id) as ev:
            ev.refuse(reason)
            self.metrics.finish(ev)

    def finish_summon(
        self, ev: telemetry.SummonEvent, result: PipelineResult | None, delivered: bool
    ) -> None:
        """Settle kind/path/outcome from the result and emit the summon line."""
        if result is not None:
            if result.kind == "clarify":
                ev.kind = "clarify"
            elif result.kind == "cached":
                ev.kind, ev.path = "verdict", "cached"
            elif result.kind == "verdict" and ev.kind not in ("appeal", "follow-up"):
                ev.kind = "verdict"
        if ev.outcome == "ok":
            if result is None:
                ev.error("cancelled")
            elif result.kind == "error":
                ev.error("unknown")
            elif result.kind == "info":
                ev.refuse("info")
            elif not delivered:
                ev.error("deliver")
        self.metrics.finish(ev)

    # ------------------------------------------------------------------ heartbeat / backup
    def gateway_healthy(self) -> bool:
        """Connected right now: is_ready() stays true while reconnecting, so also require an
        open websocket and a finite heartbeat latency."""
        ws = getattr(self, "ws", None)
        return (
            self.is_ready()
            and not self.is_closed()
            and ws is not None
            and bool(getattr(ws, "open", False))
            and math.isfinite(self.latency)
        )

    def write_heartbeat(self) -> None:
        path = self.settings.effective_heartbeat_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{time.time():.0f}\n")
        except OSError as exc:
            if not getattr(self, "_heartbeat_failing", False):  # once, not every 30 s
                log.warning("cannot write heartbeat file %s: %s", path, exc)
            self._heartbeat_failing = True
            return
        if getattr(self, "_heartbeat_failing", False):
            log.info("heartbeat file %s writable again", path)
            self._heartbeat_failing = False

    async def _heartbeat_loop(self) -> None:
        while True:
            if self.gateway_healthy():
                self.write_heartbeat()
            await asyncio.sleep(HEARTBEAT_INTERVAL)

    async def backup_now(self) -> backup.BackupResult:
        result = await backup.run_backup(
            self.db,
            self.settings.backup_dir,
            self.settings.backup_keep,
            self.settings.backup_copy_path,
            self.settings.arbiter_instance,
        )
        _, last_ok = await backup.backup_state(self.db)
        if backup.is_stale(last_ok, time.time()):
            log.warning(
                "No successful backup in the last %d h (backup dir %s)",
                backup.STALE_AFTER_SECONDS // 3600,
                self.settings.backup_dir,
            )
        return result

    async def _backup_loop(self) -> None:
        # Catch up a missed night (bot was down at 03:00, or never backed up yet). Also when
        # nothing is recorded yet (first start after upgrading), so /arbiter status has data.
        try:
            stale = await asyncio.to_thread(backup.needs_catchup, self.settings.backup_dir)
            _, last_ok = await backup.backup_state(self.db)
            if stale or last_ok is None:
                log.info("No recorded backup in the last 24 h: backing up now")
                await self.backup_now()
        except Exception:
            log.exception("Startup backup catch-up failed")
        while True:
            now = datetime.now(UTC)
            nxt = now.replace(hour=BACKUP_HOUR_UTC, minute=0, second=0, microsecond=0)
            if nxt <= now:
                nxt += timedelta(days=1)
            await asyncio.sleep((nxt - now).total_seconds())
            try:
                await self.backup_now()
            except Exception:
                log.exception("Nightly backup failed")
            try:
                await maintenance.run_maintenance(self.db)
            except Exception:
                log.exception("Nightly maintenance failed")

    # ------------------------------------------------------------------ startup sync
    async def startup_sync(self) -> None:
        """After (re)connecting: discover threads created while offline, then gap-fill every
        watched channel from its high-water mark and mark it in sync."""
        await self.announce_pending_imports()
        allowed = self.settings.guild_allowed
        watched = [w for w in await self.db.list_watched() if allowed(w.guild_id)]
        for w in watched:
            if w.parent_id is None:
                parent = self.get_channel(w.channel_id)
                if parent is not None:
                    try:
                        await self.discover_threads(parent)
                    except Exception:
                        log.exception("thread discovery failed for %s", w.channel_id)
        sem = asyncio.Semaphore(SYNC_CONCURRENCY)

        async def one(w: Any) -> int:
            async with sem:
                return await self.sync_channel(w.channel_id, archived=w.archived, kind=w.kind)

        # Lost access earlier: retried on the next /watch, not every restart.
        counts = await asyncio.gather(
            *(
                one(w)
                for w in await self.db.list_watched()
                if w.gone is None and allowed(w.guild_id)
            )
        )
        filled = [n for n in counts if n]
        if filled:
            log.info("Gap-fill: %d messages in %d channel(s)", sum(filled), len(filled))

    async def sync_channel(self, channel_id: int, *, archived: bool = False, kind: str = "") -> int:
        n = 0
        if not archived and kind != "forum":
            try:
                # The gateway cache knows each channel's newest message id: channels with
                # nothing new since the high-water mark need no REST call at all.
                cached = self.get_channel(channel_id)
                n = await gap_fill(
                    self.db,
                    self.ingestor,
                    channel_id,
                    self._fetch_after,
                    last_message_id=getattr(cached, "last_message_id", None),
                )
                if n:
                    log.debug("Gap-filled %d messages in channel %s", n, channel_id)
            except ChannelGoneError:
                if await self.db.mark_gone(channel_id, "deleted"):
                    log.info("Channel %s no longer exists; stopped watching it", channel_id)
                return 0
            except PermissionError:
                if await self.db.mark_gone(channel_id, "inaccessible"):
                    log.warning(
                        "No access to channel %s for gap-fill; skipping it until the next /watch",
                        channel_id,
                    )
                return 0
            except Exception:
                log.exception("gap-fill failed for channel %s", channel_id)
                return 0
        self.ingestor.synced.add(channel_id)
        return n

    async def discover_threads(self, parent: Any) -> int:
        """Watch threads/forum posts under ``parent`` that we haven't seen (e.g. created while
        offline) and refresh archived flags. Returns the number of newly watched threads."""
        since = await self.db.get_threads_synced_at(parent.id)
        started = time.time()
        known = {t.channel_id: t for t in await self.db.list_threads(parent.id)}
        found: dict[int, Any] = {t.id: t for t in getattr(parent, "threads", [])}
        cutoff = since - 86400 if since else None
        for private in (False, True):
            try:
                async for t in parent.archived_threads(limit=None, private=private):
                    found[t.id] = t
                    ts = getattr(t, "archive_timestamp", None)
                    if cutoff is not None and ts is not None and ts.timestamp() < cutoff:
                        break
            except (discord.Forbidden, discord.HTTPException, AttributeError, TypeError):
                continue
        new = 0
        for t in found.values():
            k = known.get(t.id)
            if k is None:
                if await self.ingestor.watch_thread(t):
                    new += 1
            elif k.archived != bool(t.archived):
                await self.db.set_archived(t.id, bool(t.archived))
        await self.db.set_threads_synced_at(parent.id, started)
        return new

    async def _on_thread_watched(self, thread: Any) -> None:
        """Every newly watched thread gets an import job (cheap for brand-new threads)."""
        stop_before = self._stop_before()
        await self.db.upsert_import_job(
            thread.id,
            thread.guild.id,
            thread.parent_id,
            stop_before=stop_before,
            notice_channel_id=None,
        )
        self.importer.wake()

    def _stop_before(self) -> float | None:
        if self.settings.import_full_history:
            return None
        return time.time() - self.settings.context_window_hours * 3600

    # ------------------------------------------------------------------ ingestion events
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or self.user is None:
            return
        if not self.settings.guild_allowed(message.guild.id):
            return  # ALLOWED_GUILD_IDS: not recorded, never answered
        recorded = await self.ingestor.channel_is_recorded(message.channel)
        stored = await self.ingestor.on_message(message, recorded=True) if recorded else None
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
            bot_role_ids=self.bot_role_ids_for(message.guild.id),
            reply_to_id=reply_to_id,
            reply_to_author_id=reply_author,
            clarify=self.pipeline.clarify,
        )
        if not decision.summon:
            return
        if stored is not None and not stored.is_summon:
            await self.db.mark_summon(stored.id)
        guess = "clarify" if decision.clarify is not None else "question"
        if not recorded:
            self.note_refusal(guess, message.guild.id, message.channel.id, "not_watched")
            with contextlib.suppress(discord.HTTPException):
                if self._hint_due("not_watched", message.channel.id, message.author.id):
                    await message.reply(
                        msg.NOT_WATCHED, mention_author=False, allowed_mentions=NO_MENTIONS
                    )
            return
        paused, _ = await self.db.get_guild_settings(message.guild.id)
        if paused:
            self.note_refusal(guess, message.guild.id, message.channel.id, "paused")
            # Paused: record, and say so at most once per member and channel per 10 min.
            if self._hint_due("paused", message.channel.id, message.author.id):
                with contextlib.suppress(discord.HTTPException):
                    await message.reply(
                        msg.PAUSED, mention_author=False, allowed_mentions=NO_MENTIONS
                    )
            return
        # Without Read Message History the summon still runs, but only on the summoner's own
        # messages and the one they replied to (open question 10).
        restricted = not await self.member_can_read_history(message)
        prev = (
            await self.db.verdict_by_bot_message(message.channel.id, reply_to_id)
            if reply_to_id is not None
            else None
        )
        # Clarify replies and follow-ups on a verdict continue an earlier summon: no cooldown
        # (they still count toward the daily cap). A follow-up is exempt once per user and
        # verdict, only for the verdict's parties and summoner and only within
        # FREE_FOLLOW_UP_SECONDS — otherwise replying to an old verdict again and again would
        # be a way around every cooldown. (No await between this check and the claim below.)
        follow_up = (
            prev is not None
            and self.free_follow_up_allowed(prev, message.author.id)
            and self._claim_follow_up(prev.id, message.author.id)
        )
        follow_up_key = (prev.id, message.author.id) if follow_up and prev is not None else None
        try:
            ticket = await self.limiter.acquire(
                message.guild.id,
                message.channel.id,
                message.author.id,
                exempt=decision.clarify is not None or follow_up,
            )
        except BaseException:
            self._release_follow_up(follow_up_key)  # e.g. database busy: nothing was used
            raise
        if isinstance(ticket, str):
            self._release_follow_up(follow_up_key)  # refused (daily cap): keep the free one
            kind = "follow-up" if prev is not None and guess == "question" else guess
            self.note_refusal(kind, message.guild.id, message.channel.id, refusal_reason(ticket))
            with contextlib.suppress(discord.HTTPException):
                await message.reply(ticket, mention_author=False, allowed_mentions=NO_MENTIONS)
            return
        if decision.clarify is not None:
            self.pipeline.clarify.consume(message.channel.id, message.author.id, reply_to_id)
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
            history_restricted=restricted,
        )
        result = await self.run_summon(
            req, MessageProgress(message), ticket, typing_channel=message.channel
        )
        if result.kind in ("error", "info"):
            # Failed (LLM error) or answered without a ruling: like the cooldown, the free
            # follow-up is handed back.
            self._release_follow_up(follow_up_key)

    async def member_can_read_history(self, message: Any) -> bool:
        """The summoner can read this channel's history (see commands.can_read_history).

        A thread whose parent isn't in the cache can't compute permissions: the parent is
        fetched (a thread's history permissions are its parent's). If that also fails, the
        check is skipped — the author just posted here, and a wrong "you can't read history"
        hint would be worse."""
        channel, author = message.channel, message.author
        try:
            perms = channel.permissions_for(author)
        except Exception as exc:  # noqa: BLE001 - discord.ClientException: parent not cached
            parent_id = getattr(channel, "parent_id", None)
            perms = None
            if parent_id is not None:
                try:
                    parent = await self.fetch_channel(parent_id)
                    perms = parent.permissions_for(author)  # type: ignore[union-attr]
                except Exception:  # noqa: BLE001
                    perms = None
            if perms is None:
                log.debug("history permission check skipped: %s", type(exc).__name__)
                return True
        return commands.can_read_history(perms)

    def free_follow_up_allowed(self, verdict: Any, user_id: int) -> bool:
        """The verdict's parties and summoner, within FREE_FOLLOW_UP_SECONDS of it."""
        if self.pipeline.clock() - verdict.created_at > FREE_FOLLOW_UP_SECONDS:
            return False
        return user_id in verdict.parties or user_id == verdict.summoner_id

    def _hint_due(self, kind: str, channel_id: int, user_id: int) -> bool:
        """At most one hint of ``kind`` ("not_watched" / "paused") per user and channel
        every HINT_INTERVAL seconds; each kind is throttled separately."""
        now = time.monotonic()
        key = (kind, channel_id, user_id)
        last = self._hints.get(key)
        if last is not None and now - last < HINT_INTERVAL:
            return False
        self._hints[key] = now
        self._hints.move_to_end(key)
        while len(self._hints) > FOLLOW_UP_MEMORY:
            self._hints.popitem(last=False)
        return True

    def _release_follow_up(self, key: tuple[int, int] | None) -> None:
        if key is not None:
            self._follow_ups.pop(key, None)

    def _claim_follow_up(self, verdict_id: int, user_id: int) -> bool:
        """True the first time ``user_id`` follows up on ``verdict_id`` (synchronous)."""
        key = (verdict_id, user_id)
        if key in self._follow_ups:
            return False
        self._follow_ups[key] = None
        while len(self._follow_ups) > FOLLOW_UP_MEMORY:
            self._follow_ups.popitem(last=False)
        return True

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        # Only delivered when REACTION_SUMMON=true (guild_reactions intent).
        await self.reaction_summoner.handle(payload)

    async def on_guild_join(self, guild: discord.Guild) -> None:
        if await allowlist.on_guild_join(self, guild):
            return  # not in ALLOWED_GUILD_IDS: left, no welcome
        await welcome.on_guild_join(self, guild)  # no-op unless WELCOME_MESSAGE=true

    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        await self.ingestor.on_raw_edit(payload.message_id, dict(payload.data))

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        await self.ingestor.on_raw_delete([payload.message_id])

    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        await self.ingestor.on_raw_delete(payload.message_ids)

    async def on_thread_create(self, thread: discord.Thread) -> None:
        if not self.settings.guild_allowed(thread.guild.id):
            return
        if thread.parent_id and await self.db.is_watched(thread.parent_id):
            await self.ingestor.watch_thread(thread)

    async def on_thread_join(self, thread: discord.Thread) -> None:
        # Bot added to a (private) thread: same as discovering it.
        await self.on_thread_create(thread)

    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        """A thread was deleted on Discord: stop watching it, keep its stored messages."""
        if await self.db.mark_gone(payload.thread_id, "deleted"):
            self.ingestor.synced.discard(payload.thread_id)
            log.info("Thread %s was deleted; stopped watching it", payload.thread_id)

    async def on_raw_thread_update(self, payload: discord.RawThreadUpdateEvent) -> None:
        # Typed as always present, but a partial payload may lack it.
        metadata = cast("dict[str, Any]", payload.data.get("thread_metadata") or {})
        archived = metadata.get("archived")
        if archived is None:
            return
        await self.apply_thread_archive_state(payload.thread_id, bool(archived), payload.thread)

    async def apply_thread_archive_state(
        self, thread_id: int, archived: bool, thread: Any = None
    ) -> None:
        w = await self.db.get_watched(thread_id)
        if w is None:
            if thread is not None and not archived:
                await self.on_thread_create(thread)
            return
        if w.archived == archived:
            return
        await self.db.set_archived(thread_id, archived)
        if not archived and w.active and self.settings.guild_allowed(w.guild_id):
            self.spawn(self.sync_channel(thread_id), f"unarchive-{thread_id}")

    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if not self.settings.guild_allowed(after.guild.id):
            return
        if before.display_name != after.display_name or before.name != after.name:
            await self.db.upsert_member(after.guild.id, after.id, after.name, after.display_name)

    # ------------------------------------------------------------------ summons
    async def gate(
        self, guild_id: int, channel_id: int, user_id: int, *, exempt: bool = False
    ) -> str | Ticket:
        paused, _ = await self.db.get_guild_settings(guild_id)
        if paused:
            return Refusal(msg.PAUSED, "paused")
        return await self.limiter.acquire(guild_id, channel_id, user_id, exempt=exempt)

    async def run_summon(
        self,
        req: SummonRequest,
        progress: MessageProgress | InteractionProgress,
        ticket: Ticket | None,
        *,
        typing_channel: Any = None,
    ) -> PipelineResult:
        with (
            self._tracking_summon(),
            telemetry.summon(requested_kind(req), req.guild_id, req.channel_id) as ev,
        ):
            result: PipelineResult | None = None
            delivered = False
            # What a clarifying question continues: a ⚖️ reaction has no text of its own.
            text = req.text or ("rule on this" if req.ruling else "")
            try:
                typing = (
                    asyncio.create_task(keep_typing(typing_channel), name="typing")
                    if typing_channel is not None
                    else None
                )
                try:
                    queued_at = self.pipeline.clock()
                    async with self.channel_slot(req.channel_id, progress) as waited:
                        try:
                            if waited:
                                # A verdict on this dispute may have been posted meanwhile.
                                result = await self.pipeline.ruled_while_waiting(req, queued_at)
                            if result is None:
                                result = await self.pipeline.run(req, progress)
                        except discord.HTTPException as exc:
                            log.warning("Discord error during summon: %s", exc.status)
                            ev.error("discord")
                            result = PipelineResult(msg.DISCORD_ERROR, "error")
                        except Exception:
                            log.exception("summon failed")
                            ev.error("internal")
                            result = PipelineResult(msg.INTERNAL_ERROR, "error")
                        finally:
                            await _stop_typing(typing)
                        # Delivered inside the slot: the next summon sees this verdict posted.
                        delivered = await self._deliver(
                            req.channel_id, req.user_id, text, result, progress, ticket
                        )
                except QueueTimeout:
                    await _stop_typing(typing)
                    ev.refuse("busy")
                    result = PipelineResult(msg.SUMMON_BUSY, "info")
                    delivered = await self._deliver(
                        req.channel_id, req.user_id, text, result, progress, ticket
                    )
                finally:
                    await _stop_typing(typing)  # e.g. cancelled while waiting for the slot
            except BaseException:
                if ev.outcome == "ok":
                    ev.error("internal" if result is not None else "cancelled")
                raise
            finally:
                self.finish_summon(ev, result, delivered)
        assert result is not None  # noqa: S101 - neither context manager swallows exceptions
        return result

    @contextlib.asynccontextmanager
    async def channel_slot(
        self, channel_id: int, progress: MessageProgress | InteractionProgress
    ) -> AsyncGenerator[bool]:
        """Run one summon at a time in ``channel_id`` (open question 8). Yields whether this
        one had to wait; raises :class:`QueueTimeout` after SUMMON_QUEUE_SECONDS."""
        waited = self._channel_slots.busy(channel_id)
        if waited:
            await progress.status(msg.QUEUED)
        async with self._channel_slots.hold(channel_id, max_wait=SUMMON_QUEUE_SECONDS):
            yield waited

    async def _deliver(
        self,
        channel_id: int,
        user_id: int,
        text: str,
        result: PipelineResult,
        progress: MessageProgress | InteractionProgress,
        ticket: Ticket | None,
    ) -> bool:
        """Post the final text; True if it reached Discord."""
        delivered = False
        msg_id = None
        view: discord.ui.View | None = None
        try:
            view = await buttons.safe_view_for(self, result)
            private = result.kind in PRIVATE_RESULT_KINDS
            try:
                msg_id = await progress.final(result.text, private=private, view=view)
            except discord.HTTPException as exc:
                if view is None:
                    raise
                # Discord rejected the components: the verdict still goes out, without them.
                log.warning("verdict buttons rejected (%s); posting without", exc.status)
                view = None
                msg_id = await progress.final(result.text, private=private)
            delivered = True
        except discord.HTTPException as exc:
            log.warning("could not deliver answer: %s", exc.status)
        except Exception as exc:  # noqa: BLE001 - e.g. a network error (aiohttp/OSError)
            log.warning("could not deliver answer: %s", type(exc).__name__)
        finally:
            if ticket is not None:
                # Only completed requests use quota; failures also hand the cooldown back.
                await self.limiter.finish(
                    ticket, ok=delivered and result.kind not in ("error", "info")
                )
        if msg_id is None:
            return delivered
        if result.kind == "verdict" and result.verdict_id is not None:
            await self.db.set_verdict_message(result.verdict_id, msg_id)
            if view is not None:
                await buttons.track(self, result)
        elif result.kind == "clarify":
            self.pipeline.clarify.register(channel_id, user_id, msg_id, text)
        return delivered

    async def run_interaction_summon(
        self,
        interaction: discord.Interaction,
        req: SummonRequest,
        ticket: Ticket | None,
        *,
        ephemeral: bool = False,
    ) -> None:
        await self.run_summon(req, InteractionProgress(interaction, ephemeral=ephemeral), ticket)

    async def run_interaction_appeal(
        self,
        interaction: discord.Interaction,
        argument: str,
        ticket: Ticket | None,
        *,
        verdict_id: int | None = None,
        history_restricted: bool = False,
    ) -> None:
        """/appeal (the channel's last verdict) or, with ``verdict_id``, a verdict's Appeal
        button (VERDICT_BUTTONS).

        Public: once admitted, the appeal's message shows who appealed and their (filtered)
        argument above the progress and the final ruling, so the channel sees both. Refusals
        stay private and never show the argument; an error after admission (no ruling, e.g.
        the AI provider timed out) is shown publicly under the argument, and the party keeps
        their appeal. The quote is the filtered argument; the AI gets the original as untrusted
        data. ``history_restricted``: the appellant lacks Read Message History (the model then
        only sees their own messages)."""
        assert interaction.guild_id is not None  # noqa: S101
        assert interaction.channel_id is not None  # noqa: S101
        display = getattr(interaction.user, "display_name", interaction.user.name)
        header = msg.appeal_statement(
            public_user_text(display, NAME_CHARS),
            public_user_text(argument, APPEAL_ARGUMENT_CHARS),
        )
        progress = InteractionProgress(interaction, header=header)
        with (
            self._tracking_summon(),
            telemetry.summon("appeal", interaction.guild_id, interaction.channel_id) as ev,
        ):
            result: PipelineResult | None = None
            delivered = False
            try:
                try:
                    async with self.channel_slot(interaction.channel_id, progress):
                        try:
                            result = await self.pipeline.appeal(
                                interaction.guild_id,
                                interaction.channel_id,
                                interaction.user.id,
                                display,
                                argument,
                                progress,
                                verdict_id=verdict_id,
                                history_restricted=history_restricted,
                            )
                        except Exception:
                            log.exception("appeal failed")
                            ev.error("internal")
                            result = PipelineResult(msg.INTERNAL_ERROR, "error")
                        delivered = await self._deliver(
                            interaction.channel_id,
                            interaction.user.id,
                            argument,
                            result,
                            progress,
                            ticket,
                        )
                except QueueTimeout:
                    ev.refuse("busy")
                    result = PipelineResult(msg.SUMMON_BUSY, "info")
                    delivered = await self._deliver(
                        interaction.channel_id,
                        interaction.user.id,
                        argument,
                        result,
                        progress,
                        ticket,
                    )
            except BaseException:
                if ev.outcome == "ok":
                    ev.error("internal" if result is not None else "cancelled")
                raise
            finally:
                self.finish_summon(ev, result, delivered)

    # ------------------------------------------------------------------ watch / import
    async def post_watch_notice(self, target: Any) -> int | None:
        """Post the consent notice *in the watched channel*. Returns the id of the channel it
        was posted in (a new post for forums), or None if that isn't possible."""
        try:
            if isinstance(target, discord.ForumChannel):
                created = await target.create_thread(
                    name=msg.WATCH_FORUM_POST_TITLE,
                    content=msg.WATCH_NOTICE,
                    allowed_mentions=NO_MENTIONS,
                )
                return created.thread.id
            if hasattr(target, "send"):
                await target.send(msg.WATCH_NOTICE, allowed_mentions=NO_MENTIONS)
                return target.id
        except discord.HTTPException as exc:
            log.warning("cannot post watch notice in %s: %s", target.id, exc.status)
        return None

    async def watch(self, target: Any, by: int, *, notice_channel_id: int | None) -> bool:
        """Start watching. Returns True if newly watched (False: already active)."""
        guild = target.guild
        previous = await self.db.get_watched(target.id)
        # /watch retries channels/threads we lost access to earlier.
        for cid in await self.db.clear_inaccessible(target.id):
            w = await self.db.get_watched(cid)
            if w is not None and w.active:
                self.spawn(self.sync_channel(cid, archived=w.archived, kind=w.kind), f"retry-{cid}")
        if previous is not None and previous.active:
            return False
        if is_thread(target):
            await self.db.watch_channel(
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
            await self.db.watch_channel(target.id, guild.id, kind=kind, name=target.name, by=by)
        self.ingestor.synced.add(target.id)
        if previous is None:
            self.spawn(self._enqueue_imports(target, notice_channel_id), f"enqueue-{target.id}")
        else:
            # Re-watch after an /unwatch period: /unwatch deactivated the threads too, so
            # they are watched again (else they would never record anything again), then
            # everything catches up from its newest stored message.
            if not is_thread(target):
                await self.db.reactivate_threads(target.id)
            self.spawn(self.catch_up(target), f"rewatch-{target.id}")
        return True

    async def catch_up(self, target: Any) -> None:
        if not is_thread(target):
            await self.discover_threads(target)
        ids = [target.id] + [t.channel_id for t in await self.db.list_threads(target.id)]
        for cid in ids:
            w = await self.db.get_watched(cid)
            if w is None or not w.active:
                continue
            await self.db.upsert_import_job(
                cid,
                target.guild.id,
                target.id,
                stop_before=self._stop_before(),
                notice_channel_id=None,
            )  # no-op unless missing / previously skipped
            await self.sync_channel(cid, archived=w.archived, kind=w.kind)
        self.importer.wake()

    def unwatch_local(self, channel_id: int) -> None:
        self.ingestor.synced.discard(channel_id)

    async def _enqueue_imports(self, target: Any, notice_channel_id: int | None) -> None:
        """Create the import jobs of a /watch (channel + all its threads). The importer starts
        on the first job right away (recent context within seconds), but the "Imported …"
        notice waits until every thread has its job: otherwise a root that finishes while
        threads are still being listed is announced early, without them, and announced again
        once the threads are done."""
        root = target.id
        self._enumerating.add(root)
        cancelled = False
        try:
            await self._create_import_jobs(target, notice_channel_id)
        except asyncio.CancelledError:
            cancelled = True  # shutdown: the startup check announces after the restart
            raise
        finally:
            self._enumerating.discard(root)
            if not cancelled:
                # Also when creating the jobs failed: announce what was enqueued, or the
                # notice suppressed meanwhile would never be posted.
                await self._announce_import_safely(root)

    async def _announce_import_safely(self, root_id: int) -> None:
        try:
            await self._announce_import(root_id)
        except Exception:
            log.exception("import notice for root %s failed", root_id)

    async def announce_pending_imports(self) -> None:
        """Startup: post notices of /watch imports that finished but were never announced
        (e.g. the bot restarted while the threads were being listed)."""
        for root in await self.db.pending_notice_roots():
            if root not in self._enumerating:
                await self._announce_import_safely(root)

    async def _create_import_jobs(self, target: Any, notice_channel_id: int | None) -> None:
        stop_before = self._stop_before()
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
            # Job first (carries the notice channel), then watch (its hook is then a no-op).
            await self.db.upsert_import_job(
                thread.id,
                guild_id,
                root,
                stop_before=stop_before,
                notice_channel_id=notice_channel_id,
            )
            await self.ingestor.watch_thread(thread)
        await self.db.set_threads_synced_at(target.id, time.time())
        self.importer.wake()

    async def _all_threads(self, channel: Any) -> list[Any]:
        threads: dict[int, Any] = {t.id: t for t in getattr(channel, "threads", [])}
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
            except discord.NotFound as exc:  # 404 / Unknown Channel (10003)
                raise ChannelGoneError(str(channel_id)) from exc
            except discord.Forbidden as exc:  # 403 / Missing Access (50001)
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
        except (discord.Forbidden, discord.NotFound) as exc:
            raise PermissionError(str(channel_id)) from exc

    async def _fetch_after(self, channel_id: int, after_id: int) -> AsyncIterator[Any]:
        ch = await self._resolve_channel(channel_id)
        if not hasattr(ch, "history"):
            return
        try:
            async for m in ch.history(
                limit=None, after=discord.Object(after_id), oldest_first=True
            ):
                yield m
        except discord.NotFound as exc:
            raise ChannelGoneError(str(channel_id)) from exc
        except discord.Forbidden as exc:
            raise PermissionError(str(channel_id)) from exc

    async def _import_finished(self, job: ImportJob) -> None:
        if job.root_id in self._enumerating:
            return  # announced by _enqueue_imports once all thread jobs exist
        await self._announce_import(job.root_id)

    async def _announce_import(self, root_id: int) -> None:
        done, total, oldest = await root_import_finished(self.db, root_id)
        if not done:
            return
        jobs = await self.db.list_import_jobs(root_id=root_id)
        if jobs and not self.settings.guild_allowed(jobs[0].guild_id):
            return  # ALLOWED_GUILD_IDS: kept pending (announced if the guild is allowed again)
        notice_ids = {j.notice_channel_id for j in jobs if j.notice_channel_id}
        if not notice_ids:
            return  # already announced, or a background (startup/thread) import
        if not await self.db.clear_import_notice(root_id):  # persist: announce once
            return  # another announcer (e.g. a resume's sync) claimed it meanwhile
        text = import_notice(total, oldest, self.settings.tz)
        log.info("Import finished for root %s: %d messages", root_id, total)
        ch = self.get_channel(min(notice_ids))
        if ch is not None and hasattr(ch, "send"):
            messageable = cast("discord.abc.Messageable", ch)
            with contextlib.suppress(discord.HTTPException):
                await messageable.send(text, allowed_mentions=NO_MENTIONS)

    # ------------------------------------------------------------------ text for commands
    def version_text(self) -> str:
        version, commit = build_info()
        return commands.version_text(
            version, commit, self.settings.llm_model, self.settings.effective_selector_model
        )

    async def status_text(self, guild: discord.Guild) -> str:
        """/arbiter status: current model + price, and this server's spend today / 7 d /
        30 d / all time (``metrics_daily`` rollups plus the not yet flushed ones)."""
        now = time.time()
        days = telemetry.merge_days(
            await self.db.daily_metrics(guild.id, METRICS_CARRY_DAY),
            self.metrics.pending_for(guild.id),
        )
        real_days = sorted(d for d in days if d != METRICS_CARRY_DAY)
        all_label = "All time"
        if real_days and METRICS_CARRY_DAY not in days:
            all_label += f" (since {real_days[0]})"
        periods = [
            ("Today", telemetry.sum_days(days, telemetry.utc_day(now))),
            ("7 days", telemetry.sum_days(days, telemetry.utc_day(now - 6 * 86400))),
            ("30 days", telemetry.sum_days(days, telemetry.utc_day(now - 29 * 86400))),
            (all_label, telemetry.sum_days(days, METRICS_CARRY_DAY)),
        ]
        anthropic = self.settings.llm_provider == "anthropic"
        model, selector_model = self.settings.llm_model, self.settings.effective_selector_model
        return commands.status_text(
            provider=self.settings.llm_provider,
            model=model,
            price=price_for(model) if anthropic else None,
            selector_model=selector_model,
            selector_price=price_for(selector_model) if anthropic else None,
            periods=periods,
        )
