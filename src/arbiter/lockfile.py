"""Exclusive instance lock: ``arbiter.lock`` next to the database.

The bot holds ``flock(LOCK_EX)`` on it for its whole lifetime (released by the kernel when the
process exits, even on SIGKILL). ``admin restore`` takes it non-blocking and refuses when it
cannot: unlike the heartbeat, this also covers a bot that is running but disconnected from
Discord. ``flock`` works across containers sharing the same bind mount (same host kernel).
"""

from __future__ import annotations

import contextlib
import fcntl
import os
from pathlib import Path

LOCK_NAME = "arbiter.lock"


class LockHeld(RuntimeError):
    """Another process (normally the running bot) holds the instance lock."""


def lock_path(db_path: str | Path) -> Path:
    return Path(db_path).parent / LOCK_NAME


class InstanceLock:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._fd: int | None = None

    def acquire(self) -> InstanceLock:
        """Non-blocking exclusive lock; raises :class:`LockHeld` if taken."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o600)  # also a lock file an older version created as 644
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise LockHeld(f"{self.path} is locked by another process") from exc
        except OSError:
            os.close(fd)
            raise
        with contextlib.suppress(OSError):
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode())
        self._fd = fd
        return self

    def release(self) -> None:
        if self._fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def __enter__(self) -> InstanceLock:
        return self.acquire()

    def __exit__(self, *exc: object) -> None:
        self.release()
