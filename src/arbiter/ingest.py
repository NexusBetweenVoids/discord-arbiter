"""Message ingestion: gateway events, thread auto-watch, gap-fill and history import (SPEC §3.1).

Discord objects are accessed duck-typed (attributes only) so tests can use simple fakes.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from arbiter.aliases import AliasStore, extract_candidates
from arbiter.db import Database, ImportJob, StoredMessage

log = logging.getLogger(__name__)

IMAGE_EXT = re.compile(r"\.(png|jpe?g|gif|webp|bmp|heic|avif)$", re.IGNORECASE)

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


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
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
    """Stores messages for watched channels; auto-watches threads under watched parents."""

    def __init__(
        self,
        db: Database,
        *,
        bot_user_id: int,
        trusted_bot_ids: Iterable[int] = (),
        aliases: AliasStore | None = None,
    ) -> None:
        self.db = db
        self.bot_user_id = bot_user_id
        self.trusted_bot_ids = frozenset(trusted_bot_ids)
        self.bot_role_ids: frozenset[int] = frozenset()
        self.aliases = aliases or AliasStore(db)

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

    async def watch_thread(self, thread: Any) -> None:
        parent_id = parent_id_of(thread)
        guild = getattr(thread, "guild", None)
        if parent_id is None or guild is None:
            return
        await self.db.watch_channel(
            thread.id,
            guild.id,
            kind="thread",
            name=getattr(thread, "name", "") or "",
            parent_id=parent_id,
            archived=bool(getattr(thread, "archived", False)),
        )

    async def on_message(self, msg: Any) -> StoredMessage | None:
        if not await self.channel_is_recorded(msg.channel):
            return None
        rec = to_record(
            msg,
            bot_user_id=self.bot_user_id,
            trusted_bot_ids=self.trusted_bot_ids,
            bot_role_ids=self.bot_role_ids,
        )
        if rec is None:
            return None
        await self.db.insert_message(rec)
        await self._learn(msg, rec)
        return rec

    async def _learn(self, msg: Any, rec: StoredMessage) -> None:
        """Members + passive alias heuristics (local only, no AI)."""
        author = msg.author
        await self.db.upsert_member(
            rec.guild_id, author.id, getattr(author, "name", ""), rec.author_name
        )
        if rec.reply_to_id is None or rec.is_summon:
            return
        target = await self.db.get_message(rec.channel_id, rec.reply_to_id)
        if target is None:
            return
        members = await self.db.get_members(rec.guild_id, [target.author_id, rec.author_id])
        known: dict[int, list[str]] = {uid: [u, d] for uid, (u, d) in members.items()}
        known.setdefault(target.author_id, []).append(target.author_name)
        ignored = await self.db.ignored_words(rec.guild_id)
        for cand in extract_candidates(
            text=msg.content or "",
            message_id=rec.id,
            author_id=rec.author_id,
            reply_to_author_id=target.author_id,
            known_names=known,
            ignored=ignored,
        ):
            await self.aliases.observe(rec.guild_id, cand)

    async def on_raw_edit(self, message_id: int, data: dict[str, Any]) -> bool:
        content = content_from_edit_payload(data)
        if content is None:
            return False
        if not content:
            return bool(await self.db.delete_messages([message_id]))
        return await self.db.update_message_content(message_id, content, time.time())

    async def on_raw_delete(self, message_ids: Iterable[int]) -> int:
        return await self.db.delete_messages(message_ids)

    async def store_many(self, msgs: Iterable[Any]) -> tuple[int, float | None, int | None]:
        """Store fetched history. Returns (inserted, oldest created_at, oldest id)."""
        recs = []
        oldest_at: float | None = None
        oldest_id: int | None = None
        for m in msgs:
            if oldest_id is None or m.id < oldest_id:
                oldest_id = m.id
                oldest_at = m.created_at.timestamp()
            r = to_record(
                m,
                bot_user_id=self.bot_user_id,
                trusted_bot_ids=self.trusted_bot_ids,
                bot_role_ids=self.bot_role_ids,
            )
            if r is not None:
                recs.append(r)
        n = await self.db.insert_messages(recs)
        seen: set[tuple[int, int]] = set()
        for r in recs:
            key = (r.guild_id, r.author_id)
            if key not in seen:
                seen.add(key)
                await self.db.upsert_member(r.guild_id, r.author_id, "", r.author_name)
        return n, oldest_at, oldest_id


# ---------------------------------------------------------------------------
# History import (newest-first, resumable) and gap-fill
# ---------------------------------------------------------------------------
class RateLimitedError(Exception):
    def __init__(self, retry_after: float) -> None:
        super().__init__(f"rate limited for {retry_after}s")
        self.retry_after = retry_after


# fetch_page(channel_id, before_id, limit) -> messages newest-first
FetchPage = Callable[[int, int | None, int], Awaitable[Sequence[Any]]]
# fetch_after(channel_id, after_id) -> async iterator oldest-first
FetchAfter = Callable[[int, int], AsyncIterator[Any]]


class ImportListener(Protocol):
    async def job_finished(self, job: ImportJob) -> None: ...


@dataclass(slots=True)
class ImportConfig:
    page_size: int = 100
    page_delay: float = 0.3
    pages_per_turn: int = 5
    max_retries: int = 5


class HistoryImporter:
    """Round-robins over unfinished import jobs a few pages at a time, so every channel and
    thread gets its recent history first. Checkpoints after every page."""

    def __init__(
        self,
        db: Database,
        ingestor: Ingestor,
        fetch_page: FetchPage,
        *,
        cfg: ImportConfig | None = None,
        on_finished: Callable[[ImportJob], Awaitable[None]] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.db = db
        self.ingestor = ingestor
        self.fetch_page = fetch_page
        self.cfg = cfg or ImportConfig()
        self.on_finished = on_finished
        self.sleep = sleep
        self._wake = asyncio.Event()
        self._skip: set[int] = set()

    def wake(self) -> None:
        self._wake.set()

    async def import_page(self, job: ImportJob) -> bool:
        """Import one page for a job. Returns True when the job is finished."""
        attempts = 0
        while True:
            try:
                page = await self.fetch_page(job.channel_id, job.before_id, self.cfg.page_size)
                break
            except RateLimitedError as exc:
                attempts += 1
                if attempts > self.cfg.max_retries:
                    raise
                log.info("import rate limited; sleeping %.1fs", exc.retry_after)
                await self.sleep(exc.retry_after)
        if not page:
            await self.db.finish_import(job.channel_id)
            return True
        _, oldest_at, oldest_id = await self.ingestor.store_many(page)
        added = len(page)
        assert oldest_id is not None  # noqa: S101
        await self.db.checkpoint_import(job.channel_id, oldest_id, added, oldest_at)
        job.before_id = oldest_id
        job.imported += added
        if oldest_at is not None and (job.oldest_at is None or oldest_at < job.oldest_at):
            job.oldest_at = oldest_at
        reached_stop = (
            job.stop_before is not None and oldest_at is not None and oldest_at < job.stop_before
        )
        if len(page) < self.cfg.page_size or reached_stop:
            await self.db.finish_import(job.channel_id)
            return True
        return False

    async def run_once(self) -> int:
        """One round-robin pass over unfinished jobs. Returns number of jobs still pending."""
        jobs = await self.db.list_import_jobs(unfinished=True)
        pending = 0
        for job in jobs:
            if job.channel_id in self._skip:
                continue
            if not await self.db.is_watched(job.channel_id):
                continue
            done = False
            for _ in range(self.cfg.pages_per_turn):
                try:
                    done = await self.import_page(job)
                except PermissionError:
                    log.warning("no access to history of channel %s; skipping", job.channel_id)
                    self._skip.add(job.channel_id)
                    done = False
                    break
                if done:
                    break
                await self.sleep(self.cfg.page_delay)
            if done:
                finished = await self.db.get_import_job(job.channel_id)
                if finished is not None and self.on_finished is not None:
                    try:
                        await self.on_finished(finished)
                    except Exception:
                        log.exception("import completion hook failed")
            elif job.channel_id not in self._skip:
                pending += 1
        return pending

    async def run_forever(self) -> None:
        while True:
            try:
                pending = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("history import pass failed")
                pending = 0
                await self.sleep(30)
            if pending == 0:
                self._wake.clear()
                await self._wake.wait()


async def gap_fill(
    db: Database, ingestor: Ingestor, channel_id: int, fetch_after: FetchAfter, batch: int = 100
) -> int:
    """Fetch messages newer than the newest stored one (oldest-first) after a restart."""
    newest = await db.newest_message_id(channel_id)
    if newest is None:
        return 0
    total = 0
    buf: list[Any] = []
    async for m in fetch_after(channel_id, newest):
        buf.append(m)
        if len(buf) >= batch:
            total += (await ingestor.store_many(buf))[0]
            buf = []
    if buf:
        total += (await ingestor.store_many(buf))[0]
    return total


async def root_import_finished(db: Database, root_id: int) -> tuple[bool, int, float | None]:
    """Whether all jobs of a /watch (channel + its threads) are done; total count & oldest."""
    jobs = [j for j in await db.list_import_jobs() if j.root_id == root_id]
    if not jobs:
        return False, 0, None
    done = all(j.status == "done" for j in jobs)
    total = sum(j.imported for j in jobs)
    oldest = min((j.oldest_at for j in jobs if j.oldest_at is not None), default=None)
    return done, total, oldest
