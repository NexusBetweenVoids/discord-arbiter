"""Evidence link under a verdict (EVIDENCE_LINKS, off by default).

The arbiter names the single deciding message by its *short id* in its hidden line-1 JSON
header (``"key":"12"``). Code maps that short id to the real Discord message id — only ids of
messages the arbiter was shown from THIS channel's window are accepted — and appends one line
with a jump link it builds itself::

    🔗 Deciding message: <https://discord.com/channels/<guild>/<channel>/<message>>

The ``<…>`` wrapper suppresses Discord's embed. The model never types the URL, never quotes the
message, and the short id is never shown. Anything invalid (missing, malformed, a range, an id
outside the window, another channel/guild) means no line at all.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from arbiter import messages as msg
from arbiter.db import StoredMessage
from arbiter.output import extract_urls

PREFIX = msg.EVIDENCE_PREFIX
KEY_PROMPT = """\
KEY FIELD (header only): when "kind" is "verdict", add a "key" field to the line-1 JSON header:
the short id (digits only, e.g. "12") of the ONE message from the data that decided the
verdict, e.g. {"kind":"verdict","winner":"Kim","key":"12"}. Never mention, quote or link it in
the reply text."""

_SHORT_ID = re.compile(r"#?([0-9]{1,6})")
_SNOWFLAKE = re.compile(r"[0-9]{1,20}")
_JUMP_LINE = re.compile(
    re.escape(PREFIX) + r"<https://discord\.com/channels/([0-9]{1,20})/([0-9]{1,20})/([0-9]{1,20})>"
)


def deciding_short_id(header: Mapping[str, Any] | None) -> str | None:
    """The header's "key" as a bare short id, or None (absent, not a single id)."""
    raw = (header or {}).get("key")
    if isinstance(raw, bool) or not isinstance(raw, str | int):
        return None
    m = _SHORT_ID.fullmatch(str(raw).strip())
    return m.group(1) if m else None


def jump_url(guild_id: int, channel_id: int, message_id: int) -> str:
    for part in (guild_id, channel_id, message_id):
        if isinstance(part, bool) or part <= 0:
            raise ValueError("jump link parts must be positive ints")
        if not _SNOWFLAKE.fullmatch(str(part)):
            raise ValueError("jump link part is not a snowflake")
    return f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"


def resolve(
    header: Mapping[str, Any] | None,
    short_to_id: Mapping[str, int],
    shown: Iterable[StoredMessage],
    *,
    guild_id: int,
    channel_id: int,
) -> int | None:
    """Real message id of the deciding message, only if it is one of the messages the arbiter
    was shown (``shown``) and belongs to this guild + channel."""
    sid = deciding_short_id(header)
    if sid is None:
        return None
    mid = short_to_id.get(sid)
    if mid is None:
        return None
    for m in shown:
        if m.id == mid:
            return mid if (m.channel_id == channel_id and m.guild_id == guild_id) else None
    return None


def is_own_jump_line(line: str, guild_id: int, channel_id: int) -> bool:
    m = _JUMP_LINE.fullmatch(line)
    return bool(m) and int(m.group(1)) == guild_id and int(m.group(2)) == channel_id


def append_link(
    body: str,
    message_id: int | None,
    *,
    guild_id: int,
    channel_id: int,
    allowed_urls: Iterable[str] = (),
) -> str:
    """``body`` (already through the output filter) plus the evidence line. The body must not
    carry any URL other than the allowed source URLs; otherwise, or for any invalid id, the
    body is returned unchanged."""
    if message_id is None or not body.strip():
        return body
    try:
        url = jump_url(guild_id, channel_id, message_id)
    except ValueError:
        return body
    line = msg.evidence_line(url)
    if not is_own_jump_line(line, guild_id, channel_id):
        return body
    allowed = {u.lower() for u in allowed_urls}
    if not extract_urls([body]) <= allowed:
        return body  # defensive: the filtered body should never carry other URLs
    return f"{body}\n{line}"
