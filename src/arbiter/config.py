"""Runtime configuration loaded from environment / `.env` (README "Configuration").

Every field must be listed in README.md, `.env.example` and `deploy/compose.yaml`
(enforced by tests/test_docs.py)."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import PrivateAttr, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Pinned exact OpenRouter id (verified against https://openrouter.ai/api/v1/models at build time).
# "DeepSeek V4.1 Flash 1017" is the 2026-10-17 snapshot served by DeepSeek as `deepseek-flash`.
DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash-1017"
# LLM_PROVIDER=anthropic: the Anthropic Messages API directly (arbiter.anthropic_llm).
DEFAULT_ANTHROPIC_MODEL = "claude-opus-5-6"
PROVIDERS = ("openrouter", "anthropic")
DEFAULT_PROVIDER_PREFS = '{"data_collection": "deny"}'


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    discord_token: SecretStr
    dev_guild_id: int | None = None
    # One short welcome per guild (on join, or on its first /watch) — see arbiter.welcome.
    welcome_message: bool = False
    # Comma-separated guild (server) ids the bot works in; empty = every guild (arbiter.allowlist).
    allowed_guild_ids: str = ""
    # Parsed once at validation (_parse_allowed_guilds); read via allowed_guild_id_set.
    _allowed_guilds: frozenset[int] = PrivateAttr(default=frozenset())

    # openrouter (default): any OpenAI-compatible endpoint at LLM_BASE_URL (arbiter.llm);
    # anthropic: the Anthropic API through the official SDK (arbiter.anthropic_llm).
    llm_provider: str = "openrouter"
    llm_base_url: str = "https://openrouter.ai/api/v1"
    # Required with LLM_PROVIDER=openrouter (checked in _provider_settings).
    llm_api_key: SecretStr | None = None
    # Required with LLM_PROVIDER=anthropic.
    anthropic_api_key: SecretStr | None = None
    # Empty = the provider's default: DEFAULT_MODEL (openrouter) / DEFAULT_ANTHROPIC_MODEL.
    llm_model: str = ""
    # Anthropic only: output_config.effort for the arbiter call (and the fallback model) and for
    # the selector / recall planner (empty = LLM_EFFORT). low | medium | high | xhigh | max.
    llm_effort: str = "low"
    selector_effort: str | None = None

    selector_base_url: str | None = None
    selector_api_key: SecretStr | None = None
    selector_model: str | None = None

    # Empty means the default (deny data collection); "{}" sends no provider preferences.
    openrouter_provider_prefs: str = DEFAULT_PROVIDER_PREFS
    llm_timeout_seconds: float = 30
    # The selector (and recall planner) fail fast: no HTTP-level retries and this timeout; the
    # pipeline retries once itself and then falls back (recent window / keyword search).
    selector_timeout_seconds: float = 10
    # OpenRouter `reasoning` control for both calls (see arbiter.llm.reasoning_param):
    # off (default: reasoning disabled), minimal|low|medium|high, a token cap, or "default".
    # Reasoning tokens count against each call's max_tokens budget.
    llm_reasoning: str = "off"
    # --- round 12: resilience ---
    # Hard total seconds per LLM call (keep-alives don't extend it). 0/empty = automatic:
    # 60 s with reasoning off, 180 s with it on, more for large token budgets, at most 110 s
    # (arbiter.llm.CALL_DEADLINE_CAP).
    llm_deadline_seconds: float = 0
    # Optional fallback model for the arbiter call when the primary fails provider-side
    # (5xx/429/timeouts/unreachable — not 400/401/403). Empty = off. Base URL / key default to
    # LLM_BASE_URL / LLM_API_KEY.
    llm_fallback_model: str | None = None
    llm_fallback_base_url: str | None = None
    llm_fallback_api_key: SecretStr | None = None
    # Reasoning control for the fallback (same values as LLM_REASONING). Empty = inherit
    # LLM_REASONING when the fallback is on LLM_BASE_URL or another OpenRouter URL, else none.
    llm_fallback_reasoning: str | None = None
    # Circuit breaker: this many consecutive provider failures within the window make calls
    # fail fast for the cool-off (0 disables it).
    llm_breaker_threshold: int = 5
    llm_breaker_window_seconds: float = 120
    llm_breaker_cooldown_seconds: float = 60
    # Re-register slash commands on every start (normally only when they or the build changed,
    # or once a day).
    force_command_sync: bool = False
    # Startup database check: quick (PRAGMA quick_check, default), full (integrity_check), off.
    db_startup_check: str = "quick"

    context_window_hours: int = 24
    import_full_history: bool = True
    recall_max_tokens: int = 15000
    max_context_tokens: int = 30000
    # The selector (call 1) RUNS when the window exceeds SELECTOR_SKIP_MESSAGES messages OR
    # SELECTOR_SKIP_TOKENS tokens (pipeline.should_skip_selector); it is skipped only when the
    # window is within both limits (<= 100 messages AND <= 10k tokens with the defaults).
    selector_skip_messages: int = 100
    selector_skip_tokens: int = 10000
    # Extra caps on the context of a question. The defaults are larger than any window, so a
    # question gets all of it (CONTEXT_WINDOW_HOURS / MAX_CONTEXT_TOKENS). QUESTION_MAX_MSGS /
    # QUESTION_MAX_TOKENS keep only the newest messages; QUESTION_TONE_MSGS gives a question that
    # looks standalone ("what's the capital of France?") just that many. 100 / 8000 / 10 = the
    # caps used until 2026-12. Large numbers rather than "0 = off", because older images read 0
    # as "no messages at all": the same values are safe when only the image is rolled back.
    question_max_msgs: int = 100000
    question_max_tokens: int = 1000000
    question_tone_msgs: int = 100000
    verdict_cache_minutes: int = 10
    # Proposal (off by default): append a jump link to the single deciding message (picked by
    # the model by short id, built and validated by code) under each verdict.
    evidence_links: bool = False
    # tldr/summary cover the most recent conversation: back from the newest message to the
    # first quiet gap longer than this that nobody replied across (at least the last 30
    # messages, at most the window). A `period` ("last 3 days") is covered whole.
    summary_gap_minutes: int = 90
    # Token ceiling (estimated, ~4 characters each) for the chat a tldr/summary reads. When a
    # period holds more, the newest part is covered and the reply says from when.
    summary_max_tokens: int = 120000
    # Reacting with this emoji on a message in a watched channel summons a judgement anchored
    # at that message (needs the non-privileged Guild Message Reactions intent, added only
    # when enabled).
    reaction_summon: bool = False
    reaction_summon_emoji: str = "⚖️"

    limits_enabled: bool = True
    user_cooldown_seconds: int = 20
    channel_cooldown_seconds: int = 5
    guild_daily_request_cap: int = 200

    db_path: str = "/data/arbiter.sqlite3"
    log_level: str = "INFO"
    # text (default): "ts LEVEL logger: message"; json: one object per line with ts, level,
    # logger, msg and structured fields (README "Operations").
    log_format: str = "text"

    # --- additions beyond SPEC §5 (all optional) ---
    # Timezone used when rendering HH:MM timestamps for the model and in answers.
    display_timezone: str = "UTC"
    # Appeal / Why? buttons under verdict replies (on by default; there is no delete button);
    # they stop working and are removed after VERDICT_BUTTONS_HOURS.
    verdict_buttons: bool = True
    verdict_buttons_hours: float = 24
    # Heartbeat file touched by the bot and checked by `python -m arbiter.healthcheck`.
    heartbeat_path: str | None = None
    # Comma-separated bot user ids whose messages are treated like human ones (integration
    # tester bot). Empty in production.
    trusted_bot_ids: str = ""
    backup_keep: int = 7
    # Optional second copy of every verified nightly backup (e.g. a NAS bind mount). Must exist.
    backup_copy_dir: str | None = None
    # Subfolder of BACKUP_COPY_DIR this instance writes (and prunes) — one per bot instance.
    arbiter_instance: str = "arbiter"
    # Upper bound for `/arbiter cap <value>` (per-guild daily summon cap).
    guild_daily_cap_max: int = 1000
    # /record and /leaderboard for guilds that never ran `/arbiter ledger on|off`.
    ledger_default_enabled: bool = False
    # Reply tone for guilds that never ran `/arbiter personality`: neutral (the original voice),
    # spicy, roast or based (arbiter.personality).
    personality_default: str = "neutral"

    @field_validator(
        "dev_guild_id",
        "selector_base_url",
        "selector_api_key",
        "selector_model",
        "heartbeat_path",
        "backup_copy_dir",
        "llm_fallback_model",
        "llm_fallback_base_url",
        "llm_fallback_api_key",
        "llm_fallback_reasoning",
        "llm_api_key",
        "anthropic_api_key",
        "selector_effort",
        mode="before",
    )
    @classmethod
    def _empty_is_none(cls, v: Any) -> Any:
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @field_validator(
        "llm_deadline_seconds",
        "llm_breaker_threshold",
        "llm_breaker_window_seconds",
        "llm_breaker_cooldown_seconds",
        mode="before",
    )
    @classmethod
    def _empty_resilience_is_default(cls, v: Any, info: Any) -> Any:
        if isinstance(v, str) and not v.strip():
            return cls.model_fields[info.field_name].default
        return v

    @field_validator(
        "llm_deadline_seconds",
        "llm_breaker_threshold",
        "question_max_msgs",
        "question_max_tokens",
        "question_tone_msgs",
    )
    @classmethod
    def _non_negative(cls, v: float) -> float:
        if v < 0:
            raise ValueError("must be >= 0")
        return v

    @field_validator("summary_max_tokens")
    @classmethod
    def _sane_summary_tokens(cls, v: int) -> int:
        if v < 1000:
            raise ValueError("SUMMARY_MAX_TOKENS must be >= 1000")
        return v

    @field_validator("llm_breaker_window_seconds", "llm_breaker_cooldown_seconds")
    @classmethod
    def _positive_seconds(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("must be > 0")
        return v

    @field_validator("force_command_sync", mode="before")
    @classmethod
    def _empty_force_is_false(cls, v: Any) -> Any:
        if isinstance(v, str) and not v.strip():
            return False
        return v

    @field_validator("llm_provider", mode="before")
    @classmethod
    def _valid_provider(cls, v: Any) -> Any:
        v = "openrouter" if v is None or not str(v).strip() else str(v).strip().lower()
        if v not in PROVIDERS:
            raise ValueError("LLM_PROVIDER must be openrouter or anthropic")
        return v

    @field_validator("llm_effort", mode="before")
    @classmethod
    def _valid_effort(cls, v: Any) -> Any:
        from arbiter.anthropic_llm import DEFAULT_EFFORT, validate_effort

        return validate_effort(None if v is None else str(v)) or DEFAULT_EFFORT

    @field_validator("selector_effort")
    @classmethod
    def _valid_selector_effort(cls, v: str | None) -> str | None:
        from arbiter.anthropic_llm import validate_effort

        return validate_effort(v, "SELECTOR_EFFORT")

    @field_validator("llm_model", mode="before")
    @classmethod
    def _strip_model(cls, v: Any) -> Any:
        return "" if v is None else str(v).strip()

    @model_validator(mode="after")
    def _provider_settings(self) -> Self:
        """The provider's key must be set (its value is never echoed), and an Anthropic model id
        must not be an OpenRouter-style ``vendor/model`` id left over from before a switch."""
        if self.llm_provider == "anthropic":
            if self.anthropic_api_key is None:
                raise ValueError("LLM_PROVIDER=anthropic needs ANTHROPIC_API_KEY")
            self.llm_model = self.llm_model or DEFAULT_ANTHROPIC_MODEL
            for name, model in (
                ("LLM_MODEL", self.llm_model),
                ("SELECTOR_MODEL", self.selector_model),
                ("LLM_FALLBACK_MODEL", self.llm_fallback_model),
            ):
                if model and "/" in model:
                    raise ValueError(
                        f"{name} looks like an OpenRouter id; LLM_PROVIDER=anthropic needs an "
                        "Anthropic model id such as claude-opus-5-6 (or leave LLM_MODEL empty)"
                    )
        else:
            if self.llm_api_key is None:
                raise ValueError("LLM_PROVIDER=openrouter needs LLM_API_KEY")
            self.llm_model = self.llm_model or DEFAULT_MODEL
        return self

    @field_validator("db_startup_check", mode="before")
    @classmethod
    def _valid_startup_check(cls, v: Any) -> Any:
        v = "quick" if v is None or not str(v).strip() else str(v).strip().lower()
        if v not in ("quick", "full", "off"):
            raise ValueError("DB_STARTUP_CHECK must be quick, full or off")
        return v

    @field_validator("personality_default", mode="before")
    @classmethod
    def _valid_personality(cls, v: Any) -> Any:
        if v is None or not str(v).strip():
            return "neutral"
        v = str(v).strip().lower()
        if v not in ("neutral", "spicy", "roast", "based"):  # = arbiter.personality.NAMES
            raise ValueError("PERSONALITY_DEFAULT must be neutral, spicy, roast or based")
        return v

    @field_validator("log_format", mode="before")
    @classmethod
    def _valid_log_format(cls, v: Any) -> Any:
        v = "text" if v is None or not str(v).strip() else str(v).strip().lower()
        if v not in ("text", "json"):
            raise ValueError("LOG_FORMAT must be text or json")
        return v

    @field_validator("reaction_summon_emoji", mode="before")
    @classmethod
    def _empty_emoji_is_default(cls, v: Any) -> Any:
        if v is None or (isinstance(v, str) and not v.strip()):
            return "⚖️"
        return v.strip() if isinstance(v, str) else v

    @field_validator("backup_keep", mode="before")
    @classmethod
    def _empty_keep_is_default(cls, v: Any) -> Any:
        if isinstance(v, str) and not v.strip():
            return 7
        return v

    @field_validator("arbiter_instance", mode="before")
    @classmethod
    def _valid_instance(cls, v: Any) -> Any:
        return validate_instance(v)

    @field_validator("guild_daily_cap_max", mode="before")
    @classmethod
    def _empty_cap_max_is_default(cls, v: Any) -> Any:
        if isinstance(v, str) and not v.strip():
            return 1000
        return v

    @field_validator("guild_daily_cap_max")
    @classmethod
    def _positive_cap_max(cls, v: int) -> int:
        if v < 1:
            raise ValueError("GUILD_DAILY_CAP_MAX must be >= 1")
        return v

    @field_validator("trusted_bot_ids")
    @classmethod
    def _valid_trusted_ids(cls, v: str) -> str:
        for part in v.split(","):
            if part.strip() and not re.fullmatch(r"\d+", part.strip()):
                raise ValueError("TRUSTED_BOT_IDS must be comma-separated numeric user ids")
        return v

    @field_validator("allowed_guild_ids", mode="before")
    @classmethod
    def _valid_allowed_guilds(cls, v: Any) -> Any:
        if v is None:
            return ""
        parts = [p.strip() for p in str(v).split(",")]
        for part in parts:
            if part and not re.fullmatch(r"\d{1,20}", part):
                raise ValueError(
                    "ALLOWED_GUILD_IDS must be comma-separated numeric guild (server) ids"
                )
        return ",".join(p for p in parts if p)

    @model_validator(mode="after")
    def _parse_allowed_guilds(self) -> Self:
        self._allowed_guilds = frozenset(int(x) for x in self.allowed_guild_ids.split(",") if x)
        return self

    @field_validator("verdict_buttons_hours", mode="before")
    @classmethod
    def _empty_hours_is_default(cls, v: Any) -> Any:
        if isinstance(v, str) and not v.strip():
            return 24
        return v

    @field_validator("verdict_buttons_hours")
    @classmethod
    def _positive_hours(cls, v: float) -> float:
        if not 0 < v <= 24 * 14:
            raise ValueError("VERDICT_BUTTONS_HOURS must be > 0 and <= 336")
        return v

    @field_validator("display_timezone")
    @classmethod
    def _valid_tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {v!r}") from exc
        return v

    @field_validator("openrouter_provider_prefs")
    @classmethod
    def _valid_prefs(cls, v: str) -> str:
        if not v.strip():
            # Compose passes unset variables as "": never silently drop data-collection deny.
            return DEFAULT_PROVIDER_PREFS
        parsed = json.loads(v)
        if not isinstance(parsed, dict):
            raise ValueError("OPENROUTER_PROVIDER_PREFS must be a JSON object")
        return v

    @property
    def effective_selector_base_url(self) -> str:
        return self.selector_base_url or self.llm_base_url

    @property
    def effective_selector_api_key(self) -> SecretStr:
        return self.selector_api_key or self.openrouter_api_key

    @property
    def effective_selector_model(self) -> str:
        return self.selector_model or self.llm_model

    @property
    def effective_selector_effort(self) -> str:
        return self.selector_effort or self.llm_effort

    @property
    def openrouter_api_key(self) -> SecretStr:
        """LLM_API_KEY (validated present with LLM_PROVIDER=openrouter)."""
        return self.llm_api_key or SecretStr("")

    @property
    def effective_fallback_base_url(self) -> str:
        return self.llm_fallback_base_url or self.llm_base_url

    @property
    def effective_fallback_api_key(self) -> SecretStr:
        return self.llm_fallback_api_key or self.openrouter_api_key

    def endpoint_params(
        self, base_url: str, reasoning_override: str | None = None
    ) -> dict[str, Any]:
        """LLMClient kwargs for a client on ``base_url``. OpenRouter's ``provider`` routing
        object and ``reasoning`` parameter go to LLM_BASE_URL (configured for it) and to
        OpenRouter URLs; another endpoint gets neither (it may reject unknown parameters)
        unless a reasoning value is set for it explicitly."""
        from arbiter.llm import reasoning_param

        native = base_url == self.llm_base_url or is_openrouter(base_url)
        if reasoning_override is not None:
            reasoning = reasoning_param(reasoning_override)
        else:
            reasoning = self.reasoning if native else None
        return {
            "provider_prefs": self.provider_prefs if native else {},
            "reasoning": reasoning,
            "reasoning_control": native or reasoning_override is not None,
            # OpenRouter usage accounting (usage.cost): strictly OpenRouter hosts only.
            "usage_accounting": is_openrouter(base_url),
        }

    @property
    def first_text_deadline(self) -> float | None:
        """How long the arbiter's model may take to its first text before LLM_FALLBACK_MODEL gets
        its turn. None without a fallback, or with an explicit LLM_DEADLINE_SECONDS."""
        from arbiter.llm import FIRST_TEXT_SECONDS

        return (
            FIRST_TEXT_SECONDS
            if self.llm_fallback_model and not self.llm_deadline_seconds
            else None
        )

    @property
    def summon_deadline(self) -> float:
        """The limit of a whole summon: always above that of any one call."""
        from arbiter.llm import SUMMON_MARGIN_SECONDS
        from arbiter.pipeline import SUMMON_DEADLINE_SECONDS

        return max(SUMMON_DEADLINE_SECONDS, self.llm_deadline_seconds + SUMMON_MARGIN_SECONDS)

    @property
    def selector_deadline(self) -> float:
        """The selector falls back to the recent window, so it gets a short hard deadline:
        3x its idle timeout (at least 30 s), never above the arbiter's explicit deadline."""
        d = max(30.0, 3 * self.selector_timeout_seconds)
        return min(d, self.llm_deadline_seconds) if self.llm_deadline_seconds else d

    @field_validator("llm_reasoning", "llm_fallback_reasoning")
    @classmethod
    def _valid_reasoning(cls, v: str | None) -> str | None:
        from arbiter.llm import reasoning_param

        if v is not None:
            reasoning_param(v)  # raises ValueError on garbage
        return v

    @property
    def reasoning(self) -> dict[str, Any] | None:
        from arbiter.llm import reasoning_param

        return reasoning_param(self.llm_reasoning)

    @property
    def provider_prefs(self) -> dict[str, Any]:
        return json.loads(self.openrouter_provider_prefs)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.display_timezone)

    @property
    def effective_heartbeat_path(self) -> Path:
        return Path(self.heartbeat_path or default_heartbeat_path(self.db_path))

    @property
    def backup_dir(self) -> Path:
        return Path(self.db_path).parent / "backups"

    @property
    def backup_copy_path(self) -> Path | None:
        return Path(self.backup_copy_dir) if self.backup_copy_dir else None

    @property
    def trusted_bot_id_set(self) -> frozenset[int]:
        return frozenset(int(x) for x in self.trusted_bot_ids.split(",") if x.strip())

    @property
    def allowed_guild_id_set(self) -> frozenset[int]:
        """ALLOWED_GUILD_IDS; empty = no allowlist (every guild)."""
        return self._allowed_guilds

    def guild_allowed(self, guild_id: int | None) -> bool:
        """True when Arbiter may work in ``guild_id`` (None = a DM: allowed only without an
        allowlist)."""
        allowed = self._allowed_guilds
        return not allowed or (guild_id is not None and guild_id in allowed)


def is_openrouter(base_url: str) -> bool:
    from urllib.parse import urlparse

    host = (urlparse(base_url).hostname or "").lower()
    return host == "openrouter.ai" or host.endswith(".openrouter.ai")


def validate_instance(v: Any) -> str:
    """ARBITER_INSTANCE: a plain folder name (empty = "arbiter")."""
    v = "" if v is None else str(v).strip()
    if not v:
        return "arbiter"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", v):
        raise ValueError("ARBITER_INSTANCE must be a folder name: letters, digits, . _ -")
    return v


def default_heartbeat_path(db_path: str) -> str:
    return str(Path(db_path).parent / "heartbeat")


def build_info() -> tuple[str, str]:
    """Version and git commit baked into the image (falls back to package version)."""
    from arbiter import __version__

    return os.environ.get("ARBITER_VERSION", __version__), os.environ.get("GIT_COMMIT", "unknown")
