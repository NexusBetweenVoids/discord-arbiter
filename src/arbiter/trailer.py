"""The arbiter reply's JSON header and trailer (SPEC §4.3): split them from the visible body,
also while streaming, and trim a length-truncated body to a whole sentence."""

from __future__ import annotations

import json
import re
from typing import Any, cast


def trailer_id_list(raw: Any) -> list[str]:
    """The model's trailer ``ids`` as a list of id strings: a list (its str/int items), or a
    single id / range ("3", 3, "3-7"); anything else (float, bool, object) is ignored."""
    if isinstance(raw, list):
        items = cast("list[Any]", raw)
        return [str(i) for i in items if isinstance(i, str | int) and not isinstance(i, bool)]
    if isinstance(raw, str | int) and not isinstance(raw, bool):
        return [str(raw)]
    return []


_FENCE_OPEN = re.compile(r"^```(?:json)?[ \t]*\n?")
_DECODER = json.JSONDecoder()


def _strip_fence(s: str) -> str:
    return _FENCE_OPEN.sub("", s, count=1) if s.startswith("```") else s


def _drop_jsonish_prefix(text: str) -> str:
    """Last resort for a broken header: drop leading lines that look like JSON/fences."""
    lines = text.strip().split("\n")
    while lines and (not lines[0].strip() or lines[0].strip()[0] in '{}"[]`'):
        lines.pop(0)
    return "\n".join(lines).strip()


def parse_header(text: str) -> tuple[dict[str, Any] | None, str]:
    """Split the arbiter's leading JSON header (one line or pretty-printed over several,
    optionally fenced) from the reply body. A header is never returned as body text."""
    s = _strip_fence(text.lstrip())
    if not s.startswith("{"):
        return None, text.strip()
    try:
        header, end = _DECODER.raw_decode(s)
    except json.JSONDecodeError:
        return None, _drop_jsonish_prefix(s)
    rest = re.sub(r"^\s*```[ \t]*", "", s[end:])
    if not isinstance(header, dict):
        return None, rest.strip()
    return cast("dict[str, Any]", header), rest.strip()


TRAILER_KEYS = frozenset({"ids", "aliases"})
# Start of a trailer object anywhere in the text (also pretty-printed: "{\n  \"ids\"").
_TRAILER_OPEN = re.compile(r'\{\s*"(?:ids|aliases)"')
_FENCE_LINE = re.compile(r"^[ \t]*```(?:json|JSON)?[ \t]*$")
_PARTIAL_OPENERS = ('{"ids"', '{"aliases"')


def _line_bounds(text: str, start: int, end: int) -> tuple[int, int, bool]:
    """Widen [start, end) to whole lines when the object stands on lines of its own
    (third value: whether it does)."""
    ls = text.rfind("\n", 0, start) + 1
    le = text.find("\n", end)
    le = len(text) if le < 0 else le
    if text[ls:start].strip() or text[end:le].strip():
        return start, end, False  # shares a line with reply text: cut only the object
    return ls, min(le + 1, len(text)), True


def _is_opening_fence(text: str, line_start: int) -> bool:
    """The line ending just before ``line_start`` is a fence that OPENS a block (an odd
    number of fence lines up to and including it)."""
    prev_end = line_start - 1
    if prev_end < 0:
        return False
    prev_start = text.rfind("\n", 0, prev_end) + 1
    if not _FENCE_LINE.match(text[prev_start:prev_end]):
        return False
    fences = sum(1 for ln in text[:prev_end].split("\n") if _FENCE_LINE.match(ln))
    return fences % 2 == 1


def split_trailer_detail(body: str) -> tuple[dict[str, Any] | None, str, bool]:
    """(trailer, body without it, a dangling/cut-off trailer was dropped).

    Every ``{"ids"…`` / ``{"aliases"…`` object is removed wherever it sits (own line, end of
    a line, mid-body) and its ids/aliases are collected; an undecodable one (cut off by
    max_tokens) is dropped with everything after it. A fence is removed only when it opened
    the trailer (and its closing fence right after it).

    ``aliases`` count only from the LAST trailer object (and not at all when a cut-off one
    follows it): an object earlier in the body may be the model quoting a chat message that
    forged one, and alias feedback writes to the database."""
    trailer: dict[str, Any] = {}
    last_aliases: Any = None
    out: list[str] = []
    pos = 0
    dangling = False
    while True:
        m = _TRAILER_OPEN.search(body, pos)
        if m is None:
            out.append(body[pos:])
            break
        start = m.start()
        try:
            obj, end = _DECODER.raw_decode(body, start)
        except json.JSONDecodeError:
            obj, end = None, -1
        if not isinstance(obj, dict):
            cut = start
            ls = body.rfind("\n", 0, start) + 1
            if not body[ls:start].strip() and _is_opening_fence(body, ls):
                cut = body.rfind("\n", 0, ls - 1) + 1
            out.append(body[pos:cut])
            dangling = True
            break
        found = cast("dict[str, Any]", obj)
        if "ids" in found:
            trailer["ids"] = found["ids"]
        last_aliases = found.get("aliases")
        cut_start, cut_end, own_line = _line_bounds(body, start, end)
        if own_line and _is_opening_fence(body, cut_start):
            fence_start = body.rfind("\n", 0, cut_start - 1) + 1
            nl = body.find("\n", cut_end)
            closing = body[cut_end : len(body) if nl < 0 else nl]
            cut_start = fence_start  # the fence opened the trailer
            if _FENCE_LINE.match(closing):
                cut_end = len(body) if nl < 0 else nl + 1
        out.append(body[pos:cut_start])
        pos = cut_end
    if last_aliases is not None and not dangling:
        trailer["aliases"] = last_aliases
    text = "".join(out)
    # Cutting one object out can join the text around it into another ('{{"ids":1}"ids":2}'):
    # such an assembled object is never a real trailer, but it mustn't reach the channel.
    while _TRAILER_OPEN.search(text):
        _, text, cut_off = split_trailer_detail(text)
        dangling = dangling or cut_off
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return (trailer or None), text, dangling


def split_trailer(body: str) -> tuple[dict[str, Any] | None, str]:
    """Split the arbiter's trailing JSON (``{"ids":[…],"aliases":{…}}``; own line, end of a
    line, fenced or pretty-printed) from the reply body. Trailer objects anywhere in the body
    are cut out and a cut-off one is dropped, so none ever reaches the channel."""
    trailer, text, _ = split_trailer_detail(body)
    return trailer, text


# ---------------------------------------------------------------- control headers in the body
# The arbiter's JSON header belongs on line 1, but a model may put text before it, repeat it, or
# signal need_history after it started to answer. Such an object is never reply text.
CONTROL_KINDS = frozenset({"verdict", "answer", "clarify", "tldr", "summary", "need_history"})
CONTROL_KEYS = frozenset({"kind", "winner", "losers", "key", "why"}) | TRAILER_KEYS
NEED_HISTORY = "need_history"
# The two kinds that matter most, also when the object isn't valid JSON (single quotes, a
# trailing comma).
_LOOSE_CONTROL = re.compile(
    r"\{\s*[\"']?kind[\"']?\s*:\s*[\"']?(need_history|verdict)\b[\"']?[^{}]*\}"
)
_FIRST_KEY = re.compile(r"\{\s*(?:([\"']?)(\w*)([\"']?))?")


def _is_control(obj: Any) -> bool:
    """Exactly our header's shape: a known kind and no key of any other kind of object, so JSON
    a user asked for stays."""
    if not isinstance(obj, dict):
        return False
    found = cast("dict[str, Any]", obj)
    return found.get("kind") in CONTROL_KINDS and CONTROL_KEYS.issuperset(found)


def _may_become_control(tail: str) -> bool:
    """``tail`` starts at a "{" that isn't closed yet: could it still be a control header?"""
    m = _FIRST_KEY.match(tail)
    if m is None or "}" in tail:
        return False
    key, rest = m.group(2) or "", tail[m.end() :].lstrip()
    if m.group(3) or rest:  # the key is complete; "{ key points" is just text
        return key in CONTROL_KEYS and rest[:1] in ("", ":")
    return any(k.startswith(key) for k in CONTROL_KEYS)


def split_control(body: str) -> tuple[list[str], str, int | None]:
    """(kinds of the control headers inside ``body``, the text without them, where in that text
    the first verdict header stood). One that was cut off is dropped with what follows it."""
    kinds: list[str] = []
    out = ""
    verdict_at: int | None = None
    pos = search = 0
    while (start := body.find("{", search)) >= 0:
        end, kind = -1, ""
        try:
            obj, stop = _DECODER.raw_decode(body, start)
            if _is_control(obj):
                end, kind = stop, str(obj["kind"])
        except json.JSONDecodeError:
            if (m := _LOOSE_CONTROL.match(body, start)) is not None:
                end, kind = m.end(), m.group(1)
            elif _may_become_control(body[start:]):
                return kinds, (out + body[pos:start]).strip(), verdict_at
        if end < 0:
            search = start + 1
            continue
        cut_start, cut_end, own_line = _line_bounds(body, start, end)
        if own_line and _is_opening_fence(body, cut_start):
            cut_start = body.rfind("\n", 0, cut_start - 1) + 1
            nl = body.find("\n", cut_end)
            if _FENCE_LINE.match(body[cut_end : len(body) if nl < 0 else nl]):
                cut_end = len(body) if nl < 0 else nl + 1
        cut_start = max(cut_start, pos)
        out += body[pos:cut_start]
        kinds.append(kind)
        if kind == "verdict" and verdict_at is None:
            verdict_at = len(out)
        pos = search = cut_end
    return kinds, out + body[pos:], verdict_at


def visible_partial(body: str) -> str:
    """Body text safe to show while streaming: no trailer (complete or still arriving), and
    nothing from an unfinished object on that may turn out to be a control header (finished
    ones are cut by :func:`split_control`)."""
    text = split_trailer(body)[1]
    for m in re.finditer(r"\{", text):
        if _may_become_control(text[m.start() :]):
            text = text[: m.start()]
            break
    # An object that may become a trailer: the text after the last "{" is (a prefix of)
    # '{"ids"' / '{"aliases"'.
    last = text.rfind("{")
    if last >= 0:
        tail = re.sub(r"\s+", "", text[last:])
        if any(o.startswith(tail) or tail.startswith(o) for o in _PARTIAL_OPENERS):
            text = text[:last]
    # A pretty-printed or fenced block whose closing "}" hasn't arrived yet.
    lines = text.split("\n")
    for idx in range(len(lines) - 1, -1, -1):
        stripped = lines[idx].strip()
        if stripped == "{" or stripped.startswith("`"):  # "`" may be a fence still arriving
            if not any(ln.strip().startswith("}") for ln in lines[idx + 1 :]):
                text = "\n".join(lines[:idx])
            break
    return text.rstrip()


def merge_trailer(
    header: dict[str, Any] | None, trailer: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Header fields first; ids/aliases from the trailer (new format) win over the same
    fields in the header (old single-header format, still accepted)."""
    if not trailer:
        return header
    merged = dict(header or {})
    merged.update({k: v for k, v in trailer.items() if k in TRAILER_KEYS})
    return merged


def header_state(buf: str) -> str:
    """'pending' while the stream may still be inside a leading JSON header, 'complete' once
    the header object has fully arrived, 'none' if the reply has no header."""
    s = buf.lstrip()
    if not s:
        return "pending"
    if s.startswith("`"):
        if len(s) < 8 and "\n" not in s:
            return "pending"
        s = _strip_fence(s)
        if not s:
            return "pending"
    if not s.startswith("{"):
        return "none"
    try:
        _DECODER.raw_decode(s)
    except json.JSONDecodeError:
        return "pending"
    return "complete"


_SENTENCE_END = re.compile(r"[.!?…](?:[\"'”’)\]]*)(?=\s|$)")


def trim_to_sentence(text: str) -> str:
    """Cut a length-truncated reply back to its last complete sentence (never post a
    fragment). Without any sentence end, mark the cut with an ellipsis instead."""
    t = text.rstrip()
    if not t:
        return t
    ends = list(_SENTENCE_END.finditer(t))
    if ends:
        return t[: ends[-1].end()].rstrip()
    return t.rstrip(" ,;:—–-") + "…"
