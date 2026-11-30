"""Minimal Discord REST driver for the live integration tests (SPEC §12 "Integration").

The tester bot posts scripted messages and polls the REST API for Arbiter's reply. Bots can't
invoke slash commands, so everything is driven through @mentions and replies. Stdlib only
(urllib), synchronous: the tests are sequential by nature (cooldowns), so this keeps it simple.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

API = "https://discord.com/api/v10"
USER_AGENT = "DiscordBot (https://github.com/NexusBetweenVoids/discord-arbiter, 0.1)"

# Progress lines Arbiter shows before the final answer (bot.py / pipeline.py), plus the
# streaming cursor appended to partial answers.
_STATUS = re.compile(r"^(🔍|⚖️|🔎|📜)\s.*…$")
STREAM_CURSOR = " ▌"


def is_status(content: str) -> bool:
    c = content.strip()
    return bool(_STATUS.match(c)) or c.endswith(STREAM_CURSOR.strip())


class DiscordError(RuntimeError):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"Discord HTTP {status}: {body[:300]}")
        self.status = status


@dataclass
class Reply:
    """Arbiter's final reply to one of our messages."""

    id: int
    content: str
    edited: bool
    raw: dict[str, Any]
    seen_status: list[str] = field(default_factory=list)

    @property
    def lines(self) -> list[str]:
        return [ln for ln in self.content.split("\n") if ln.strip()]


class Driver:
    def __init__(self, token: str, bot_id: int, *, min_summon_gap: float = 21.0) -> None:
        self._token = token
        self.bot_id = bot_id
        self.min_summon_gap = min_summon_gap
        self._last_summon = 0.0
        self.summons = 0
        self.me: dict[str, Any] = {}

    # ------------------------------------------------------------------ HTTP
    def request(self, method: str, path: str, body: Any = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        for _ in range(6):
            req = urllib.request.Request(  # noqa: S310 - fixed https API base
                API + path,
                data=data,
                method=method,
                headers={
                    "Authorization": f"Bot {self._token}",
                    "User-Agent": USER_AGENT,
                    "Content-Type": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
                    raw = resp.read()
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as exc:
                text = exc.read().decode(errors="replace")
                if exc.code == 429:
                    try:
                        retry = float(json.loads(text).get("retry_after", 1.0))
                    except ValueError:
                        retry = 1.0
                    time.sleep(retry + 0.25)
                    continue
                raise DiscordError(exc.code, text) from None
        raise DiscordError(429, "rate limited too often")

    def whoami(self) -> dict[str, Any]:
        self.me = self.request("GET", "/users/@me")
        return self.me

    # ------------------------------------------------------------------ messages
    def mention(self) -> str:
        return f"<@{self.bot_id}>"

    def post(self, channel_id: int, content: str, *, reply_to: int | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"content": content, "allowed_mentions": {"parse": ["users"]}}
        if reply_to is not None:
            body["message_reference"] = {"message_id": str(reply_to), "fail_if_not_exists": False}
            # Explicitly no automatic reply-ping: the bot must not count it anyway (SPEC §3.2).
            body["allowed_mentions"]["replied_user"] = False
        return self.request("POST", f"/channels/{channel_id}/messages", body)

    def say(self, channel_id: int, *lines: str, gap: float = 0.6) -> list[dict[str, Any]]:
        out = []
        for ln in lines:
            out.append(self.post(channel_id, ln))
            time.sleep(gap)
        return out

    def edit(self, channel_id: int, message_id: int, content: str) -> dict[str, Any]:
        return self.request(
            "PATCH", f"/channels/{channel_id}/messages/{message_id}", {"content": content}
        )

    def delete(self, channel_id: int, message_id: int) -> None:
        self.request("DELETE", f"/channels/{channel_id}/messages/{message_id}")

    def get(self, channel_id: int, message_id: int) -> dict[str, Any]:
        return self.request("GET", f"/channels/{channel_id}/messages/{message_id}")

    def after(self, channel_id: int, after_id: int) -> list[dict[str, Any]]:
        return self.request("GET", f"/channels/{channel_id}/messages?after={after_id}&limit=50")

    def create_thread(self, channel_id: int, name: str) -> dict[str, Any]:
        """Public thread without a starter message (type 11)."""
        return self.request(
            "POST",
            f"/channels/{channel_id}/threads",
            {"name": name[:100], "type": 11, "auto_archive_duration": 60},
        )

    # ------------------------------------------------------------------ summons
    def pace(self) -> None:
        """Respect Arbiter's per-user cooldown instead of disabling it."""
        wait = self._last_summon + self.min_summon_gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)

    def summon(
        self,
        channel_id: int,
        text: str = "",
        *,
        reply_to: int | None = None,
        mention: bool = True,
        exempt: bool = False,
    ) -> dict[str, Any]:
        """Post a summon. ``exempt``: clarify reply / verdict follow-up (no cooldown)."""
        if not exempt:
            self.pace()
        content = f"{self.mention()} {text}".strip() if mention else text
        msg = self.post(channel_id, content, reply_to=reply_to)
        self.summons += 1
        # Exempt summons neither check nor reset Arbiter's cooldown (limits.py), so only
        # normal summons restart the pacing clock.
        if not exempt:
            self._last_summon = time.monotonic()
        return msg

    def _find_reply(self, channel_id: int, to_id: int) -> dict[str, Any] | None:
        for m in self.after(channel_id, to_id):
            ref = m.get("message_reference") or {}
            if int(m["author"]["id"]) == self.bot_id and ref.get("message_id") == str(to_id):
                return m
        return None

    def wait_reply(self, channel_id: int, to_id: int, timeout: float = 90.0) -> Reply:
        """Wait for Arbiter's reply to ``to_id`` and for its status line to be edited into the
        final answer (polls until the content is no longer a status/streaming line)."""
        deadline = time.monotonic() + timeout
        seen: list[str] = []
        msg = None
        while time.monotonic() < deadline:
            msg = self._find_reply(channel_id, to_id)
            if msg is not None:
                break
            time.sleep(1.0)
        if msg is None:
            raise TimeoutError(f"no Arbiter reply to {to_id} within {timeout:.0f}s")
        while True:
            content = msg.get("content", "")
            if not content:
                raise RuntimeError(
                    "Arbiter's reply has empty content: the tester bot needs the Message "
                    "Content intent"
                )
            if is_status(content):
                if not seen or seen[-1] != content:
                    seen.append(content)
            else:
                # Give a streaming edit a moment to settle, then re-read once.
                time.sleep(1.5)
                again = self.get(channel_id, int(msg["id"]))
                if again.get("content") == content:
                    return Reply(
                        int(msg["id"]), content, bool(msg.get("edited_timestamp")), msg, seen
                    )
                msg = again
                continue
            if time.monotonic() > deadline:
                raise TimeoutError(f"reply {msg['id']} stuck on status line: {content!r}")
            time.sleep(1.0)
            msg = self.get(channel_id, int(msg["id"]))

    def expect_silence(self, channel_id: int, to_id: int, wait: float = 20.0) -> None:
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            for m in self.after(channel_id, to_id):
                if int(m["author"]["id"]) == self.bot_id:
                    raise AssertionError(f"Arbiter responded unexpectedly: {m.get('content')!r}")
            time.sleep(2.0)


class BotDBUnreadable(RuntimeError):
    """The bot's database files can't be read by this process (they are mode 600, uid 10001)."""


UNREADABLE_HINT = (
    "cannot read {path}: {err}. Arbiter's database and its -wal/-shm are mode 600 owned by "
    "uid 10001; run the integration harness as that user (docker run --user 10001:10001, "
    "see README 'Integration tests')."
)


class BotDB:
    """Read-only view of Arbiter's SQLite DB: copies db + -wal + -shm from a read-only mount and
    opens the copy, so the live file is never opened (or locked) by the tests."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)

    def check_readable(self) -> None:
        """Raise :class:`BotDBUnreadable` (with what to do) unless every file can be read."""
        for suffix in ("", "-wal", "-shm"):
            src = self.data_dir / f"arbiter.sqlite3{suffix}"
            try:
                if src.exists():
                    with src.open("rb") as f:
                        f.read(1)
            except OSError as exc:
                raise BotDBUnreadable(UNREADABLE_HINT.format(path=src, err=exc)) from exc

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with tempfile.TemporaryDirectory() as tmp:
            for suffix in ("", "-wal", "-shm"):
                src = self.data_dir / f"arbiter.sqlite3{suffix}"
                if src.exists():
                    try:
                        shutil.copyfile(src, Path(tmp) / src.name)
                    except OSError as exc:
                        raise BotDBUnreadable(UNREADABLE_HINT.format(path=src, err=exc)) from exc
            conn = sqlite3.connect(Path(tmp) / "arbiter.sqlite3")
            try:
                conn.row_factory = sqlite3.Row
                return conn.execute(sql, params).fetchall()
            finally:
                conn.close()

    def wait_for(self, sql: str, params: tuple[Any, ...], pred, timeout: float = 20.0):
        deadline = time.monotonic() + timeout
        rows: list[sqlite3.Row] = []
        while time.monotonic() < deadline:
            rows = self.query(sql, params)
            if pred(rows):
                return rows
            time.sleep(1.0)
        return rows
