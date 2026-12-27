"""Output filter applied to every bot reply (SPEC §3.5, §4.7)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

import discord

from arbiter.prompts import strip_invisible
from arbiter.reply_limits import (
    ANSWER,
    LIMITS_BY_KIND,
    STATUS,
    SUMMARY,
    TLDR,
    VERDICT,
    Limits,
    limits_for,
)
from arbiter.trailer import split_trailer

# Reply caps live in arbiter.reply_limits; re-exported here with the filter that enforces them.
__all__ = [
    "ANSWER",
    "APPEAL_ARGUMENT_CHARS",
    "LIMITS_BY_KIND",
    "NAME_CHARS",
    "NO_MENTIONS",
    "STATUS",
    "SUMMARY",
    "TLDR",
    "VERDICT",
    "Limits",
    "extract_urls",
    "filter_output",
    "limits_for",
    "one_line",
    "public_user_text",
    "strip_internal_ids",
    "strip_scales",
]

# Nothing the bot sends may ping anyone.
NO_MENTIONS = discord.AllowedMentions.none()

_URL = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>()\[\]]+")
_ANGLE_URL = re.compile(r"<((?:https?://)[^\s>]+)>")
_MASKED_LINK = re.compile(r"\[([^\]\n]{0,200})\]\(\s*<?([^)\s>]+)>?\s*\)")
_USER_MENTION = re.compile(r"<@!?(\d{5,25})>")
_ROLE_MENTION = re.compile(r"<@&(\d{5,25})>")
_CHANNEL_MENTION = re.compile(r"<#(\d{5,25})>")
_SLASH_MENTION = re.compile(r"</([\w -]{1,64}):\d{5,25}>")
_MASS = re.compile(r"@(everyone|here)\b", re.IGNORECASE)
_AT_NAME = re.compile(r"(?<![\w<])@(?=[A-Za-z0-9_])")
_HEADING = re.compile(r"(?m)^\s*(?:(?:#{1,3}|-#)\s+)+")  # also "# # x"
# Discord turns these into invite embeds even without a scheme.
_INVITE = re.compile(
    r"(?i)\b(?:discord(?:app)?\.com/invite|discord\.(?:gg|me|io|li)|dsc\.gg)/[\w-]+"
)
_SCHEME = re.compile(r"(?i)^(?:https?://)?(?:www\.)?")

TRAILING_PUNCT = ".,;:!?'\")]}"

# Internal short message ids ("#12", "msgs #2 and #4", "(#3–#5)") must never reach the channel.
_ID = r"#\d{1,6}\b"
_ID_REF = re.compile(
    r"(?i)(?:\b(?:in|at|see|per|from|by)\s+)?(?:\b(?:msgs?|messages?)\s+)?"
    rf"{_ID}(?:\s*(?:,|&|and|to|–|—|-)\s*{_ID})*"
)
_ID_NUM = re.compile(r"#(\d{1,6})")
_EMPTY_PARENS = re.compile(r"\s*[\(\[]\s*(?:[,;:&–—-]|and|see|in|at)?\s*[\)\]]")
_SPACE_BEFORE_PUNCT = re.compile(r"[ \t]+([,.;:!?)\]])")
_MULTISPACE = re.compile(r"[ \t]{2,}")
# A "range" whose ends are the same time ("23:51–23:51") reads as a glitch: show one time.
_SAME_TIME_RANGE = re.compile(r"(?<![\d:])(\d{1,2}:\d{2})\s*[–—-]\s*\1(?![\d:])")
# Status/clarify emojis are reserved for progress lines; a final answer never starts with them.
_LEADING_STATUS = re.compile(r"^\s*(?:(?:🔍|🔎)\ufe0f?\s*)+")


def extract_urls(texts: Iterable[str]) -> set[str]:
    urls: set[str] = set()
    for t in texts:
        for m in _URL.finditer(t):
            urls.add(_norm_url(m.group(0)))
        for m in _INVITE.finditer(t):
            urls.add(_norm_url(m.group(0)))
    return urls


def _norm_url(u: str) -> str:
    return u.rstrip(TRAILING_PUNCT).lower()


def filter_output(
    text: str,
    limits: Limits,
    *,
    allowed_urls: Iterable[str] = (),
    names: Mapping[int, str] | None = None,
    internal_ids: Iterable[str] = (),
    final: bool = False,
) -> str:
    """Strip mentions, foreign URLs and internal message ids, then enforce line/char caps.

    ``internal_ids`` are the short ids of the candidate window; ``#<id>`` references to them
    are removed. ``final`` marks a final answer, which never starts with a status emoji."""
    allowed = {_norm_url(u) for u in allowed_urls}
    names = names or {}
    t = strip_invisible(text.replace("\r", ""))
    # Mentions become display names FIRST, so a name (attacker-chosen) passes every filter
    # below like model text does: a name can't smuggle a link, invite, ping or heading.
    t = _USER_MENTION.sub(lambda m: strip_invisible(names.get(int(m.group(1)), "someone")), t)

    # Masked links: keep only the label unless the target is an allowed source URL.
    def _masked(m: re.Match[str]) -> str:
        label, target = m.group(1).strip(), m.group(2)
        if _norm_url(target) in allowed:
            return f"{label} ({target})" if label else target
        return label

    t = _MASKED_LINK.sub(_masked, t)
    t = _strip_links_and_pings(t, allowed)
    t = _HEADING.sub("", t)
    ids = {str(i).lstrip("#") for i in internal_ids}
    if ids:
        t = strip_internal_ids(t, ids)
    t = _SAME_TIME_RANGE.sub(r"\1", t)
    if final:
        t = _LEADING_STATUS.sub("", t, count=1)
    # Removing ids/headings (and the spacing fixes after them) can join fragments into a new
    # link, ping or heading ("http #1://evil.com" -> "http://evil.com"): filter once more.
    t = _HEADING.sub("", _strip_links_and_pings(strip_invisible(t), allowed))

    lines = [ln.rstrip() for ln in t.split("\n")]
    lines = [ln for ln in lines if ln.strip()]
    lines = lines[: limits.max_lines]
    out = "\n".join(lines).strip()
    if len(out) > limits.max_chars:
        out = out[: limits.max_chars - 1].rstrip() + "…"
    return out


def _strip_links_and_pings(text: str, allowed: set[str]) -> str:
    """Foreign links/invites -> "[link removed]"; mentions and @everyone/@here -> plain words.
    Repeated until nothing changes: removing one "@" may expose the next ("@@@everyone").
    Terminates: every change removes a "<", "@", "#" or a link."""
    bare_allowed = {_SCHEME.sub("", u) for u in allowed}

    def _url(m: re.Match[str]) -> str:
        raw = m.group(0)
        core = raw.rstrip(TRAILING_PUNCT)
        tail = raw[len(core) :]
        return (core if _norm_url(core) in allowed else "[link removed]") + tail

    def _invite(m: re.Match[str]) -> str:
        bare = _SCHEME.sub("", _norm_url(m.group(0)))
        return m.group(0) if bare in bare_allowed else "[link removed]"

    t, prev = text, None
    while prev != t:
        prev = t
        t = _ANGLE_URL.sub(lambda m: m.group(1), t)
        t = _URL.sub(_url, t)
        t = _INVITE.sub(_invite, t)
        t = _USER_MENTION.sub("someone", t)  # also a name that itself contained a mention
        t = _ROLE_MENTION.sub("a role", t)
        t = _CHANNEL_MENTION.sub("a channel", t)
        t = _SLASH_MENTION.sub(lambda m: f"/{m.group(1)}", t)
        t = _MASS.sub(lambda m: m.group(1), t)
        t = _AT_NAME.sub("", t)
    return t


def strip_internal_ids(text: str, ids: set[str]) -> str:
    """Remove ``#<digits>`` references (and "msg #2 and #4" style lists) to known short ids."""

    def _ref(m: re.Match[str]) -> str:
        nums = _ID_NUM.findall(m.group(0))
        return "" if nums and all(n in ids for n in nums) else m.group(0)

    t = _ID_REF.sub(_ref, text)
    if t == text:
        return text
    t = _EMPTY_PARENS.sub("", t)
    t = _SPACE_BEFORE_PUNCT.sub(r"\1", t)
    t = _MULTISPACE.sub(" ", t)
    return "\n".join(ln.strip() for ln in t.split("\n"))


_SCALES = re.compile(r"(?m)^([\s>*_~`\-]*)(?:\u2696\ufe0f?\s*)+")


def strip_scales(text: str) -> str:
    """Drop ⚖️ at the start of any line, also inside markdown ("**⚖️ …**", "> ⚖️ …"): it marks
    a verdict, so no other reply may look like one."""
    return _SCALES.sub(r"\1", text)


def one_line(text: str, max_chars: int = 200) -> str:
    return filter_output(text, Limits(1, max_chars))


# Longest appeal argument: the /appeal option and the Appeal pop-up both allow this much.
APPEAL_ARGUMENT_CHARS = 500
# Longest display name shown in a public line.
NAME_CHARS = 40
# Line breaks of any kind fold to a space (the quote stays one line); remaining control
# characters, soft hyphens and blank-looking fillers go (a name of only fillers is empty).
_PUBLIC_BREAKS = re.compile(r"[\r\n\v\f\x1c-\x1e\x85  ]+")
_PUBLIC_BLANKS = re.compile(r"[\x00-\x08\x0e-\x1b\x7f\xadᅟᅠㅤﾠ⠀]")


def public_user_text(text: str, max_chars: int) -> str:
    """User-written text (an appeal argument, a display name) quoted in a public bot message.

    Same filter as model output — invisible characters, user/role/channel mentions,
    @everyone/@here, links, invites and headings go — folded onto one line, with any
    trailer-shaped JSON (``{"ids"…``) cut out and markdown escaped, so it can't ping anyone,
    restyle or break out of the bot's own formatting. The result may be empty."""
    t = _PUBLIC_BLANKS.sub("", _PUBLIC_BREAKS.sub(" ", strip_invisible(text)))
    t = split_trailer(t)[1]
    t = filter_output(t, Limits(1, max_chars))
    # Filtering can join fragments into a new trailer opener: cut once more.
    t = split_trailer(t)[1]
    return discord.utils.escape_markdown(t).strip()
