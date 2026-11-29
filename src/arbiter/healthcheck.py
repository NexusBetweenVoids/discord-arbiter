"""Container healthcheck: healthy when the bot touched its heartbeat file recently.

The bot writes the current unix time to ``HEARTBEAT_PATH`` (default: ``heartbeat`` next to
``DB_PATH``) every 30 s while connected to the Discord gateway.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

MAX_AGE_SECONDS = 180


def heartbeat_path() -> Path:
    explicit = os.environ.get("HEARTBEAT_PATH", "").strip()
    if explicit:
        return Path(explicit)
    db_path = os.environ.get("DB_PATH", "/data/arbiter.sqlite3")
    return Path(db_path).parent / "heartbeat"


def check(
    path: Path, now: float | None = None, max_age: float = MAX_AGE_SECONDS
) -> tuple[bool, str]:
    try:
        raw = path.read_text().strip()
        beat = float(raw)
    except FileNotFoundError:
        return False, f"no heartbeat file at {path}"
    except (OSError, ValueError) as exc:
        return False, f"unreadable heartbeat: {exc}"
    age = (now if now is not None else time.time()) - beat
    if age > max_age:
        return False, f"heartbeat is {age:.0f}s old"
    return True, f"ok ({age:.0f}s)"


def main() -> int:
    ok, msg = check(heartbeat_path())
    print(msg)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
