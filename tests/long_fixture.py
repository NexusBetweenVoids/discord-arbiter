"""Realistic long-conversation fixture recorded from a live run (tests/fixtures/).

384 messages from 8 people over ~9 minutes, interleaving four topics: a GPU argument, LAN-party
venue planning, an Elden Ring DLC argument and general chatter. Also holds a few real replies
from that run (a reply cut off by the token budget, a clarify question with trailing text …).
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any

from arbiter.db import StoredMessage

from .conftest import CHAN_A, GUILD, NOW

PATH = Path(__file__).parent / "fixtures" / "long_conversation.json"
FIRST_ID = 500_000


@cache
def data() -> dict[str, Any]:
    return json.loads(PATH.read_text(encoding="utf-8"))


def people() -> dict[str, int]:
    names = sorted({m["author"] for m in data()["messages"]})
    return {n: 1000 + i for i, n in enumerate(names)}


def messages(channel: int = CHAN_A, end: float = NOW - 60) -> list[StoredMessage]:
    msgs = data()["messages"]
    start = end - msgs[-1]["dt"]
    ids = people()
    return [
        StoredMessage(
            id=FIRST_ID + i,
            channel_id=channel,
            guild_id=GUILD,
            author_id=ids[m["author"]],
            author_name=m["author"],
            content=m["text"],
            created_at=start + m["dt"],
        )
        for i, m in enumerate(msgs)
    ]


def tags() -> dict[int, str]:
    return {FIRST_ID + i: m["tag"] for i, m in enumerate(data()["messages"])}


def reply(name: str) -> str:
    return data()["replies"][name]


async def seed(db, channel: int = CHAN_A) -> list[StoredMessage]:
    await db.watch_channel(channel, GUILD)
    for name, uid in people().items():
        await db.upsert_member(GUILD, uid, name.lower(), name)
    msgs = messages(channel)
    await db.insert_messages(msgs)
    return msgs
