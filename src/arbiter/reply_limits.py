"""How long a reply may be: the one place for every line/character cap (SPEC §3.5).

The same :class:`Limits` object is written into the prompt (``prompts.limit_text``), applied to
every streamed partial and enforced on the final text (``output.filter_output``), so the three
can't drift apart. tl;drs and summaries scale with how much was discussed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True, slots=True)
class Limits:
    max_lines: int
    max_chars: int
    # What the model is asked for, when that is less than what is enforced: models overshoot a
    # character count a little, and a reply cut off mid-sentence is worse than a shorter one.
    ask_chars: int | None = None

    @property
    def prompt_chars(self) -> int:
        return self.ask_chars or self.max_chars


VERDICT: Final = Limits(3, 450)
ANSWER: Final = Limits(3, 450)
TLDR: Final = Limits(1, 200)
SUMMARY: Final = Limits(5, 600)
STATUS: Final = Limits(1, 200)

# Estimated tokens of the chat being summarised (window.message_tokens) up to which each size
# applies. A chat message is ~12-30 of them: "short" is up to 50-120 messages, "medium" up to
# 300-800, "long" anything above (a busy day, or several days).
SHORT_TOKENS: Final = 1_500
MEDIUM_TOKENS: Final = 10_000

# The largest stays well under Discord's 2000 characters, leaving room for the one-line note
# about the covered span (messages.summary_cut) and the streaming cursor.
_SCALED: Final[dict[str, tuple[Limits, Limits, Limits]]] = {
    "tldr": (TLDR, Limits(3, 550, 450), Limits(6, 1000, 850)),
    "summary": (SUMMARY, Limits(8, 1100, 950), Limits(12, 1700, 1450)),
}

LIMITS_BY_KIND: Final[dict[str, Limits]] = {
    "verdict": VERDICT,
    "answer": ANSWER,
    "clarify": STATUS,
    "tldr": TLDR,
    "summary": SUMMARY,
    "recall": ANSWER,
    "status": STATUS,
}


def limits_for(kind: str, chat_tokens: int = 0) -> Limits:
    """The caps for a reply of ``kind`` about ``chat_tokens`` (estimated) tokens of chat. Only
    tl;drs and summaries grow; an unknown kind gets the answer caps."""
    sizes = _SCALED.get(kind)
    if sizes is None:
        return LIMITS_BY_KIND.get(kind, ANSWER)
    if chat_tokens <= SHORT_TOKENS:
        return sizes[0]
    return sizes[1] if chat_tokens <= MEDIUM_TOKENS else sizes[2]
