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
