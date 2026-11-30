"""Logging setup (round 15): text or JSON lines, quiet third-party loggers, and rate-limited
repeats of identical warnings/errors.

Conventions (README "Operations"): one logger per module, ``arbiter.<module>``. DEBUG is
detail (per LLM call, per channel), INFO is lifecycle plus exactly one ``summon …`` line per
summon/command, WARNING is degraded-but-working, ERROR needs an operator. No message content,
member names or secrets at any level.
"""

from __future__ import annotations

import json
import logging
import sys
import time
from datetime import UTC, datetime
from typing import Any

TEXT_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
LOG_FORMATS = ("text", "json")

# Third-party loggers that log request bodies / SQL parameters (i.e. chat content) or gateway
# payloads at DEBUG: never below INFO, even with LOG_LEVEL=DEBUG.
QUIET_LOGGERS = ("discord", "openai", "httpx", "httpcore", "aiosqlite")

REPEAT_WINDOW = 60.0  # identical WARNING+ records within this many seconds are collapsed
REPEAT_MEMORY = 1024

# LogRecord attributes that are not user-supplied ``extra`` fields.
_STD_ATTRS = frozenset(
    vars(logging.LogRecord("x", logging.INFO, "x", 0, "x", None, None)).keys()
    | {"message", "asctime", "fields", "taskName"}
)


class JsonFormatter(logging.Formatter):
    """One JSON object per line: ts (UTC ISO 8601), level, logger, msg, then structured
    fields (``extra={"fields": {...}}`` or plain ``extra`` keys), then exc (traceback)."""

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            for k, v in fields.items():
                out.setdefault(str(k), v)
        for k, v in vars(record).items():
            if k not in _STD_ATTRS and not k.startswith("_"):
                out.setdefault(k, v)
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        elif record.exc_text:
            out["exc"] = record.exc_text
        if record.stack_info:
            out["stack"] = self.formatStack(record.stack_info)
        return json.dumps(out, default=str, ensure_ascii=False)


class RepeatFilter(logging.Filter):
    """Collapse identical WARNING+ records (same logger, level, message template and args):
    the first one passes; repeats within ``window`` seconds are dropped and counted; the next
    one after the window carries ``(N similar suppressed)``. Stops log floods (a flapping
    provider, a full disk) without hiding that something keeps happening."""

    def __init__(
        self, window: float = REPEAT_WINDOW, memory: int = REPEAT_MEMORY, clock: Any = None
    ) -> None:
        super().__init__()
        self.window = window
        self.memory = memory
        self.clock = clock or time.monotonic
        self._seen: dict[tuple[Any, ...], list[float]] = {}  # key -> [first_at, suppressed]

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno < logging.WARNING:
            return True
        try:
            key = (record.name, record.levelno, str(record.msg), repr(record.args))
        except Exception:  # noqa: BLE001 - an odd repr must never lose a log line
            return True
        now = self.clock()
        seen = self._seen.get(key)
        if seen is not None and now - seen[0] < self.window:
            seen[1] += 1
            return False
        suppressed = int(seen[1]) if seen is not None else 0
        self._seen.pop(key, None)
        self._seen[key] = [now, 0]
        if len(self._seen) > self.memory:
            self._seen.pop(next(iter(self._seen)))
        if suppressed:
            record.msg = f"{record.msg} ({suppressed} similar suppressed)"
        return True


def make_formatter(fmt: str = "text") -> logging.Formatter:
    return JsonFormatter() if fmt == "json" else logging.Formatter(TEXT_FORMAT)


def make_handler(fmt: str = "text") -> logging.Handler:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(make_formatter(fmt))
    handler.addFilter(RepeatFilter())
    handler._arbiter = True  # type: ignore[attr-defined]
    return handler


def configure(level: str = "INFO", fmt: str = "text") -> None:
    """Install (or re-format) our stderr handler and apply ``level``. Like basicConfig, a
    root logger that already has foreign handlers (e.g. pytest's) is left alone."""
    fmt = fmt if fmt in LOG_FORMATS else "text"
    root = logging.getLogger()
    ours = [h for h in root.handlers if getattr(h, "_arbiter", False)]
    if ours:
        for h in ours:
            h.setFormatter(make_formatter(fmt))
    elif not root.handlers:
        root.addHandler(make_handler(fmt))
    apply_level(level)


def apply_level(level: str) -> None:
    root = logging.getLogger()
    root.setLevel(level.upper())
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(max(logging.INFO, root.level))
