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


_ONES = """one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen
sixteen seventeen eighteen nineteen twenty""".split()
_NUMBER_WORDS = {word: n for n, word in enumerate(_ONES, start=1)} | {
    "a": 1,
    "an": 1,
    "couple": 2,
    "couple of": 2,
    "a couple of": 2,
    "few": 3,
    "a few": 3,
    "thirty": 30,
}
_UNITS = {"m": 60.0, "h": HOUR, "d": DAY, "w": 7 * DAY, "month": 30 * DAY}
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

_KEYWORD = r"(?:summari[sz]e|summary|recap|tl;?dr)"
_CHAT = (
    r"(?:chats?|discussions?|messages|conversations?|convos?|talk|banter|summary|recap|tl;?dr)\b"
)
_NUMBER = (
    r"(\d{1,3}|"
    + "|".join(sorted((w.replace(" ", r"\s+") for w in _NUMBER_WORDS), key=len, reverse=True))
    + r")"
)
_UNIT = r"(minutes?|mins?|m|hours?|hrs?|h|days?|d|weeks?|w|months?)\b"
_WEEKDAY = rf"({'|'.join(_WEEKDAYS)})\b"
# What may follow a time that says what to summarise ("summarise today please", "yesterday's
# chat"), as opposed to one that belongs to the topic ("yesterday's raid", "the weekend plans").
_END = (
    r"(?=\s*(?:$|[?!.,;:)]|(?:please|pls|plz|and|so|for|in|here|about|on|with|by|from|thanks)\b)"
    rf"|['’]s?\s+{_CHAT})"
)
# "3 days" on its own only counts right after the keyword ("tldr 3 days") ...
_AFTER_KEYWORD = rf"{_KEYWORD}\s+(?:(?:of|for|from|over)\s+)?(?:the\s+)?"
# ... and a day or part of one also after words about the chat ("what was said today").
_BEFORE_DAY = (
    rf"(?:{_KEYWORD}\s+(?:(?:of|for|from)\s+)?(?:all\s+(?:of\s+)?|everything\s+(?:from\s+)?)?"
    rf"|\b(?:of|from|over|during|said|happen(?:ed|ing)|discussed|going\s+on|miss(?:ed)?|here|{_CHAT})"
    r"\s+)(?:the\s+)?"
)
_I = re.IGNORECASE
_LAST = re.compile(rf"\b(?:last|past|previous)\s+(?:{_NUMBER}\s*)?{_UNIT}(?:(?!['’])|{_END})", _I)
_BARE = re.compile(rf"{_AFTER_KEYWORD}{_NUMBER}\s*{_UNIT}{_END}", _I)
_SINCE_AGO = re.compile(rf"\bsince\s+{_NUMBER}\s*{_UNIT}\s+ago\b", _I)
_SINCE_DAY = re.compile(
    rf"\bsince\s+(?:(last)\s+)?(?:{_WEEKDAY}|(yesterday|today|midnight|this\s+morning|last\s+night"
    r"|(?:the\s+)?weekend)\b)(?!['’])",
    _I,
)
_SINCE_CLOCK = re.compile(r"\bsince\s+(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?\b", _I)
_DAY = re.compile(
    rf"{_BEFORE_DAY}(today|yesterday|this\s+(?:morning|afternoon|evening|weekend)|tonight"
    rf"|last\s+(?:night|weekend)|weekend){_END}",
    _I,
)
_POSSESSIVE_DAY = re.compile(rf"\b(today|yesterday|last\s+night)['’]?s\s+{_CHAT}", _I)
_ON_WEEKDAY = re.compile(rf"{_BEFORE_DAY}(?:(?:on|last)\s+)?{_WEEKDAY}{_END}", _I)
_THIS_WEEK = re.compile(rf"\bthis\s+week{_END}", _I)
# Any sign of a time: if none of the above understood it, the reply states the span it covers.
_TIME_WORDS = re.compile(
    rf"\b(?:last|past|previous|since|ago|until|between|yesterday|today|tonight|morning|afternoon"
    rf"|evening|night|weekend|weeks?|months?|years?|days?|hours?|minutes?|{'|'.join(_WEEKDAYS)}"
    r"|jan(?:uary)?|feb(?:ruary)?|april|june|july|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?"
    r"|nov(?:ember)?|dec(?:ember)?|\d{1,2}[:.]\d{2}|\d+\s*(?:h|d|w|am|pm))\b",
    _I,
)

# "What did I miss?" asks for a summary without saying so. Only unmistakable forms: "what did I
# miss on question 4?" or "what happened to the bike?" are ordinary questions.
_IN_CHAT = (
    r"(?:(?:in\s+)?(?:here|the\s+chat|this\s+(?:chat|channel)|the\s+channel|the\s+group)\b\s*)?"
)
_WHEN = (
    r"(?:(?:in|over|during|for)\s+)?(?:the\s+)?(?:(?:last|past|previous|since)\s+[\w:.\s]{1,30}"
    r"|today|yesterday|tonight|this\s+(?:morning|afternoon|evening|week|weekend)|weekend)"
)
_CATCH_UP = re.compile(
    r"\bwhat(?:['’]?d|\s+did|\s+have|['’]?ve)?\s+(?:all\s+)?(?:i|we)\s+miss(?:ed)?"
    rf"(?:\s+{_IN_CHAT}(?:{_WHEN}|so\s+far|while\b.{{0,60}})?)?\s*(?:$|[?!.,])"
    r"|\b(?:did|have)\s+(?:i|we)\s+miss(?:ed)?\s+(?:anything|something|much)\b"
    r"|\bcatch\s+me\s+up\b|\bfill\s+me\s+in\b|\bbring\s+me\s+up\s+to\s+speed\b"
    r"|^\W*(?:so\s+)?what(?:['’]?s|\s+has|\s+have|\s+was|\s+were|\s+did)?\s+(?:been\s+)?"
    r"(?:happen(?:ed|ing)?|going\s+on|said|discussed"
    r"|(?:we|you\s+guys|people|everyone|they)\s+(?:talk(?:ed|ing)?\s+about|discuss(?:ed|ing)?))"
    rf"\s+{_IN_CHAT}{_WHEN}\s*[?!.]*\s*$",
    _I,
)


def catch_up_request(text: str) -> bool:
    """ "what did I miss?", "catch me up", "what happened here today?"."""
    return bool(_CATCH_UP.search(text))


def mentions_time(text: str) -> bool:
    return bool(_TIME_WORDS.search(text))


def _at(now: float, tz: ZoneInfo, days_back: int = 0, hour: int = 0, minute: int = 0) -> float:
    """``hour:minute`` on the day ``days_back`` days ago, as a timestamp."""
    d = datetime.fromtimestamp(now, tz).date() - timedelta(days=days_back)
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=tz).timestamp()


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
        return Period("today", _at(now, tz))
    m = re.fullmatch(r"(\d{1,3})([hd])", value or "")
    if m is None:
        return None
    n, unit = int(m.group(1)), m.group(2)
    return _back(now, n * _UNITS[unit], _count_label(n, unit))


def _amount(number: str | None, unit: str) -> tuple[int, str]:
    raw = " ".join((number or "1").casefold().split())
    name = unit.casefold()
    n = int(raw) if raw.isdigit() else _NUMBER_WORDS[raw]
    return n, "month" if name.startswith("mon") else name[0]


def _weekday_back(name: str, now: float, tz: ZoneInfo) -> int:
    """Days since the most recent ``name`` (0 when that is today)."""
    return (datetime.fromtimestamp(now, tz).weekday() - _WEEKDAYS.index(name.casefold())) % 7


def _named(word: str, now: float, tz: ZoneInfo) -> Period:
    """ "today", "last night", "the weekend" … as a period."""
    word = " ".join(word.casefold().split())
    if word == "yesterday":
        return Period(word, _at(now, tz, 1), _at(now, tz))
    if word == "last night":
        return Period(word, _at(now, tz, 1, 18), _at(now, tz, 0, 6))
    if word == "this morning":
        return Period(word, _at(now, tz), _at(now, tz, 0, 12))
    if word == "this afternoon":
        return Period(word, _at(now, tz, 0, 12), _at(now, tz, 0, 18))
    if word in ("this evening", "tonight"):
        return Period(word, _at(now, tz, 0, 18))
    if word.endswith("weekend"):
        back = _weekday_back("saturday", now, tz)  # 0 or 1: it is weekend now
        if back <= 1 and word != "last weekend":
            return Period("the weekend", _at(now, tz, back))
        if back <= 1:
            back += 7
        # Never past the limit: on a Sunday "last weekend" began 8 days ago.
        since = max(_at(now, tz, back), now - MAX_SECONDS)
        return Period("last weekend", since, _at(now, tz, back - 2), clamped=back > 7)
    return Period("today", _at(now, tz))


def _since(text: str, now: float, tz: ZoneInfo) -> Period | None:
    if m := _SINCE_AGO.search(text):
        n, unit = _amount(m.group(1), m.group(2))
        return _back(now, n * _UNITS[unit], _count_label(n, unit))
    if m := _SINCE_DAY.search(text):
        if m.group(2):
            day = m.group(2).capitalize()
            back = _weekday_back(day, now, tz)
            if back == 0 and m.group(1):
                back = 7  # "since last Monday", on a Monday
            return Period(f"{day} onwards", max(_at(now, tz, back), now - MAX_SECONDS))
        start = _named(m.group(3).removeprefix("the "), now, tz)
        return Period(f"{start.label} onwards", start.since, clamped=start.clamped)
    if m := _SINCE_CLOCK.search(text):
        hour, minute, half = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
        if not (m.group(2) or half) or minute > 59 or hour > (12 if half else 23):
            return None  # "since 3 people left"
        if half:
            hour = hour % 12 + (12 if half == "pm" else 0)
        at = _at(now, tz, 0, hour, minute)
        return Period(
            f"{hour:02d}:{minute:02d} onwards", at if at < now else _at(now, tz, 1, hour, minute)
        )
    return None


def from_text(text: str, now: float, tz: ZoneInfo) -> Period | None:
    """The period a tl;dr/summary request names, or None (automatic)."""
    if (since := _since(text, now, tz)) is not None:
        return since
    for pattern in (_LAST, _BARE):
        if m := pattern.search(text):
            n, unit = _amount(m.group(1), m.group(2))
            if n > 0:
                return _back(now, n * _UNITS[unit], _count_label(n, unit))
    if m := _DAY.search(text) or _POSSESSIVE_DAY.search(text):
        return _named(m.group(1), now, tz)
    if m := _ON_WEEKDAY.search(text):
        back = _weekday_back(m.group(1), now, tz)
        until = _at(now, tz, back - 1) if back else None
        return Period(m.group(1).capitalize(), _at(now, tz, back), until)
    if _THIS_WEEK.search(text):
        return Period("this week", _at(now, tz, _weekday_back("monday", now, tz)))
    return None
