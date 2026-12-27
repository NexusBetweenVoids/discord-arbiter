"""Clarify flow (SPEC §4.5): the one-line question and the registry of open questions."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass

from arbiter import messages as msg

CLARIFY_TTL_SECONDS = 300
CLARIFY_MAX_PENDING = 1000  # hard bound on open clarifying questions (oldest dropped first)
CLARIFY_DEFAULT = msg.CLARIFY_DEFAULT
_LEAD_IN = re.compile(r"(?<=[.!;])\s+")
_THINK = re.compile(r"^(?:\U0001f914\ufe0f?\s*)+")
_THINK_ANY = re.compile(r"\U0001f914\ufe0f?")
# Words that end in "." without ending a sentence ("Bob vs. Kim?", "Dr. Who?").
_ABBREVIATIONS = frozenset(
    {"vs", "v", "dr", "mr", "mrs", "ms", "st", "jr", "sr", "prof", "etc", "approx", "no", "nr"}
)


def _is_sentence_boundary(head: str, rest: str) -> bool:
    """Whether ``head`` (ending in . ! or ;) really ends a lead-in before the question
    ``rest``. Conservative: when in doubt it is not."""
    if len(_THINK.sub("", rest).split()) < 3:
        return False
    if head.endswith(";"):
        return True  # "No dispute here; what should I rule on?"
    if not (rest[:1].isupper() or rest.startswith("\U0001f914")):
        return False
    word = head.rsplit(maxsplit=1)[-1].rstrip(".!") if head.split() else ""
    # "U.S.", "e.g.", "i.e.", a single initial, or a known abbreviation: not a boundary.
    return not ("." in word or len(word) <= 1 or word.lower() in _ABBREVIATIONS)


def _drop_lead_in(question: str) -> str:
    """The question without a lead-in sentence describing the chat, or unchanged."""
    cuts = list(_LEAD_IN.finditer(question))
    for m in reversed(cuts):
        head, rest = question[: m.start()], question[m.end() :]
        if _is_sentence_boundary(head, rest):
            rest = _THINK.sub("", rest).strip()
            # "what should I rule on?" -> "What …", but never "iPhone" -> "IPhone".
            if rest[:1].islower() and not rest[1:2].isupper():
                rest = rest[0].upper() + rest[1:]
            return rest
    return question


def clarify_question(text: str, default: str = CLARIFY_DEFAULT) -> str:
    """A clarify reply is ONE line that is just the question (SPEC §4.5): keep the sentence
    that ends at the first '?' (dropping a lead-in that describes the chat, e.g. "No dispute
    here, just greetings; what should I rule on?"), or fall back to
    ``default``."""
    t = " ".join(text.split())
    q = t.find("?")
    if q < 0:
        return default
    question = _THINK.sub("", t[: q + 1]).strip()
    question = _drop_lead_in(question)
    # Never a second 🤔 inside the kept text ("Hm. 🤔 Which?"): we add exactly one in front.
    question = " ".join(_THINK_ANY.sub(" ", question).split())
    if len(question) < 3 or len(question) > 190:
        return default
    return f"\U0001f914 {question}"


@dataclass(slots=True)
class PendingClarify:
    channel_id: int
    user_id: int
    bot_message_id: int
    original_text: str
    expires_at: float


class ClarifyRegistry:
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._pending: dict[int, PendingClarify] = {}

    def register(self, channel_id: int, user_id: int, bot_message_id: int, text: str) -> None:
        self._gc()
        while len(self._pending) >= CLARIFY_MAX_PENDING:
            self._pending.pop(next(iter(self._pending)))  # insertion order: oldest first
        self._pending[bot_message_id] = PendingClarify(
            channel_id, user_id, bot_message_id, text, self.clock() + CLARIFY_TTL_SECONDS
        )

    def __len__(self) -> int:
        return len(self._pending)

    def peek(self, channel_id: int, user_id: int, reply_to_id: int | None) -> PendingClarify | None:
        if reply_to_id is None:
            return None
        p = self._pending.get(reply_to_id)
        if p is None or p.channel_id != channel_id or p.user_id != user_id:
            return None
        if self.clock() > p.expires_at:
            self._pending.pop(reply_to_id, None)
            return None
        return p

    def consume(
        self, channel_id: int, user_id: int, reply_to_id: int | None
    ) -> PendingClarify | None:
        p = self.peek(channel_id, user_id, reply_to_id)
        if p is not None:
            self._pending.pop(p.bot_message_id, None)
        return p

    def _gc(self) -> None:
        now = self.clock()
        for k in [k for k, v in self._pending.items() if v.expires_at < now]:
            del self._pending[k]


def continue_clarified(original: str, reply: str) -> str:
    original = original.strip()
    return f"{original} — clarification: {reply.strip()}" if original else reply.strip()
