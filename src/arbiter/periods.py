"""The time range of a tl;dr or summary: the ``period`` command option and natural phrases in a
mention ("tldr of the last 3 days", "summarise today"). Pure logic, no AI. Only the summoner's
own request is ever parsed, never chat messages."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final
from zoneinfo import ZoneInfo

HOUR: Final = 3600.0
DAY: Final = 86400.0
MAX_SECONDS: Final = 7 * DAY

AUTO: Final = "auto"
# (value, label) of the command option, in menu order.
CHOICES: Final = (
    (AUTO, "Automatic: the current discussion"),
    ("1h", "Last hour"),
    ("6h", "Last 6 hours"),
    ("today", "Today"),
    ("24h", "Last 24 hours"),
    ("3d", "Last 3 days"),
    ("7d", "Last 7 days"),
)


@dataclass(frozen=True, slots=True)
class Period:
    label: str  # as in "nothing to summarise from <label>"
    since: float
    until: float | None = None
    clamped: bool = False  # more than MAX_SECONDS was asked for


_NUMBER_WORDS = {
    word: n
    for n, word in enumerate(
        "one two three four five six seven eight nine ten eleven twelve".split(), start=1
    )
} | {"a": 1, "an": 1, "couple": 2, "couple of": 2, "few": 3}
_UNITS = {"m": 60.0, "h": HOUR, "d": DAY, "w": 7 * DAY, "month": 30 * DAY}
_KEYWORD = r"(?:summari[sz]e|summary|recap|tl;?dr)"
_NOT_POSSESSIVE = r"\b(?!['’]s)"
_LAST = re.compile(
    r"\b(?:last|past|previous)\s+(?:(\d{1,3}|"
    + "|".join(sorted(map(re.escape, _NUMBER_WORDS), key=len, reverse=True))
    + r")\s*)?(minutes?|mins?|m|hours?|hrs?|h|days?|d|weeks?|w|months?)"
    + _NOT_POSSESSIVE,
    re.IGNORECASE,
)
# "today" is only a range when it says what to summarise ("summarise today", "what was said
# today"), not when it is part of the topic ("summarise the plans for today").
_BEFORE_DAY = (
    rf"(?:{_KEYWORD}\s+(?:(?:of|for|from)\s+)?(?:all\s+(?:of\s+)?|everything\s+(?:from\s+)?)?"
    r"|\b(?:of|from|since|said|happened|discussed|missed|chat|messages)\s+)"
)
_DAY = re.compile(rf"{_BEFORE_DAY}(today|yesterday){_NOT_POSSESSIVE}", re.IGNORECASE)
_DAYS_RECAP = re.compile(
    rf"\b(today|yesterday)['’]?s\s+(?:{_KEYWORD}|chat|discussions?|messages|conversations?)\b",
    re.IGNORECASE,
)
_THIS_WEEK = re.compile(rf"\bthis\s+week{_NOT_POSSESSIVE}", re.IGNORECASE)


def _midnight(now: float, tz: ZoneInfo, days_back: int = 0) -> float:
    d = datetime.fromtimestamp(now, tz).date() - timedelta(days=days_back)
    return datetime(d.year, d.month, d.day, tzinfo=tz).timestamp()


def _back(now: float, seconds: float, label: str) -> Period:
    if seconds > MAX_SECONDS:
        return Period("the last 7 days", now - MAX_SECONDS, clamped=True)
    return Period(label, now - seconds)


def _count_label(n: int, unit: str) -> str:
    name = {"m": "minute", "h": "hour", "d": "day", "w": "week", "month": "month"}[unit]
    return f"the last {name}" if n == 1 else f"the last {n} {name}s"


def from_choice(value: str | None, now: float, tz: ZoneInfo) -> Period | None:
    """The option's value as a period; None for automatic (or an unknown value)."""
    if value == "today":
        return Period("today", _midnight(now, tz))
    m = re.fullmatch(r"(\d{1,3})([hd])", value or "")
    if m is None:
        return None
    n, unit = int(m.group(1)), m.group(2)
    return _back(now, n * _UNITS[unit], _count_label(n, unit))


def from_text(text: str, now: float, tz: ZoneInfo) -> Period | None:
    """The period a tl;dr/summary request names, or None (automatic)."""
    if m := _LAST.search(text):
        raw = " ".join((m.group(1) or "1").casefold().split())
        n = int(raw) if raw.isdigit() else _NUMBER_WORDS[raw]
        name = m.group(2).casefold()
        unit = "month" if name.startswith("month") else name[0]
        if n > 0:
            return _back(now, n * _UNITS[unit], _count_label(n, unit))
    day = _DAYS_RECAP.search(text)
    word = day.group(1) if day else None
    since_only = False
    if word is None and (day := _DAY.search(text)):
        word = day.group(1)
        since_only = bool(re.search(r"(?i)\bsince\s+$", text[: day.start(1)]))
    if word is not None:
        if word.casefold() == "today":
            return Period("today", _midnight(now, tz))
        until = None if since_only else _midnight(now, tz)
        return Period("yesterday", _midnight(now, tz, 1), until)
    if _THIS_WEEK.search(text):
        weekday = datetime.fromtimestamp(now, tz).weekday()
        return Period("this week", _midnight(now, tz, weekday))
    return None
