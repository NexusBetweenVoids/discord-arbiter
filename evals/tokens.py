"""Token counting: tiktoken ``o200k_base`` when installed, else ~4 chars/token."""

from __future__ import annotations

from functools import cache
from typing import Any


@cache
def _encoder() -> Any:
    try:
        import tiktoken  # pyright: ignore[reportMissingImports]
    except ImportError:
        return None
    return tiktoken.get_encoding("o200k_base")


def method() -> str:
    return "tiktoken o200k_base" if _encoder() is not None else "estimate (len/4)"


def count(text: str) -> int:
    enc = _encoder()
    if enc is None:
        return len(text) // 4 + 1
    return len(enc.encode(text, disallowed_special=()))


# Claude's tokenizer yields more tokens than either count above. Ratios measured against the
# live API (tl;dr/sel, question/sel, planner): o200k x1.52-1.55, len/4 x1.43-1.48; the low end
# is used so a block never looks safer than it is.
CLAUDE_RATIO = {"tiktoken o200k_base": 1.52, "estimate (len/4)": 1.43}


def claude(n: int) -> int:
    """Estimated Claude-tokenizer count of something :func:`count` counted as ``n``."""
    return round(n * CLAUDE_RATIO[method()])
