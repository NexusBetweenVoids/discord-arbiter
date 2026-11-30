"""Logging setup (round 15): text or JSON lines, quiet third-party loggers, and rate-limited
repeats of identical warnings/errors.

Conventions (README "Operations"): one logger per module, ``arbiter.<module>``. DEBUG is
detail (per LLM call, per channel), INFO is lifecycle plus exactly one ``summon …`` line per
summon/command, WARNING is degraded-but-working, ERROR needs an operator. No message content,
member names or secrets at any level.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sys
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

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
    fields (``extra={"fields": {...}}`` or plain ``extra`` keys), then exc (traceback).
    A record that can't be serialised (circular data, odd keys) still yields one line with
    the minimal fields — formatting never loses a log line."""

    def format(self, record: logging.LogRecord) -> str:
        try:
            return json.dumps(self._full(record), default=str, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001 - fall back to what is always serialisable
            return json.dumps(self._minimal(record, exc), default=str, ensure_ascii=False)

    def _base(self, record: logging.LogRecord) -> dict[str, Any]:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - bad %-args: keep the template
            message = str(record.msg)
        return {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": message,
        }

    def _full(self, record: logging.LogRecord) -> dict[str, Any]:
        out = self._base(record)
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            for k, v in cast("dict[Any, Any]", fields).items():
                out.setdefault(str(k), v)
        for k, v in vars(record).items():
            if k not in _STD_ATTRS and not k.startswith("_"):
                out.setdefault(k, v)
        self._add_exc(out, record)
        if record.stack_info:
            out["stack"] = self.formatStack(record.stack_info)
        return out

    def _minimal(self, record: logging.LogRecord, exc: BaseException) -> dict[str, Any]:
        try:
            out = self._base(record)
        except Exception:  # noqa: BLE001
            out = {"level": str(record.levelname), "logger": str(record.name), "msg": "?"}
        out["format_error"] = type(exc).__name__
        with contextlib.suppress(Exception):
            self._add_exc(out, record)
        return out

    def _add_exc(self, out: dict[str, Any], record: logging.LogRecord) -> None:
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        elif record.exc_text:
            out["exc"] = record.exc_text


@dataclass(slots=True)
class _Repeat:
    first_at: float
    record: logging.LogRecord  # content-free copy of the first record (for the summary)
    suppressed: int = 0


_FILTERS: weakref.WeakSet[RepeatFilter] = weakref.WeakSet()


class RepeatFilter(logging.Filter):
    """Collapse identical WARNING+ records: same logger, level, message template and args —
    and, for records with a traceback, the same exception type and message (different
    exceptions under one message are never hidden). The first one passes; repeats within
    ``window`` seconds are dropped and counted. When the window ends, a summary line
    ``(repeated N× in the last 60 s)`` is written through ``handler`` (on the next log
    record or :func:`flush_suppressed`), even if the message never recurs. Without a
    handler the count is appended to the next occurrence instead."""

    def __init__(
        self,
        window: float = REPEAT_WINDOW,
        memory: int = REPEAT_MEMORY,
        clock: Callable[[], float] | None = None,
        handler: logging.Handler | None = None,
    ) -> None:
        super().__init__()
        self.window = window
        self.memory = memory
        self.clock = clock or time.monotonic
        self.handler = handler
        self._seen: dict[tuple[Any, ...], _Repeat] = {}
        self._last_sweep = float("-inf")
        _FILTERS.add(self)

    @staticmethod
    def _key(record: logging.LogRecord) -> tuple[Any, ...]:
        key: tuple[Any, ...] = (record.name, record.levelno, str(record.msg), repr(record.args))
        exc = record.exc_info[1] if record.exc_info else None
        if exc is not None:
            key += (type(exc).__qualname__, str(exc))
        return key

    def filter(self, record: logging.LogRecord) -> bool:
        now = self.clock()
        if self.handler is not None and now - self._last_sweep >= 1.0:
            self.flush_expired(now)
        if record.levelno < logging.WARNING:
            return True
        try:
            key = self._key(record)
        except Exception:  # noqa: BLE001 - an odd repr must never lose a log line
            return True
        seen = self._seen.get(key)
        if seen is not None and now - seen.first_at < self.window:
            seen.suppressed += 1
            return False
        if seen is not None and self.handler is not None:
            self._emit_summary(seen)
        suppressed = seen.suppressed if seen is not None and self.handler is None else 0
        self._seen.pop(key, None)
        self._seen[key] = _Repeat(now, _summary_base(record))
        while len(self._seen) > self.memory:
            old = self._seen.pop(next(iter(self._seen)))
            self._emit_summary(old)
        if suppressed:
            record.msg = f"{record.msg} ({suppressed} similar suppressed)"
        return True

    def flush_expired(self, now: float | None = None) -> None:
        """Write the summary of every repeat whose window has ended."""
        now = self.clock() if now is None else now
        self._last_sweep = now
        for key, rep in list(self._seen.items()):
            if now - rep.first_at >= self.window:
                del self._seen[key]
                self._emit_summary(rep)

    def _emit_summary(self, rep: _Repeat) -> None:
        if not rep.suppressed or self.handler is None:
            return
        rec = logging.makeLogRecord(dict(rep.record.__dict__))
        rec.msg = f"{rec.msg} (repeated {rep.suppressed}× in the last {self.window:.0f} s)"
        rec.created = time.time()
        rec.msecs = (rec.created % 1) * 1000
        rep.suppressed = 0
        with contextlib.suppress(Exception):  # logging must never raise
            self.handler.acquire()
            try:
                self.handler.emit(rec)  # emit, not handle: no second pass through filters
            finally:
                self.handler.release()


def _summary_base(record: logging.LogRecord) -> logging.LogRecord:
    """A copy of ``record`` for the later summary: message rendered, no args/traceback
    references kept alive (the exception is named instead)."""
    try:
        text = record.getMessage()
    except Exception:  # noqa: BLE001
        text = str(record.msg)
    exc = record.exc_info[1] if record.exc_info else None
    if exc is not None:
        text += f" [{type(exc).__name__}: {exc}]"
    rec = logging.makeLogRecord(
        {
            "name": record.name,
            "levelno": record.levelno,
            "levelname": record.levelname,
            "pathname": record.pathname,
            "filename": record.filename,
            "module": record.module,
            "lineno": record.lineno,
            "funcName": record.funcName,
            "msg": text,
            "args": None,
        }
    )
    fields = getattr(record, "fields", None)
    if isinstance(fields, dict):
        rec.fields = dict(fields)  # type: ignore[attr-defined]
    return rec


def flush_suppressed() -> None:
    """Write pending repeat summaries of every RepeatFilter (called periodically)."""
    for f in list(_FILTERS):
        f.flush_expired()


def make_formatter(fmt: str = "text") -> logging.Formatter:
    return JsonFormatter() if fmt == "json" else logging.Formatter(TEXT_FORMAT)


def make_handler(fmt: str = "text") -> logging.Handler:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(make_formatter(fmt))
    handler.addFilter(RepeatFilter(handler=handler))
    handler._arbiter = True  # type: ignore[attr-defined]  # noqa: SLF001 - our marker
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
