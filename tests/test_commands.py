"""Command helpers: permission checks, status/version text."""

from __future__ import annotations

from types import SimpleNamespace
from zoneinfo import ZoneInfo

from arbiter.commands import (
    can_edit_alias_of,
    can_manage_channels,
    can_manage_server,
    status_text,
    version_text,
)
from arbiter.db import ImportJob, WatchedChannel


def perms(**kw):
    base = {"administrator": False, "manage_channels": False, "manage_guild": False}
    base.update(kw)
    return SimpleNamespace(**base)


def test_permissions():
    assert can_manage_channels(perms(manage_channels=True))
    assert can_manage_channels(perms(administrator=True))
    assert not can_manage_channels(perms(manage_guild=True))
    assert can_manage_server(perms(manage_guild=True))
    assert not can_manage_server(perms(manage_channels=True))
    assert can_edit_alias_of(1, 1, perms())  # self
    assert not can_edit_alias_of(1, 2, perms())
    assert can_edit_alias_of(1, 2, perms(manage_guild=True))


def test_version_text():
    t = version_text("0.2.0", "abcdef1234567890", "deepseek/x", "deepseek/x")
    assert t == "Arbiter 0.2.0 · commit abcdef123456 · model `deepseek/x` · selector same"
    assert "selector `cheap`" in version_text("1", "unknown", "big", "cheap")


def test_status_text():
    w = WatchedChannel(1, 9, None, "channel", "general", True, False, False)
    t = WatchedChannel(2, 9, 1, "thread", "t", True, True, False)
    job = ImportJob(1, 9, 1, "running", 5, 12_345, 1_456_000_000, None, None)
    out = status_text(
        paused=True,
        limits_enabled=True,
        usage=3,
        cap=200,
        model="m",
        selector_model="m",
        channels=[(w, "#general", 20000, job), (t, "#t", 10, None)],
        tz=ZoneInfo("UTC"),
    )
    assert "paused" in out and "Usage today: 3/200" in out
    assert "#general: 20,000 msgs · verdicts off · importing (12k so far, back to Feb 2016)" in out
    assert "1 threads/posts: 10 msgs" in out
    empty = status_text(
        paused=False,
        limits_enabled=False,
        usage=0,
        cap=1,
        model="m",
        selector_model="s",
        channels=[],
        tz=ZoneInfo("UTC"),
    )
    assert "No watched channels" in empty and "selector `s`" in empty
