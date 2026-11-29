"""Entrypoint behaviour: config validation and graceful auth failure."""

from __future__ import annotations

import discord
import pytest

import arbiter
from arbiter import __main__ as entry
from arbiter.config import DEFAULT_MODEL, Settings


def test_version_exposed():
    assert isinstance(arbiter.__version__, str) and arbiter.__version__


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # avoid picking up a developer's real .env
    monkeypatch.setenv("DISCORD_TOKEN", "test-placeholder")
    monkeypatch.setenv("LLM_API_KEY", "test-placeholder")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "data" / "arbiter.sqlite3"))
    return tmp_path


def test_main_reports_missing_config(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    assert entry.main() == entry.EXIT_CONFIG


def test_main_runs_bot_with_valid_config(env, monkeypatch):
    seen = {}

    async def fake_run(settings):
        seen["model"] = settings.llm_model
        return 0

    monkeypatch.setattr(entry, "run_bot", fake_run)
    assert entry.main() == 0
    assert seen["model"] == DEFAULT_MODEL


def test_login_failure_is_graceful(env, monkeypatch, caplog):
    async def fake_start(self, token, *, reconnect=True):
        raise discord.LoginFailure("Improper token has been passed.")

    monkeypatch.setattr(discord.Client, "start", fake_start)
    assert entry.main() == entry.EXIT_AUTH
    assert "Discord rejected DISCORD_TOKEN" in caplog.text
    assert "Traceback" not in caplog.text
    assert (env / "data" / "arbiter.sqlite3").exists()  # DB opened & migrated before login


def test_unwritable_db_is_graceful(env, monkeypatch, caplog):
    monkeypatch.setenv("DB_PATH", "/proc/arbiter/nope.sqlite3")
    assert entry.main() == entry.EXIT_STORAGE
    assert "Cannot open database" in caplog.text


def test_settings_defaults_and_empty_values(env, monkeypatch):
    for k in (
        "DEV_GUILD_ID",
        "SELECTOR_BASE_URL",
        "SELECTOR_API_KEY",
        "SELECTOR_MODEL",
        "HEARTBEAT_PATH",
    ):
        monkeypatch.setenv(k, "")
    s = Settings()  # type: ignore[call-arg]
    assert s.dev_guild_id is None
    assert s.effective_selector_model == s.llm_model == DEFAULT_MODEL
    assert s.effective_selector_base_url == "https://openrouter.ai/api/v1"
    assert s.effective_selector_api_key.get_secret_value() == "test-placeholder"
    assert s.provider_prefs == {"data_collection": "deny"}
    assert s.effective_heartbeat_path == env / "data" / "heartbeat"
    assert (s.selector_skip_messages, s.selector_skip_tokens) == (100, 10000)
    assert s.trusted_bot_id_set == frozenset()


def test_settings_validation(env, monkeypatch):
    from pydantic import ValidationError

    monkeypatch.setenv("TRUSTED_BOT_IDS", "1, 2")
    assert Settings().trusted_bot_id_set == {1, 2}  # type: ignore[call-arg]
    monkeypatch.setenv("DISPLAY_TIMEZONE", "Mars/Olympus")
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]
    monkeypatch.setenv("DISPLAY_TIMEZONE", "Europe/Amsterdam")
    monkeypatch.setenv("OPENROUTER_PROVIDER_PREFS", "[1]")
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]
    monkeypatch.setenv("OPENROUTER_PROVIDER_PREFS", "")  # compose passes unset vars as ""
    assert Settings().provider_prefs == {"data_collection": "deny"}  # type: ignore[call-arg]
    monkeypatch.setenv("OPENROUTER_PROVIDER_PREFS", "{}")
    assert Settings().provider_prefs == {}  # type: ignore[call-arg]
    for k in ("LLM_TIMEOUT_SECONDS", "DEV_GUILD_ID", "SELECTOR_API_KEY"):
        monkeypatch.setenv(k, "" if k != "LLM_TIMEOUT_SECONDS" else "30")
    Settings()  # type: ignore[call-arg]  # the compose defaults parse


def test_intents():
    from arbiter.bot import make_intents

    i = make_intents()
    assert i.message_content and i.members and i.guilds and i.guild_messages


def test_bot_constructs_and_registers_all_commands(env):
    from arbiter.bot import ArbiterBot

    bot = ArbiterBot(Settings(), db=None)  # type: ignore[call-arg,arg-type]
    names = {c.qualified_name for c in bot.tree.walk_commands()}
    expected = {
        "ask",
        "appeal",
        "tldr",
        "tldr-private",
        "summarize",
        "summarize-private",
        "recall",
        "aliases list",
        "alias set",
        "alias remove",
        "alias ignore",
        "watch",
        "unwatch",
        "arbiter status",
        "arbiter cap",
        "arbiter pause",
        "arbiter resume",
        "arbiter verdicts",
        "version",
    }
    assert expected <= names
    assert bot.allowed_mentions.everyone is False and bot.allowed_mentions.users is False


def test_llm_reasoning_setting(env, monkeypatch):
    from pydantic import ValidationError

    assert Settings().reasoning == {"effort": "none"}  # type: ignore[call-arg]  # default off
    monkeypatch.setenv("LLM_REASONING", "minimal")
    assert Settings().reasoning == {"effort": "minimal", "exclude": True}  # type: ignore[call-arg]
    monkeypatch.setenv("LLM_REASONING", "512")
    assert Settings().reasoning == {"max_tokens": 512, "exclude": True}  # type: ignore[call-arg]
    monkeypatch.setenv("LLM_REASONING", "default")
    assert Settings().reasoning is None  # type: ignore[call-arg]
    monkeypatch.setenv("LLM_REASONING", "very much")
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]
