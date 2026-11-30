"""Selector call output (SPEC §4.2): JSON extraction, validation and short-id mapping."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from typing import Any, Literal, cast

from pydantic import BaseModel, Field, ValidationError, field_validator

from arbiter.aliases import AliasFeedback, parse_alias_feedback
from arbiter.llm import LLMError, http_status

_DECODER = json.JSONDecoder()


class SelectorOutput(BaseModel):
    intent: Literal["verdict", "question", "tldr", "summary", "recall", "unclear"]
    topic: str = ""
    confidence: float = 0.5
    message_ids: list[str] = Field(default_factory=list, max_length=5000)
    aliases: AliasFeedback = Field(default_factory=AliasFeedback)

    @field_validator("aliases", mode="before")
    @classmethod
    def _aliases(cls, v: Any) -> AliasFeedback:
        # Alias slips must never cost us the intent or message ids.
        return v if isinstance(v, AliasFeedback) else parse_alias_feedback(v)

    @field_validator("topic", mode="before")
    @classmethod
    def _topic(cls, v: Any) -> str:
        return str(v or "")[:200]

    @field_validator("confidence", mode="before")
    @classmethod
    def _conf(cls, v: Any) -> float:
        try:
            f = float(v)
        except (TypeError, ValueError):
            return 0.0
        return min(1.0, max(0.0, f))

    @field_validator("message_ids", mode="before")
    @classmethod
    def _ids(cls, v: Any) -> list[str]:
        if not isinstance(v, list):
            raise ValueError("message_ids must be a list")
        items = cast("list[Any]", v)
        return [str(x).strip().lstrip("#") for x in items if isinstance(x, str | int)]


class SelectorError(ValueError):
    """Unusable selector output. ``reason`` is a short, content-free description for logs."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


_FENCE_ANY = re.compile(r"```(?:json|JSON)?")


def extract_json_object(raw: str) -> dict[str, Any]:
    """Parse the first JSON object in a model response. Tolerates code fences anywhere,
    chatter before it and trailing text after it (raw_decode from each '{' in turn)."""
    s = _FENCE_ANY.sub("", raw).strip()
    if not s:
        raise SelectorError("parse: empty response")
    pos = s.find("{")
    if pos < 0:
        raise SelectorError("parse: no JSON object in response")
    last: json.JSONDecodeError | None = None
    for _ in range(8):  # a few candidates only; never quadratic on big outputs
        try:
            obj, _end = _DECODER.raw_decode(s, pos)
        except json.JSONDecodeError as exc:
            last = exc
            pos = s.find("{", pos + 1)
            if pos < 0:
                break
            continue
        if isinstance(obj, dict):
            return cast("dict[str, Any]", obj)
        pos = s.find("{", pos + 1)
        if pos < 0:
            break
    detail = f"{last.msg} at char {last.pos}" if last else "no object"
    raise SelectorError(f"parse: invalid JSON ({detail})")


def _validation_reason(exc: ValidationError) -> str:
    parts = [
        f"{'.'.join(str(x) for x in e.get('loc', ())) or '<root>'}: {e.get('type')}"
        for e in exc.errors()[:5]
    ]
    return "validation: " + "; ".join(parts)


def parse_selector_output(raw: str) -> SelectorOutput:
    try:
        return SelectorOutput.model_validate(extract_json_object(raw))
    except ValidationError as exc:
        raise SelectorError(_validation_reason(exc)) from exc


def failure_reason(exc: BaseException) -> str:
    """Short reason for a failed model call or unusable output; never contains chat text."""
    if isinstance(exc, SelectorError):
        return exc.reason
    if isinstance(exc, LLMError):
        status = http_status(exc)
        cause = exc.__cause__
        if status is not None:
            return f"HTTP {status}"
        if cause is not None and "Timeout" in type(cause).__name__:
            return "timeout"
        return f"llm: {type(cause).__name__ if cause else exc.user_message}"
    return type(exc).__name__


MAX_SELECTED_IDS = 5000
_ID_RANGE = re.compile(r"^#?\s*(\d{1,7})\s*(?:-|–|—|\.\.)\s*#?\s*(\d{1,7})$")


def validate_ids(ids: Iterable[Any], short_to_id: Mapping[str, int]) -> list[int]:
    """Map short ids back to message ids; ids not in the candidate set are dropped.

    An inclusive range "a-b" (selector output) expands to every candidate id in it. Ranges
    are clamped to the candidate set's numeric ids, and the whole expansion is capped at
    ``MAX_SELECTED_IDS``."""
    out: list[int] = []
    seen: set[int] = set()
    numeric = [int(k) for k in short_to_id if k.isdigit()]
    lo, hi = min(numeric, default=0), max(numeric, default=-1)

    def add(sid: str) -> None:
        real = short_to_id.get(sid)
        if real is not None and real not in seen:
            seen.add(real)
            out.append(real)

    for raw in ids:
        if len(out) >= MAX_SELECTED_IDS:
            break
        sid = str(raw).strip().lstrip("#").strip()
        m = _ID_RANGE.match(sid)
        if m is None:
            add(sid)
            continue
        a, b = sorted((int(m.group(1)), int(m.group(2))))
        for n in range(max(a, lo), min(b, hi) + 1):
            if len(out) >= MAX_SELECTED_IDS:
                break
            add(str(n))
    return out
