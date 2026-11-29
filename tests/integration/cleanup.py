"""Clean up after the live integration tests (SPEC §12 "Integration").

Runs automatically at the end of a pytest integration session (``conftest.py``) and standalone:

    python -m tests.integration.cleanup [--dry-run] [--all]

Scope is hard-limited to the two test channels below and threads under them; any other
channel id is refused. Default: delete the threads the tester bot created (name prefix
``arbiter-it``, active and archived) and every message in the two channels posted by the tester
bot or by Arbiter. ``--all``: delete every message in the two channels. Arbiter's watch notice is
always kept so the channels stay visibly "watched". Arbiter mirrors deletes, so these messages
also leave its database (intended).

Needs Manage Messages and Manage Threads in the two channels; if either is missing, cleanup is
skipped with a one-line message. Logs counts only, never message content.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from tests.integration.driver import DiscordError, Driver

# Hard allowlist: the only channels this module may ever touch.
ALLOWED_CHANNELS: frozenset[int] = frozenset({1576609962581299230, 1576610059553734796})
ARBITER_ID = 1576569224623562932
THREAD_PREFIX = "arbiter-it"
# Start of Arbiter's /watch notice (arbiter.commands.WATCH_NOTICE).
WATCH_NOTICE_PREFIX = "👁️ Arbiter is now logging this channel"

DISCORD_EPOCH_MS = 1420070400000
BULK_MAX_AGE_S = 14 * 86400 - 3600  # Discord's bulk-delete limit is 14 days; keep a margin
BULK_CHUNK = 100

ADMINISTRATOR = 1 << 3
MANAGE_MESSAGES = 1 << 13
MANAGE_THREADS = 1 << 34
REQUIRED_PERMISSIONS = {"Manage Messages": MANAGE_MESSAGES, "Manage Threads": MANAGE_THREADS}


class NotAllowedError(RuntimeError):
    pass


def guard(channel_id: int | str, *, parent_id: int | str | None = None) -> int:
    """Refuse any channel that is not an allowlisted test channel (or a thread under one)."""
    cid = int(channel_id)
    if cid in ALLOWED_CHANNELS:
        return cid
    if parent_id is not None and int(parent_id) in ALLOWED_CHANNELS:
        return cid
    raise NotAllowedError(f"refusing to touch channel {cid}: not an allowlisted test channel")


# --------------------------------------------------------------------------- pure selection
def snowflake_time(snowflake: int | str) -> float:
    return ((int(snowflake) >> 22) + DISCORD_EPOCH_MS) / 1000


def is_watch_notice(msg: Mapping[str, Any]) -> bool:
    return str(msg.get("content") or "").startswith(WATCH_NOTICE_PREFIX)


def select_messages(
    messages: Iterable[Mapping[str, Any]], *, me_id: int, delete_all: bool
) -> list[int]:
    """Ids of channel messages to delete. Default: the tester bot's and Arbiter's messages.
    ``delete_all``: every message. Arbiter's watch notice is always kept."""
    out: list[int] = []
    for m in messages:
        if is_watch_notice(m):
            continue
        author = int((m.get("author") or {}).get("id", 0))
        if delete_all or author in (me_id, ARBITER_ID):
            out.append(int(m["id"]))
    return out


def select_threads(threads: Iterable[Mapping[str, Any]], *, me_id: int) -> list[int]:
    """Threads under the test channels that the tester bot created for the scenarios."""
    out: list[int] = []
    for t in threads:
        parent = t.get("parent_id")
        if parent is None or int(parent) not in ALLOWED_CHANNELS:
            continue
        if int(t.get("owner_id") or 0) != me_id:
            continue
        if not str(t.get("name") or "").startswith(THREAD_PREFIX):
            continue
        tid = int(t["id"])
        if tid not in out:
            out.append(tid)
    return out


def split_by_age(ids: Iterable[int], now: float) -> tuple[list[int], list[int]]:
    """(bulk-deletable: younger than 14 days, single-delete: older)."""
    bulk, single = [], []
    for i in ids:
        (bulk if now - snowflake_time(i) < BULK_MAX_AGE_S else single).append(i)
    return bulk, single


def chunks(ids: Sequence[int], size: int = BULK_CHUNK) -> Iterator[list[int]]:
    for i in range(0, len(ids), size):
        yield list(ids[i : i + size])


def compute_permissions(
    *,
    guild_id: int,
    owner_id: int,
    member_id: int,
    member_roles: Iterable[int | str],
    roles: Iterable[Mapping[str, Any]],
    overwrites: Iterable[Mapping[str, Any]],
) -> int:
    """Discord's computed channel permissions for a member (base + channel overwrites)."""
    if member_id == owner_id:
        return ~0
    role_perms = {int(r["id"]): int(r.get("permissions") or 0) for r in roles}
    mine = {int(r) for r in member_roles}
    perms = role_perms.get(guild_id, 0)  # @everyone role id == guild id
    for rid in mine:
        perms |= role_perms.get(rid, 0)
    if perms & ADMINISTRATOR:
        return ~0
    ow = {int(o["id"]): o for o in overwrites}

    def apply(o: Mapping[str, Any] | None) -> None:
        nonlocal perms
        if o is not None:
            perms &= ~int(o.get("deny") or 0)
            perms |= int(o.get("allow") or 0)

    apply(ow.get(guild_id))
    allow = deny = 0
    for rid in mine:
        o = ow.get(rid)
        if o is not None and int(o.get("type", 0)) == 0:
            allow |= int(o.get("allow") or 0)
            deny |= int(o.get("deny") or 0)
    perms = (perms & ~deny) | allow
    member_ow = ow.get(member_id)
    if member_ow is not None and int(member_ow.get("type", 1)) == 1:
        apply(member_ow)
    return perms


def missing_permissions(perms: int) -> list[str]:
    return [name for name, bit in REQUIRED_PERMISSIONS.items() if not perms & bit]


# --------------------------------------------------------------------------- Discord I/O
@dataclass
class Stats:
    threads: int = 0
    messages: int = 0
    failed: int = 0
    skipped_channels: list[int] = field(default_factory=list)

    def line(self, dry_run: bool) -> str:
        verb = "would delete" if dry_run else "deleted"
        out = f"cleanup: {verb} {self.threads} threads and {self.messages} messages"
        if self.failed:
            out += f", {self.failed} failed"
        return out


class Cleaner:
    def __init__(self, drv: Driver, *, dry_run: bool = False, delete_all: bool = False) -> None:
        self.drv = drv
        self.dry_run = dry_run
        self.delete_all = delete_all
        self.me_id = int((drv.me or drv.whoami())["id"])
        self.stats = Stats()

    def channel_permissions(self, channel: Mapping[str, Any]) -> int:
        gid = int(channel["guild_id"])
        guild = self.drv.request("GET", f"/guilds/{gid}")
        member = self.drv.request("GET", f"/guilds/{gid}/members/{self.me_id}")
        return compute_permissions(
            guild_id=gid,
            owner_id=int(guild.get("owner_id") or 0),
            member_id=self.me_id,
            member_roles=member.get("roles") or [],
            roles=guild.get("roles") or self.drv.request("GET", f"/guilds/{gid}/roles"),
            overwrites=channel.get("permission_overwrites") or [],
        )

    def check(self, channel_ids: Iterable[int]) -> list[dict[str, Any]]:
        """Fetch the channels and check permissions; returns those that can be cleaned."""
        ok = []
        for cid in channel_ids:
            guard(cid)
            ch = self.drv.request("GET", f"/channels/{cid}")
            missing = missing_permissions(self.channel_permissions(ch))
            if missing:
                print(
                    f"cleanup: skipped channel {cid}: tester bot lacks "
                    + " and ".join(missing)
                    + " there"
                )
                self.stats.skipped_channels.append(cid)
                continue
            ok.append(ch)
        return ok

    # ---------------------------------------------------------------- listing
    def list_threads(self, channels: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        gids = {int(c["guild_id"]) for c in channels}
        cids = {int(c["id"]) for c in channels}
        for gid in gids:
            active = self.drv.request("GET", f"/guilds/{gid}/threads/active") or {}
            out += [t for t in active.get("threads", []) if int(t.get("parent_id") or 0) in cids]
        for cid in cids:
            guard(cid)
            before: str | None = None
            while True:
                q = "?limit=100" + (f"&before={before}" if before else "")
                page = self.drv.request("GET", f"/channels/{cid}/threads/archived/public{q}")
                threads = (page or {}).get("threads", [])
                out += threads
                if not (page or {}).get("has_more") or not threads:
                    break
                before = threads[-1]["thread_metadata"]["archive_timestamp"]
        return out

    def list_messages(self, cid: int) -> Iterator[dict[str, Any]]:
        guard(cid)
        before: str | None = None
        while True:
            q = "?limit=100" + (f"&before={before}" if before else "")
            page = self.drv.request("GET", f"/channels/{cid}/messages{q}") or []
            yield from page
            if len(page) < 100:
                return
            before = page[-1]["id"]

    # ---------------------------------------------------------------- deleting
    def delete_thread(self, thread: Mapping[str, Any]) -> None:
        tid = guard(thread["id"], parent_id=thread.get("parent_id"))
        if not self.dry_run:
            try:
                self.drv.request("DELETE", f"/channels/{tid}")
            except DiscordError:
                self.stats.failed += 1
                return
        self.stats.threads += 1

    def delete_messages(self, cid: int, ids: Sequence[int]) -> None:
        guard(cid)
        if self.dry_run:
            self.stats.messages += len(ids)
            return
        bulk, single = split_by_age(ids, time.time())
        for chunk in chunks(bulk):
            if len(chunk) == 1:
                single.append(chunk[0])
                continue
            try:
                self.drv.request(
                    "POST",
                    f"/channels/{cid}/messages/bulk-delete",
                    {"messages": [str(i) for i in chunk]},
                )
                self.stats.messages += len(chunk)
            except DiscordError:
                single.extend(chunk)  # e.g. an undeletable system message in the chunk
        for mid in single:
            try:
                self.drv.request("DELETE", f"/channels/{cid}/messages/{mid}")
                self.stats.messages += 1
            except DiscordError as exc:
                if exc.status != 404:
                    self.stats.failed += 1
            time.sleep(0.25)  # stay well under the per-route limit; 429s are retried anyway

    def run(self, channel_ids: Iterable[int] = ALLOWED_CHANNELS) -> Stats:
        channels = self.check(sorted(channel_ids))
        if channels:
            threads = self.list_threads(channels)
            wanted = set(select_threads(threads, me_id=self.me_id))
            for t in {int(t["id"]): t for t in threads if int(t["id"]) in wanted}.values():
                self.delete_thread(t)
            for ch in channels:
                cid = int(ch["id"])
                ids = select_messages(
                    self.list_messages(cid), me_id=self.me_id, delete_all=self.delete_all
                )
                self.delete_messages(cid, ids)
        print(self.stats.line(self.dry_run))
        return self.stats


def run_cleanup(
    token: str, *, dry_run: bool = False, delete_all: bool = False, bot_id: int = ARBITER_ID
) -> Stats | None:
    """Entry point shared by the CLI and the pytest finalizer. Never raises on Discord errors."""
    try:
        return Cleaner(Driver(token, bot_id), dry_run=dry_run, delete_all=delete_all).run()
    except DiscordError as exc:
        print(f"cleanup: skipped, Discord API error {exc.status}")
        return None


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="only count what would be deleted")
    ap.add_argument(
        "--all",
        action="store_true",
        dest="delete_all",
        help="delete every message in the two test channels (watch notice kept)",
    )
    args = ap.parse_args(argv)
    token = os.environ.get("ARBITER_TEST_TOKEN")
    if not token:
        print("cleanup: set ARBITER_TEST_TOKEN (the tester bot token)", file=sys.stderr)
        return 2
    stats = run_cleanup(token, dry_run=args.dry_run, delete_all=args.delete_all)
    return 0 if stats is not None and not stats.failed else 1


if __name__ == "__main__":
    sys.exit(main())
