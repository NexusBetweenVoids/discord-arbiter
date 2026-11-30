"""Fixtures for the live Discord integration tests. Everything here is skipped unless the
tester-bot environment is configured (see README "Integration tests on a real server")."""

from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

import pytest

from tests.integration.cleanup import run_cleanup
from tests.integration.driver import BotDB, BotDBUnreadable, Driver

REQUIRED = (
    "ARBITER_TEST_TOKEN",
    "ARBITER_TEST_BOT_ID",
    "ARBITER_TEST_CHANNEL_A",
    "ARBITER_TEST_CHANNEL_B",
)


def _configured() -> bool:
    return all(os.environ.get(k) for k in REQUIRED)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if _configured():
        return
    skip = pytest.mark.skip(reason="live integration: set " + ", ".join(REQUIRED))
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope="session", autouse=True)
def discord_cleanup():
    """Clean the test channels after the session, also when scenarios fail (cleanup.py).
    Autouse fixtures don't run for skipped tests, so unconfigured runs never get here.
    Set ARBITER_TEST_NO_CLEANUP=1 to keep the messages for inspection."""
    yield
    if _configured() and not os.environ.get("ARBITER_TEST_NO_CLEANUP"):
        run_cleanup(os.environ["ARBITER_TEST_TOKEN"], bot_id=int(os.environ["ARBITER_TEST_BOT_ID"]))


@pytest.fixture(scope="session")
def run_id() -> str:
    """Unique marker so concurrent/earlier runs never confuse each other."""
    return "r" + secrets.token_hex(3)


@pytest.fixture(scope="session")
def drv() -> Driver:
    d = Driver(os.environ["ARBITER_TEST_TOKEN"], int(os.environ["ARBITER_TEST_BOT_ID"]))
    d.whoami()
    # Without the Message Content intent, Discord returns Arbiter's replies (which never
    # mention the tester) with empty content, and every assertion would fail after a summon.
    flags = int(d.request("GET", "/applications/@me").get("flags", 0))
    if not flags & ((1 << 18) | (1 << 19)):
        pytest.exit(
            "tester bot lacks the Message Content intent (Developer Portal → Bot → "
            "Message Content Intent); Arbiter's replies would read as empty",
            returncode=2,
        )
    return d


@pytest.fixture(scope="session")
def chan_a() -> int:
    return int(os.environ["ARBITER_TEST_CHANNEL_A"])


@pytest.fixture(scope="session")
def chan_b() -> int:
    return int(os.environ["ARBITER_TEST_CHANNEL_B"])


@pytest.fixture(scope="session")
def db() -> BotDB:
    path = os.environ.get("ARBITER_TEST_DB_DIR")
    if not path or not (Path(path) / "arbiter.sqlite3").exists():
        pytest.skip("ARBITER_TEST_DB_DIR (read-only mount of the bot's /data) not set")
    db = BotDB(path)
    try:
        db.check_readable()
    except BotDBUnreadable as exc:
        pytest.skip(f"DB assertions skipped: {exc}")
    return db


@pytest.fixture(scope="session")
def shared() -> dict[str, Any]:
    """State handed between ordered scenarios (e.g. the verdict message of scenario 1)."""
    return {}


class Recorder:
    def __init__(self, path: str | None) -> None:
        self.path = Path(path) if path else None

    def __call__(self, scenario: str, **data: Any) -> None:
        line = {"t": time.time(), "scenario": scenario, **data}
        print(json.dumps(line, ensure_ascii=False))
        if self.path:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(line, ensure_ascii=False) + "\n")


@pytest.fixture(scope="session")
def record() -> Recorder:
    return Recorder(os.environ.get("ARBITER_TEST_REPORT"))


@pytest.fixture(scope="session")
def fresh_context(drv: Driver, chan_a: int, run_id: str):
    """A clean, isolated context: a new public thread under channel A (threads are watched
    automatically and are their own context, SPEC §3.1). Keeps scenarios from seeing each
    other's messages in the 24 h window."""

    def make(name: str) -> int:
        th = drv.create_thread(chan_a, f"arbiter-it {run_id} {name}")
        time.sleep(3.0)  # let Arbiter receive THREAD_CREATE and start watching
        return int(th["id"])

    return make
