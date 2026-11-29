"""Output filter applied to every bot reply (SPEC §3.5, §4.7)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

import discord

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
_HEADING = re.compile(r"(?m)^\s*(?:#{1,3}|-#)\s+")
_ZERO_WIDTH = re.compile(r"[​-‏⁠﻿]")

TRAILING_PUNCT = ".,;:!?'\")]}"


@dataclass(frozen=True, slots=True)
class Limits:
    max_lines: int
    max_chars: int


VERDICT = Limits(3, 450)
ANSWER = Limits(3, 450)
TLDR = Limits(1, 200)
SUMMARY = Limits(5, 600)
STATUS = Limits(1, 200)

LIMITS_BY_KIND = {
    "verdict": VERDICT,
    "answer": ANSWER,
    "clarify": STATUS,
    "tldr": TLDR,
    "summary": SUMMARY,
    "recall": ANSWER,
    "status": STATUS,
}


def extract_urls(texts: Iterable[str]) -> set[str]:
    urls: set[str] = set()
    for t in texts:
        for m in _URL.finditer(t):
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
) -> str:
    """Strip mentions and foreign URLs, then enforce line/char caps."""
    allowed = {_norm_url(u) for u in allowed_urls}
    names = names or {}
    t = _ZERO_WIDTH.sub("", text).replace("\r", "")

    # Masked links: keep only the label unless the target is an allowed source URL.
    def _masked(m: re.Match[str]) -> str:
        label, target = m.group(1).strip(), m.group(2)
        if _norm_url(target) in allowed:
            return f"{label} ({target})" if label else target
        return label

    t = _MASKED_LINK.sub(_masked, t)
    t = _ANGLE_URL.sub(lambda m: m.group(1), t)

    def _url(m: re.Match[str]) -> str:
        raw = m.group(0)
        core = raw.rstrip(TRAILING_PUNCT)
        tail = raw[len(core) :]
        return (core if _norm_url(core) in allowed else "[link removed]") + tail

    t = _URL.sub(_url, t)
    t = _USER_MENTION.sub(lambda m: names.get(int(m.group(1)), "someone"), t)
    t = _ROLE_MENTION.sub("a role", t)
    t = _CHANNEL_MENTION.sub("a channel", t)
    t = _SLASH_MENTION.sub(lambda m: f"/{m.group(1)}", t)
    t = _MASS.sub(lambda m: m.group(1), t)
    t = _AT_NAME.sub("", t)
    t = _HEADING.sub("", t)

    lines = [ln.rstrip() for ln in t.split("\n")]
    lines = [ln for ln in lines if ln.strip()]
    lines = lines[: limits.max_lines]
    out = "\n".join(lines).strip()
    if len(out) > limits.max_chars:
        out = out[: limits.max_chars - 1].rstrip() + "…"
    return out


def one_line(text: str, max_chars: int = 200) -> str:
    return filter_output(text, Limits(1, max_chars))
