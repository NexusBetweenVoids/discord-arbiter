"""Command helpers: permission checks, status/version text."""

from __future__ import annotations

from types import SimpleNamespace

from arbiter.commands import (
    can_edit_alias_of,
    can_manage_channels,
    can_manage_server,
    version_text,
)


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
