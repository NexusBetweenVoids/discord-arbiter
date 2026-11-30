from __future__ import annotations

import itertools
import os
import socket
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import HealthCheck, settings

from arbiter.db import Database, StoredMessage

# Hypothesis: a quick default for every run; HYPOTHESIS_PROFILE=thorough for a deep local sweep.
settings.register_profile("default", max_examples=200, deadline=None)
settings.register_profile(
    "thorough",
    max_examples=5000,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "default"))

# ---------------------------------------------------------------------------
# No network in unit tests: only loopback (the fake OpenAI server) and unix sockets.
# ---------------------------------------------------------------------------
_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "0.0.0.0", "", None}  # noqa: S104
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_getaddrinfo = socket.getaddrinfo


class NetworkBlocked(RuntimeError):
    pass


def _check_address(sock: socket.socket, address: Any) -> None:
    if sock.family == getattr(socket, "AF_UNIX", None):
        return
    host = address[0] if isinstance(address, tuple) else address
    if host not in _LOCAL_HOSTS:
        raise NetworkBlocked(f"unit test tried to connect to {address!r}")


def _guarded_connect(self: socket.socket, address: Any) -> None:
    _check_address(self, address)
    return _real_connect(self, address)


def _guarded_connect_ex(self: socket.socket, address: Any) -> int:
    _check_address(self, address)
    return _real_connect_ex(self, address)


def _guarded_getaddrinfo(host: Any, *args: Any, **kw: Any) -> Any:
    h = host.decode() if isinstance(host, bytes) else host
    if h not in _LOCAL_HOSTS:
        raise NetworkBlocked(f"unit test tried to resolve {h!r}")
    return _real_getaddrinfo(host, *args, **kw)


@pytest.fixture(autouse=True)
def _no_network(request, monkeypatch):
    if "integration" in request.node.path.parts:
        yield  # live tests talk to Discord on purpose
        return
    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _guarded_connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", _guarded_getaddrinfo)
    yield


GUILD = 1000
GUILD2 = 2000
CHAN_A = 111
CHAN_B = 222
THREAD_A = 333  # thread under CHAN_A
CHAN_OTHER_GUILD = 444
BOT_ID = 999_999
NOW = 1_764_000_000.0  # fixed "now" for deterministic tests (2025-11-24)

_ids = itertools.count(10_000)


def msg(
    content: str,
    *,
    author: int = 1,
    name: str | None = None,
    channel: int = CHAN_A,
    guild: int = GUILD,
    t: float | None = None,
    id: int | None = None,  # noqa: A002
    reply_to: int | None = None,
    is_summon: bool = False,
) -> StoredMessage:
    mid = id if id is not None else next(_ids)
    return StoredMessage(
        id=mid,
        channel_id=channel,
        guild_id=guild,
        author_id=author,
        author_name=name or f"user{author}",
        content=content,
        created_at=t if t is not None else NOW - 600 + (mid % 500),
        reply_to_id=reply_to,
        is_summon=is_summon,
    )


@pytest.fixture
async def db(tmp_path):
    database = await Database.open(str(tmp_path / "arbiter.sqlite3"))
    yield database
    await database.close()


class Clock:
    def __init__(self, t: float = NOW) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


@pytest.fixture
def clock() -> Clock:
    return Clock()


# ---------------------------------------------------------------------------
# Fake discord objects (duck-typed)
# ---------------------------------------------------------------------------
def fake_guild(gid: int = GUILD) -> SimpleNamespace:
    return SimpleNamespace(id=gid)


def fake_channel(cid: int = CHAN_A, gid: int = GUILD) -> SimpleNamespace:
    return SimpleNamespace(id=cid, guild=fake_guild(gid), name=f"chan{cid}")


def fake_thread(tid: int = THREAD_A, parent: int = CHAN_A, gid: int = GUILD, archived=False):
    return SimpleNamespace(
        id=tid, guild=fake_guild(gid), parent_id=parent, archived=archived, name=f"thread{tid}"
    )


def fake_author(uid: int = 1, name: str | None = None, bot: bool = False) -> SimpleNamespace:
    n = name or f"user{uid}"
    return SimpleNamespace(id=uid, name=n.lower(), display_name=n, bot=bot)


def fake_message(
    content: str,
    *,
    id: int | None = None,  # noqa: A002
    author: Any = None,
    channel: Any = None,
    t: float = NOW,
    reply_to: int | None = None,
    attachments: list | None = None,
    stickers: list | None = None,
    embeds: list | None = None,
    mtype: int = 0,
) -> SimpleNamespace:
    ch = channel or fake_channel()
    return SimpleNamespace(
        id=id if id is not None else next(_ids),
        content=content,
        author=author or fake_author(),
        channel=ch,
        guild=ch.guild,
        created_at=datetime.fromtimestamp(t, UTC),
        edited_at=None,
        reference=SimpleNamespace(message_id=reply_to) if reply_to else None,
        attachments=attachments or [],
        stickers=stickers or [],
        embeds=embeds or [],
        type=SimpleNamespace(value=mtype),
    )
