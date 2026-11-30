"""Message ingestion: gateway events, thread auto-watch, gap-fill and history import (SPEC §3.1).

Discord objects are accessed duck-typed (attributes only) so tests can use simple fakes.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, cast

from arbiter.aliases import AliasStore, extract_candidates, has_vocative, mentioned_user_ids
from arbiter.db import Database, ImportJob, StoredMessage

log = logging.getLogger(__name__)

IMAGE_EXT = re.compile(r"\.(png|jpe?g|gif|webp|bmp|heic|avif)$", re.IGNORECASE)


class ChannelGoneError(PermissionError):
    """The channel/thread no longer exists on Discord (404 / Unknown Channel). A subclass of
    PermissionError so callers that only care about "can't read it" keep working."""


# Alias heuristic: who else is "active" in the conversation around a message.
ACTIVE_WINDOW_SECONDS = 1800
ACTIVE_MESSAGES = 30

# Ids deleted on Discord are remembered for a while: a history page (import / gap-fill) fetched
# before the delete event but stored after it must not bring the message back.
DELETED_MEMORY = 20_000

# Discord message types that carry user content (default, reply, thread starter, slash).
_CONTENT_TYPES = {0, 19, 20, 21, 23}


def explicit_mention(content: str, bot_user_id: int, bot_role_ids: Iterable[int] = ()) -> bool:
    """True if the raw text contains an explicit @mention of the bot (not just reply-ping)."""
    if re.search(rf"<@!?{bot_user_id}>", content):
        return True
    return any(f"<@&{rid}>" in content for rid in bot_role_ids)


def strip_bot_mentions(content: str, bot_user_id: int, bot_role_ids: Iterable[int] = ()) -> str:
    out = re.sub(rf"<@!?{bot_user_id}>", " ", content)
    for rid in bot_role_ids:
        out = out.replace(f"<@&{rid}>", " ")
    return re.sub(r"\s+", " ", out).strip()


def render_content(
    content: str,
    attachments: Sequence[Any] = (),
    stickers: Sequence[Any] = (),
    embeds: Sequence[Any] = (),
) -> str:
    """Raw text + placeholders for attachments/images/stickers/embeds (SPEC §3.6)."""
    parts = [content.strip()] if content and content.strip() else []
    for a in attachments:
        name = _get(a, "filename", "") or ""
        ctype = _get(a, "content_type", "") or ""
        is_img = ctype.startswith("image/") or bool(IMAGE_EXT.search(name))
        parts.append("[image]" if is_img else "[attachment]")
    if stickers:
        parts.append("[sticker]")
    if embeds and not parts:
        parts.append("[embed]")
    return " ".join(parts)


def _no_roles(_guild_id: int) -> Iterable[int]:
    return ()


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return cast("dict[str, Any]", obj).get(key, default)
    return getattr(obj, key, default)


def _channel_and_guild(msg: Any) -> tuple[int, int | None]:
    ch = msg.channel
    guild = getattr(msg, "guild", None) or getattr(ch, "guild", None)
    return ch.id, (guild.id if guild is not None else None)


def to_record(
    msg: Any,
    *,
    bot_user_id: int,
    trusted_bot_ids: Iterable[int] = (),
    bot_role_ids: Iterable[int] = (),
) -> StoredMessage | None:
    """Convert a discord.Message (or fake) to a storable record; None if it must be skipped
    (own messages, other bots, DMs, system messages)."""
    author = msg.author
    if author.id == bot_user_id:
        return None
    if getattr(author, "bot", False) and author.id not in set(trusted_bot_ids):
        return None
    channel_id, guild_id = _channel_and_guild(msg)
    if guild_id is None:
        return None
    mtype = getattr(getattr(msg, "type", None), "value", 0)
    if mtype not in _CONTENT_TYPES:
        return None
    content = render_content(
        msg.content or "",
        getattr(msg, "attachments", ()) or (),
        getattr(msg, "stickers", ()) or (),
        getattr(msg, "embeds", ()) or (),
    )
    if not content:
        return None
    ref = getattr(msg, "reference", None)
    reply_to = getattr(ref, "message_id", None) if ref is not None else None
    edited = getattr(msg, "edited_at", None)
    return StoredMessage(
        id=msg.id,
        channel_id=channel_id,
        guild_id=guild_id,
        author_id=author.id,
        author_name=getattr(author, "display_name", None) or getattr(author, "name", "unknown"),
        content=content,
        created_at=msg.created_at.timestamp(),
        reply_to_id=reply_to,
        is_summon=explicit_mention(msg.content or "", bot_user_id, bot_role_ids),
        edited_at=edited.timestamp() if edited else None,
    )


def content_from_edit_payload(data: dict[str, Any]) -> str | None:
    """New rendered content from a raw MESSAGE_UPDATE payload, or None if content unchanged."""
    if "content" not in data:
        return None
    return render_content(
        data.get("content") or "",
        data.get("attachments") or (),
        data.get("sticker_items") or (),
        data.get("embeds") or (),
    )


def parent_id_of(channel: Any) -> int | None:
    """Parent channel id for a thread / forum post, else None."""
    return getattr(channel, "parent_id", None) if is_thread(channel) else None


def is_thread(channel: Any) -> bool:
    return hasattr(channel, "parent_id") and hasattr(channel, "archived")


class Ingestor:
    """Stores messages for watched channels; auto-watches threads under watched parents.

    ``synced`` holds channel ids whose history is known to be continuous since the current
    gateway session started (gap-filled or newly watched). Only for those do live messages
    advance the gap-fill high-water mark — otherwise a live message arriving before a
    channel's startup gap-fill would hide the messages missed while offline.
    """

    def __init__(
        self,
        db: Database,
        *,
        bot_user_id: int,
        trusted_bot_ids: Iterable[int] = (),
        aliases: AliasStore | None = None,
        role_ids_for: Callable[[int], Iterable[int]] | None = None,
        on_thread_watched: Callable[[Any], Awaitable[None]] | None = None,
    ) -> None:
        self.db = db
        self.bot_user_id = bot_user_id
        self.trusted_bot_ids = frozenset(trusted_bot_ids)
        self.role_ids_for: Callable[[int], Iterable[int]] = role_ids_for or _no_roles
        self.on_thread_watched = on_thread_watched
        self.aliases = aliases or AliasStore(db)
        self.synced: set[int] = set()
        self._deleted: OrderedDict[int, None] = OrderedDict()

    def _remember_deleted(self, ids: Iterable[int]) -> None:
        for i in ids:
            self._deleted[i] = None
            self._deleted.move_to_end(i)
        while len(self._deleted) > DELETED_MEMORY:
            self._deleted.popitem(last=False)

    def _record(self, msg: Any) -> StoredMessage | None:
        guild = getattr(msg, "guild", None) or getattr(msg.channel, "guild", None)
        roles = self.role_ids_for(guild.id) if guild is not None else ()
        return to_record(
            msg,
            bot_user_id=self.bot_user_id,
            trusted_bot_ids=self.trusted_bot_ids,
            bot_role_ids=roles,
        )

    async def channel_is_recorded(self, channel: Any) -> bool:
        """Watched directly, or a thread whose parent is watched (auto-watched on first sight)."""
        w = await self.db.get_watched(channel.id)
        if w is not None:
            return w.active
        parent_id = parent_id_of(channel)
        if parent_id is not None and await self.db.is_watched(parent_id):
            await self.watch_thread(channel)
            return True
        return False

    async def watch_thread(self, thread: Any) -> bool:
        """Watch a thread under a watched parent. Returns True if it was newly watched."""
        parent_id = parent_id_of(thread)
        guild = getattr(thread, "guild", None)
        if parent_id is None or guild is None:
            return False
        newly = await self.db.watch_channel(
            thread.id,
            guild.id,
            kind="thread",
            name=getattr(thread, "name", "") or "",
            parent_id=parent_id,
            archived=bool(getattr(thread, "archived", False)),
        )
        if newly:
            self.synced.add(thread.id)
            if self.on_thread_watched is not None:
                await self.on_thread_watched(thread)
        return newly

    async def on_message(self, msg: Any, *, recorded: bool | None = None) -> StoredMessage | None:
        """Store a live message. ``recorded``: the caller already ran channel_is_recorded."""
        if recorded is None:
            recorded = await self.channel_is_recorded(msg.channel)
        if not recorded:
            return None
        rec = self._record(msg)
        if rec is None:
            return None
        await self.db.insert_message(rec)
        if rec.channel_id in self.synced:
            await self.db.advance_high_water(rec.channel_id, rec.id)
        await self._learn(msg, rec)
        return rec

    async def _learn(self, msg: Any, rec: StoredMessage) -> None:
        """Members + passive alias heuristics (local only, no AI)."""
        author = msg.author
        await self.db.upsert_member(
            rec.guild_id, author.id, getattr(author, "name", ""), rec.author_name
        )
        text = msg.content or ""
        if rec.is_summon or not has_vocative(text):
            return
        target: StoredMessage | None = None
        mentioned: list[int] = []
        active: list[int] = []
        if rec.reply_to_id is not None:
            target = await self.db.get_message(rec.channel_id, rec.reply_to_id)
            if target is None:
                return
        else:
            mentioned = [u for u in mentioned_user_ids(text) if u != self.bot_user_id]
            if not mentioned:
                recent = await self.db.get_window(
                    rec.channel_id, rec.created_at - ACTIVE_WINDOW_SECONDS, limit=ACTIVE_MESSAGES
                )
                active = list(dict.fromkeys(m.author_id for m in recent))
        ids = {rec.author_id, *mentioned, *active}
        if target is not None:
            ids.add(target.author_id)
        members = await self.db.get_members(rec.guild_id, ids)
        known: dict[int, list[str]] = {uid: [u, d] for uid, (u, d) in members.items()}
        if target is not None:
            known.setdefault(target.author_id, []).append(target.author_name)
        ignored = await self.db.ignored_words(rec.guild_id)
        for cand in extract_candidates(
            text=text,
            message_id=rec.id,
            author_id=rec.author_id,
            reply_to_author_id=target.author_id if target is not None else None,
            known_names=known,
            ignored=ignored,
            mentioned_ids=mentioned,
            active_others=active,
        ):
            await self.aliases.observe(rec.guild_id, cand)

    async def on_raw_edit(self, message_id: int, data: dict[str, Any]) -> bool:
        content = content_from_edit_payload(data)
        if content is None:
            return False
        if not content:
            self._remember_deleted([message_id])
            return bool(await self.db.delete_messages([message_id]))
        return await self.db.update_message_content(message_id, content, time.time())

    async def on_raw_delete(self, message_ids: Iterable[int]) -> int:
        ids = list(message_ids)
        self._remember_deleted(ids)
        return await self.db.delete_messages(ids)

    async def store_many(self, msgs: Iterable[Any]) -> StoreResult:
        """Store fetched history (skipping bots/system messages)."""
        recs: list[StoredMessage] = []
        oldest_at: float | None = None
        oldest_id: int | None = None
        newest_id: int | None = None
        for m in msgs:
            if oldest_id is None or m.id < oldest_id:
                oldest_id = m.id
                oldest_at = m.created_at.timestamp()
            if newest_id is None or m.id > newest_id:
                newest_id = m.id
            r = self._record(m)
            if r is not None and r.id not in self._deleted:
                recs.append(r)
        n = await self.db.insert_messages(recs)
        seen: set[tuple[int, int]] = set()
        for r in recs:
            key = (r.guild_id, r.author_id)
            if key not in seen:
                seen.add(key)
                await self.db.upsert_member(r.guild_id, r.author_id, "", r.author_name)
        return StoreResult(n, oldest_at, oldest_id, newest_id)


@dataclass(frozen=True, slots=True)
class StoreResult:
    inserted: int
    oldest_at: float | None
    oldest_id: int | None
    newest_id: int | None


# ---------------------------------------------------------------------------
# History import (newest-first, resumable) and gap-fill
#
# discord.py already waits out 429s internally, so we only pace requests and back off per job
# on errors; one failing channel never blocks the others.
# ---------------------------------------------------------------------------

# fetch_page(channel_id, before_id, limit) -> messages newest-first
FetchPage = Callable[[int, int | None, int], Awaitable[Sequence[Any]]]
# fetch_after(channel_id, after_id) -> async iterator oldest-first
FetchAfter = Callable[[int, int], AsyncIterator[Any]]


@dataclass(slots=True)
class ImportConfig:
    page_size: int = 100
    # discord.py already paces requests by the rate-limit headers; this is only a courtesy gap.
    page_delay: float = 0.05
    pages_per_turn: int = 5
    base_backoff: float = 30.0
    max_backoff: float = 3600.0
    idle_wait: float = 300.0


def import_backoff(failures: int, cfg: ImportConfig) -> float:
    return min(cfg.max_backoff, cfg.base_backoff * 2 ** max(0, failures - 1))


class HistoryImporter:
    """Round-robins over unfinished import jobs a few pages at a time, so every channel and
    thread gets its recent history first. Checkpoints after every page. A job that raises is
    retried with exponential backoff (persisted); a job without access is marked skipped."""

    def __init__(
        self,
        db: Database,
        ingestor: Ingestor,
        fetch_page: FetchPage,
        *,
        cfg: ImportConfig | None = None,
        on_finished: Callable[[ImportJob], Awaitable[None]] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.time,
        guild_allowed: Callable[[int], bool] | None = None,
    ) -> None:
        self.db = db
        self.ingestor = ingestor
        self.fetch_page = fetch_page
        # ALLOWED_GUILD_IDS: jobs of other guilds wait (kept, not run).
        self.guild_allowed = guild_allowed
        self.cfg = cfg or ImportConfig()
        self.on_finished = on_finished
        self.sleep = sleep
        self.clock = clock
        self._wake = asyncio.Event()
        self.next_attempt_at: float | None = None

    def wake(self) -> None:
        self._wake.set()

    async def import_page(self, job: ImportJob) -> bool:
        """Import one page for a job. Returns True when the job is finished."""
        page = await self.fetch_page(job.channel_id, job.before_id, self.cfg.page_size)
        if not page:
            await self.db.finish_import(job.channel_id)
            return True
        res = await self.ingestor.store_many(page)
        if job.before_id is None and res.newest_id is not None:
            # First page: everything up to here is known; gap-fill continues from it.
            await self.db.advance_high_water(job.channel_id, res.newest_id)
        assert res.oldest_id is not None  # noqa: S101
        await self.db.checkpoint_import(job.channel_id, res.oldest_id, res.inserted, res.oldest_at)
        job.before_id = res.oldest_id
        job.imported += res.inserted
        if res.oldest_at is not None and (job.oldest_at is None or res.oldest_at < job.oldest_at):
            job.oldest_at = res.oldest_at
        reached_stop = (
            job.stop_before is not None
            and res.oldest_at is not None
            and res.oldest_at < job.stop_before
        )
        if len(page) < self.cfg.page_size or reached_stop:
            await self.db.finish_import(job.channel_id)
            return True
        return False

    async def _run_job(self, job: ImportJob) -> bool | None:
        """Run a few pages. True = finished, False = more to do, None = failed (backing off)."""
        try:
            for _ in range(self.cfg.pages_per_turn):
                if await self.import_page(job):
                    return True
                await self.sleep(self.cfg.page_delay)
        except PermissionError:
            log.warning("no access to history of channel %s; skipping it", job.channel_id)
            await self.db.finish_import(job.channel_id, status="skipped")
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - one broken channel must not stop the others
            nxt = self.clock() + import_backoff(job.failures + 1, self.cfg)
            failures = await self.db.import_failed(job.channel_id, nxt)
            log.warning(
                "import of channel %s failed (%s, attempt %d); retrying later",
                job.channel_id,
                type(exc).__name__,
                failures,
            )
            return None
        if job.failures or job.next_attempt_at:
            await self.db.import_succeeded(job.channel_id)
        return False

    async def run_once(self) -> int:
        """One round-robin pass. Returns the number of jobs runnable right away; jobs waiting
        on backoff are reflected in ``next_attempt_at``."""
        now = self.clock()
        runnable = 0
        self.next_attempt_at = None
        for job in await self.db.list_import_jobs(unfinished=True):
            if not await self.db.is_watched(job.channel_id):
                continue
            if self.guild_allowed is not None and not self.guild_allowed(job.guild_id):
                continue
            if job.next_attempt_at is not None and job.next_attempt_at > now:
                self._note_next(job.next_attempt_at)
                continue
            result = await self._run_job(job)
            if result is True:
                finished = await self.db.get_import_job(job.channel_id)
                if finished is not None and self.on_finished is not None:
                    try:
                        await self.on_finished(finished)
                    except Exception:
                        log.exception("import completion hook failed")
            elif result is False:
                runnable += 1
            else:
                updated = await self.db.get_import_job(job.channel_id)
                if updated is not None and updated.next_attempt_at is not None:
                    self._note_next(updated.next_attempt_at)
        return runnable

    def _note_next(self, ts: float) -> None:
        if self.next_attempt_at is None or ts < self.next_attempt_at:
            self.next_attempt_at = ts

    async def run_forever(self) -> None:
        while True:
            # Clear *before* the pass: a wake() during the pass is kept and triggers another.
            self._wake.clear()
            try:
                runnable = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("history import pass failed")
                runnable = 0
            if runnable:
                continue
            timeout = self.cfg.idle_wait
            if self.next_attempt_at is not None:
                timeout = max(0.0, min(timeout, self.next_attempt_at - self.clock()))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout)


async def gap_fill(
    db: Database,
    ingestor: Ingestor,
    channel_id: int,
    fetch_after: FetchAfter,
    batch: int = 100,
    *,
    last_message_id: int | None = None,
) -> int:
    """Fetch messages newer than the channel's high-water mark (oldest-first) and advance it.

    The high-water mark only moves via import/gap-fill (or live messages once the channel is
    in sync), so live traffic received before this runs can't hide missed messages.
    ``last_message_id`` (the gateway's newest id for the channel, if known) lets an idle
    channel be skipped without any REST call."""
    high_water = await db.get_high_water(channel_id)
    if high_water is None:
        return 0
    if last_message_id is not None and last_message_id <= high_water:
        return 0  # nothing newer exists
    total = 0
    buf: list[Any] = []

    async def flush() -> None:
        nonlocal total, buf
        res = await ingestor.store_many(buf)
        total += res.inserted
        if res.newest_id is not None:
            await db.advance_high_water(channel_id, res.newest_id)
        buf = []

    async for m in fetch_after(channel_id, high_water):
        buf.append(m)
        if len(buf) >= batch:
            await flush()
    if buf:
        await flush()
    return total


async def root_import_finished(db: Database, root_id: int) -> tuple[bool, int, float | None]:
    """Whether all jobs of a /watch (channel + its threads) are finished (done or skipped for
    lack of access); total stored count & oldest timestamp."""
    jobs = await db.list_import_jobs(root_id=root_id)
    if not jobs:
        return False, 0, None
    done = all(j.finished for j in jobs)
    total = sum(j.imported for j in jobs)
    oldest = min((j.oldest_at for j in jobs if j.oldest_at is not None), default=None)
    return done, total, oldest
