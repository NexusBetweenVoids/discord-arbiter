"""Supervised background loops (round 12): restart a crashed loop with jittered backoff."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Callable, Coroutine
from typing import Any

log = logging.getLogger(__name__)


# Supervised background loops (heartbeat, backup/maintenance, importer) are restarted after a
# crash with exponential backoff; a loop that ran this long resets the backoff.
SUPERVISOR_BASE_DELAY = 2.0
SUPERVISOR_MAX_DELAY = 300.0
SUPERVISOR_HEALTHY_AFTER = 600.0


async def supervise(
    factory: Callable[[], Coroutine[Any, Any, Any]],
    name: str,
    *,
    sleep: Callable[[float], Coroutine[Any, Any, Any]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
    base: float = SUPERVISOR_BASE_DELAY,
    cap: float = SUPERVISOR_MAX_DELAY,
    healthy_after: float = SUPERVISOR_HEALTHY_AFTER,
) -> None:
    """Run ``factory()`` forever: restart it after an exception or return, with jittered
    exponential backoff (reset once a run lasted ``healthy_after`` s). Cancellation ends it."""
    failures = 0
    while True:
        started = clock()
        try:
            await factory()
            log.error("background loop %s returned unexpectedly; restarting", name)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("background loop %s crashed; restarting", name)
        if clock() - started >= healthy_after:
            failures = 0
        failures += 1
        delay = min(cap, base * 2 ** (failures - 1)) * (0.5 + random.random() / 2)  # noqa: S311
        log.info("restarting %s in %.0fs (crash #%d)", name, delay, failures)
        await sleep(delay)
