"""Runtime configuration loaded from environment / `.env` (see docs/SPEC.md §5)."""

from __future__ import annotations

import os

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    discord_token: SecretStr
    dev_guild_id: int | None = None

    llm_base_url: str = "https://openrouter.ai/api/v1"
    llm_api_key: SecretStr
    # Exact DeepSeek "flash" id is pinned and verified on OpenRouter at build time.
    llm_model: str = ""

    selector_base_url: str | None = None
    selector_api_key: SecretStr | None = None
    selector_model: str | None = None

    openrouter_provider_prefs: str = '{"data_collection": "deny"}'
    llm_timeout_seconds: float = 30

    context_window_hours: int = 24
    import_full_history: bool = True
    recall_max_tokens: int = 15000
    max_context_tokens: int = 30000
    selector_skip_messages: int = 100
    selector_skip_tokens: int = 10000
    verdict_cache_minutes: int = 10

    limits_enabled: bool = True
    user_cooldown_seconds: int = 20
    channel_cooldown_seconds: int = 5
    guild_daily_request_cap: int = 200

    db_path: str = "/data/arbiter.sqlite3"
    log_level: str = "INFO"

    @property
    def effective_selector_base_url(self) -> str:
        return self.selector_base_url or self.llm_base_url

    @property
    def effective_selector_api_key(self) -> SecretStr:
        return self.selector_api_key or self.llm_api_key

    @property
    def effective_selector_model(self) -> str:
        return self.selector_model or self.llm_model


def build_info() -> tuple[str, str]:
    """Version and git commit baked into the image (falls back to package version)."""
    from arbiter import __version__

    return os.environ.get("ARBITER_VERSION", __version__), os.environ.get("GIT_COMMIT", "unknown")
