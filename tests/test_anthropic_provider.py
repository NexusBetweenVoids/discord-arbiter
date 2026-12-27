"""LLM_PROVIDER=anthropic: config validation, provider selection, request building (model,
effort, no sampling/thinking params, cache_control placement, server-side fallback only on
Opus/Sonnet 5.5), streaming text assembly (thinking ignored), stop reasons, error mapping into
arbiter.resilience, cost computation, and the pipeline's header/trailer parsing on top of it.
The SDK is faked (tests/fakes/anthropic_sdk.py); no live calls."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import anthropic
import httpx2
import pytest
from pydantic import ValidationError

from arbiter import __main__ as entry
from arbiter import prompts, telemetry
from arbiter.anthropic_llm import (
    DEFAULT_ANTHROPIC_MODEL,
    FALLBACK_BETA,
    PRICES,
    THINKING_HEADROOM,
    AnthropicClient,
    build_request,
    translate,
    usage_cost,
)
from arbiter.config import DEFAULT_MODEL, Settings
from arbiter.llm import CallInfo, DeadlineExceeded, LLMError
from arbiter.resilience import CircuitBreaker, ResilientChat, is_provider_failure, is_retryable

from .conftest import CHAN_A
from .fakes.anthropic_sdk import (
    FakeAnthropic,
    Reply,
    connection_error,
    status_error,
    timeout_error,
)
from .test_pipeline import Rec, make, req, seed_dispute, selector_reply

SECRET = "sk-ant-test-0123456789-do-not-print"


def _env(monkeypatch, tmp_path, **env):
    monkeypatch.chdir(tmp_path)
    for k in (
        "LLM_PROVIDER",
        "LLM_API_KEY",
        "ANTHROPIC_API_KEY",
        "LLM_MODEL",
        "SELECTOR_MODEL",
        "LLM_FALLBACK_MODEL",
        "LLM_EFFORT",
        "SELECTOR_EFFORT",
    ):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "a.sqlite3"))
    for k, v in env.items():
        monkeypatch.setenv(k, v)


def client(fake: FakeAnthropic, model: str = "claude-opus-5-5", **kw) -> AnthropicClient:
    return AnthropicClient(api_key="", model=model, client=fake, **kw)


# ---------------------------------------------------------------- config
def test_default_provider_is_openrouter_and_unchanged(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, LLM_API_KEY="x")
    s = Settings()  # type: ignore[call-arg]
    assert s.llm_provider == "openrouter"
    assert s.llm_model == DEFAULT_MODEL and s.effective_selector_model == DEFAULT_MODEL
    assert s.llm_effort == "low" and s.effective_selector_effort == "low"


def test_openrouter_still_requires_llm_api_key(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, ANTHROPIC_API_KEY=SECRET)
    with pytest.raises(ValidationError, match="LLM_PROVIDER=openrouter needs LLM_API_KEY"):
        Settings()  # type: ignore[call-arg]


def test_anthropic_requires_its_key(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, LLM_PROVIDER="Anthropic", LLM_API_KEY=SECRET)
    with pytest.raises(ValidationError, match="LLM_PROVIDER=anthropic needs ANTHROPIC_API_KEY"):
        Settings()  # type: ignore[call-arg]
    monkeypatch.setenv("ANTHROPIC_API_KEY", "  ")  # empty counts as missing
    with pytest.raises(ValidationError, match="needs ANTHROPIC_API_KEY"):
        Settings()  # type: ignore[call-arg]


def test_anthropic_defaults(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, LLM_PROVIDER="anthropic", ANTHROPIC_API_KEY=SECRET, LLM_MODEL="")
    s = Settings()  # type: ignore[call-arg]
    assert s.llm_provider == "anthropic" and s.llm_api_key is None
    assert s.llm_model == DEFAULT_ANTHROPIC_MODEL == "claude-opus-5-6"
    assert s.effective_selector_model == "claude-opus-5-6"
    assert SECRET not in repr(s) and SECRET not in str(s.model_dump())
    monkeypatch.setenv("SELECTOR_MODEL", "claude-haiku-5-5")
    monkeypatch.setenv("LLM_EFFORT", "Medium")
    monkeypatch.setenv("SELECTOR_EFFORT", "low")
    s = Settings()  # type: ignore[call-arg]
    assert s.effective_selector_model == "claude-haiku-5-5"
    assert (s.llm_effort, s.effective_selector_effort) == ("medium", "low")


@pytest.mark.parametrize("var", ["LLM_MODEL", "SELECTOR_MODEL", "LLM_FALLBACK_MODEL"])
def test_anthropic_rejects_openrouter_model_ids(monkeypatch, tmp_path, var):
    _env(monkeypatch, tmp_path, LLM_PROVIDER="anthropic", ANTHROPIC_API_KEY=SECRET)
    monkeypatch.setenv(var, "deepseek/deepseek-v4.1-flash-1017")
    with pytest.raises(ValidationError, match=f"{var} looks like an OpenRouter id"):
        Settings()  # type: ignore[call-arg]


@pytest.mark.parametrize(("var", "value"), [("LLM_EFFORT", "none"), ("SELECTOR_EFFORT", "huge")])
def test_effort_validation(monkeypatch, tmp_path, var, value):
    _env(monkeypatch, tmp_path, LLM_API_KEY="x")
    monkeypatch.setenv(var, value)
    with pytest.raises(ValidationError, match=f"{var} must be one of low, medium, high"):
        Settings()  # type: ignore[call-arg]
    monkeypatch.setenv(var, "")
    assert Settings().llm_effort == "low"  # type: ignore[call-arg]


def test_invalid_provider(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, LLM_API_KEY="x", LLM_PROVIDER="openai")
    with pytest.raises(ValidationError, match="LLM_PROVIDER must be openrouter or anthropic"):
        Settings()  # type: ignore[call-arg]


def test_main_exits_2_with_a_clear_message_and_never_the_key(monkeypatch, tmp_path, caplog):
    _env(monkeypatch, tmp_path, LLM_PROVIDER="anthropic", LLM_API_KEY=SECRET)
    monkeypatch.setattr(entry, "harden_process", lambda: None)
    with caplog.at_level(logging.ERROR):
        assert entry.main() == entry.EXIT_CONFIG
    assert "LLM_PROVIDER=anthropic needs ANTHROPIC_API_KEY" in caplog.text
    assert SECRET not in caplog.text
    # A bad model id with a key set: still exit 2, still no key in the log.
    monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
    monkeypatch.setenv("LLM_MODEL", "anthropic/claude-opus-5-5")
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        assert entry.main() == entry.EXIT_CONFIG
    assert "LLM_MODEL looks like an OpenRouter id" in caplog.text and SECRET not in caplog.text


# ---------------------------------------------------------------- provider selection
async def test_bot_builds_anthropic_clients(monkeypatch, tmp_path):
    from arbiter.bot import ArbiterBot

    _env(
        monkeypatch,
        tmp_path,
        LLM_PROVIDER="anthropic",
        ANTHROPIC_API_KEY=SECRET,
        SELECTOR_MODEL="claude-haiku-5-5",
        LLM_FALLBACK_MODEL="claude-sonnet-5-5",
        LLM_EFFORT="medium",
    )
    b = ArbiterBot(Settings(), db=None)  # type: ignore[call-arg,arg-type]
    try:
        arb, sel, fb = b.arbiter_llm, b.selector_llm, b.fallback_llm
        assert isinstance(arb, AnthropicClient) and isinstance(sel, AnthropicClient)
        assert isinstance(fb, AnthropicClient)
        assert (arb.model, sel.model, fb.model) == (
            "claude-opus-5-6",
            "claude-haiku-5-5",
            "claude-sonnet-5-5",
        )
        assert (arb.effort, sel.effort, fb.effort) == ("medium", "medium", "medium")
        sdk = arb.client
        assert isinstance(sdk, anthropic.AsyncAnthropic)
        assert sdk.max_retries == 0  # arbiter.resilience owns retries
        assert sdk.api_key == SECRET  # explicit key, not ANTHROPIC_AUTH_TOKEN / a profile
        assert sel.client is sdk and fb.client is sdk  # one pool, one key
        assert sel.deadline == b.settings.selector_deadline
        assert b.arbiter_chat.primary is arb and b.arbiter_chat.fallback is fb
        assert b.selector_chat.primary is sel
        assert b.selector_chat.breaker is not b.arbiter_chat.breaker  # different models
    finally:
        await b.selector_llm.aclose()  # not the owner: no-op
        await b.arbiter_llm.aclose()


async def test_bot_keeps_openrouter_by_default(monkeypatch, tmp_path):
    from arbiter.bot import ArbiterBot
    from arbiter.llm import LLMClient

    _env(monkeypatch, tmp_path, LLM_API_KEY="x")
    b = ArbiterBot(Settings(), db=None)  # type: ignore[call-arg,arg-type]
    try:
        assert isinstance(b.arbiter_llm, LLMClient) and isinstance(b.selector_llm, LLMClient)
    finally:
        await b.arbiter_llm.aclose()


# ---------------------------------------------------------------- request building
SYSTEM = prompts.arbiter_system("auto")


def msgs(system: str = SYSTEM, user: str = "data") -> list[dict[str, str]]:
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


@pytest.mark.parametrize(
    "model",
    [
        "claude-opus-5-6",
        "claude-sonnet-5-6",
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-fable-5-2",
        "claude-fable-5-1",
    ],
)
def test_request_opus_sonnet_and_fable_use_server_side_fallback(model):
    beta, kw = build_request(model, msgs(), max_tokens=1200, effort="low")
    assert beta is True
    assert kw["betas"] == [FALLBACK_BETA] == ["server-side-fallback-2026-07-01"]
    assert kw["fallbacks"] == "default"
    assert kw["model"] == model
    assert kw["output_config"] == {"effort": "low"}
    assert kw["max_tokens"] == 1200 + THINKING_HEADROOM


# claude-fable-5 checks that whole ids are matched (it is a prefix of the Fable 5.1/5.2 ids).
@pytest.mark.parametrize(
    "model", ["claude-haiku-5-5", "claude-some-future-model", "claude-fable-5"]
)
def test_request_without_server_side_fallback(model):
    beta, kw = build_request(model, msgs(), max_tokens=400, effort="medium")
    assert beta is False
    assert "betas" not in kw and "fallbacks" not in kw
    assert kw["output_config"] == {"effort": "medium"}


@pytest.mark.parametrize(
    "model",
    [
        "claude-opus-5-6",
        "claude-sonnet-5-6",
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-haiku-5-5",
        "claude-fable-5-2",
    ],
)
def test_request_never_sends_sampling_thinking_or_prefill(model):
    _, kw = build_request(model, msgs(), max_tokens=400, effort="low")
    for banned in ("temperature", "top_p", "top_k", "thinking", "response_format"):
        assert banned not in kw
    assert kw["messages"] == [{"role": "user", "content": "data"}]  # ends on the user turn
    assert set(kw) <= {
        "model",
        "max_tokens",
        "messages",
        "system",
        "output_config",
        "betas",
        "fallbacks",
    }


def test_cache_control_on_the_stable_prefix_only():
    _, kw = build_request("claude-opus-5-5", msgs(), max_tokens=400, effort="low")
    assert kw["system"] == [
        {"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}
    ]
    spicy = prompts.with_personality(SYSTEM, "spicy")
    _, kw = build_request("claude-opus-5-5", msgs(spicy), max_tokens=400, effort="low")
    first, second = kw["system"]
    assert first == {"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}
    assert second == {"type": "text", "text": prompts.PERSONALITY_FRAGMENTS["spicy"]}
    # Every server shares the cached prefix, whatever its personality.
    for name in ("roast", "based"):
        _, other = build_request(
            "claude-opus-5-5",
            msgs(prompts.with_personality(SYSTEM, name)),
            max_tokens=400,
            effort="low",
        )
        assert other["system"][0] == first
    # The chat window is in messages, after the breakpoint.
    assert kw["messages"][0]["content"] == "data"


def test_request_without_system_or_leading_user():
    _, kw = build_request(
        "claude-haiku-5-5", [{"role": "assistant", "content": "x"}], max_tokens=10, effort="low"
    )
    assert "system" not in kw
    assert kw["messages"][0]["role"] == "user"


def test_reasoning_off_asks_for_the_lowest_effort():
    c = client(FakeAnthropic(), effort="high")
    _, kw = c.request(msgs(), max_tokens=100)
    assert kw["output_config"] == {"effort": "high"}
    _, kw = c.request(msgs(), max_tokens=100, reasoning_off=True)
    assert kw["output_config"] == {"effort": "low"}  # thinking can't be disabled


def test_deadlines():
    c = client(FakeAnthropic())
    assert c.deadline_for(1200) == 180  # thinking is always on
    assert c.deadline_for(1200, reasoning_off=True) == 180
    assert client(FakeAnthropic(), deadline=12).deadline_for(1200) == 12


# ---------------------------------------------------------------- streaming
async def test_stream_yields_only_text_and_fills_usage():
    fake = FakeAnthropic(
        [
            Reply(
                text='{"kind":"answer"}\nHello there.',
                input_tokens=100,
                cache_read=900,
                cache_write=0,
                output_tokens=40,
            )
        ]
    )
    info = CallInfo()
    with telemetry.summon("question", 1, 2) as ev:
        chunks = [x async for x in client(fake).stream(msgs(), max_tokens=500, info=info)]
    assert "".join(chunks) == '{"kind":"answer"}\nHello there.'
    assert "pondering" not in "".join(chunks) and "sig" not in "".join(chunks)
    assert len(chunks) > 1
    assert fake.calls[0]["beta"] is True and fake.calls[0]["timeout"] == 30
    assert info.finish_reason == "stop" and not info.truncated
    assert (info.prompt_tokens, info.cached_tokens, info.completion_tokens) == (1000, 900, 40)
    assert info.cache_write_tokens == 0 and info.reasoning_tokens == 12
    want = (100 * 4.0 + 900 * 0.20 + 40 * 20.0) / 1e6
    assert info.cost == pytest.approx(want)
    assert ev.cached_tokens == 900 and ev.cost == pytest.approx(want)
    assert ev.model == "claude-opus-5-5" and ev.llm_calls == 1 and ev.ttft_ms is not None
    assert "cached_tokens=900" in ev.line()
    assert fake.beta.messages.closed == 1  # stream released


async def test_complete_joins_text_and_uses_plain_api_for_haiku():
    fake = FakeAnthropic([Reply(text='{"intent":"verdict"}')])
    info = CallInfo()
    out = await client(fake, "claude-haiku-5-5").complete(
        msgs(), json_mode=True, max_tokens=4000, info=info
    )
    assert out == '{"intent":"verdict"}'
    assert fake.calls[0]["beta"] is False and fake.messages.closed == 1
    assert info.cost == pytest.approx((1000 * 0.10 + 50 * 0.50) / 1e6)


async def test_max_tokens_maps_to_the_truncation_path():
    fake = FakeAnthropic([Reply(text="cut", stop_reason="max_tokens")])
    info = CallInfo()
    assert [x async for x in client(fake).stream(msgs(), info=info)] == ["cut"]
    assert info.finish_reason == "length" and info.truncated


async def test_refusal_is_a_one_line_failure(caplog):
    fake = FakeAnthropic(
        [Reply(text="", stop_reason="refusal", stop_details=SimpleNamespace(category="cyber"))]
    )
    with pytest.raises(LLMError) as exc:
        [x async for x in client(fake).stream(msgs())]
    err = exc.value
    assert err.user_message == "⚠️ The AI declined to answer that one — try rephrasing."
    assert err.kind == "llm_refused"
    assert not is_retryable(err) and not is_provider_failure(err)
    assert "refused (category cyber)" in caplog.text


async def test_refusal_is_not_retried_and_does_not_trip_the_breaker():
    fake = FakeAnthropic([Reply(stop_reason="refusal")], default="never")
    fb = FakeAnthropic(default="fallback answer")
    breaker = CircuitBreaker(threshold=1)
    chat = ResilientChat(
        client(fake),
        fallback=client(fb, "claude-sonnet-5-5"),
        breaker=breaker,
        sleep=_no_sleep,
    )
    with pytest.raises(LLMError, match="declined"):
        [x async for x in chat.stream(msgs())]
    assert len(fake.calls) == 1 and not fb.calls and breaker.state == "closed"


async def test_partial_refusal_after_text_still_fails():
    fake = FakeAnthropic([Reply(text="Some partial answer", stop_reason="refusal")])
    got: list[str] = []
    with pytest.raises(LLMError, match="declined"):
        async for x in client(fake).stream(msgs()):
            got.append(x)
    assert "".join(got) == "Some partial answer"


async def test_server_side_fallback_model_is_reported_and_priced():
    iterations = [
        SimpleNamespace(
            type="message",
            model="claude-opus-5-5",
            input_tokens=1000,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
            output_tokens=0,
        ),
        SimpleNamespace(
            type="fallback_message",
            model="claude-sonnet-5-5",
            input_tokens=1000,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
            output_tokens=50,
        ),
    ]
    fake = FakeAnthropic([Reply(text="ok", model="claude-sonnet-5-5", iterations=iterations)])
    info = CallInfo()
    with telemetry.summon("question", 1, 2) as ev:
        assert [x async for x in client(fake).stream(msgs(), info=info)] == ["ok"]
    assert ev.model == "claude-sonnet-5-5"
    assert info.cost == pytest.approx((1000 * 4.0 + 1000 * 2.0 + 50 * 10.0) / 1e6)


async def test_fable_stream_uses_fallback_beta_and_is_priced():
    fake = FakeAnthropic([Reply(text="ok", model="claude-fable-5-2")])
    info = CallInfo()
    assert [x async for x in client(fake, "claude-fable-5-2").stream(msgs(), info=info)] == ["ok"]
    call = fake.calls[0]
    assert call["beta"] is True
    assert call["betas"] == ["server-side-fallback-2026-07-01"]
    assert call["fallbacks"] == "default"
    assert info.cost == pytest.approx((1000 * 8.0 + 50 * 40.0) / 1e6)


async def test_hard_deadline():
    fake = FakeAnthropic([Reply(text="slow", hang=True)])
    with pytest.raises(LLMError) as exc:
        [x async for x in client(fake, deadline=0.2).stream(msgs())]
    assert isinstance(exc.value.__cause__, DeadlineExceeded) and exc.value.kind == "llm_timeout"
    assert is_provider_failure(exc.value) and not is_retryable(exc.value)
    assert fake.beta.messages.closed == 1


async def test_consumer_closing_early_releases_the_stream():
    fake = FakeAnthropic([Reply(text="x" * 60)])
    info = CallInfo()
    with telemetry.summon("question", 1, 2) as ev:
        gen = client(fake).stream(msgs(), info=info)
        assert await anext(gen)
        await gen.aclose()
    assert fake.beta.messages.closed == 1 and ev.llm_calls == 1


async def test_aclose_and_warm_up_without_own_pool():
    fake = FakeAnthropic()
    c = client(fake)
    assert await c.warm_up() is False  # shared/injected client: nothing of its own to warm
    await c.aclose()
    assert not fake.closed  # not the owner


async def test_owned_client_lifecycle(monkeypatch):
    c = AnthropicClient(api_key="k", model="claude-opus-5-5")
    seen = []

    async def fake_request(method, url, **kw):
        seen.append((method, url))

    monkeypatch.setattr(c._http, "request", fake_request)
    assert await c.warm_up() is True
    assert seen == [("HEAD", "https://api.anthropic.com")]

    async def failing(*a, **k):
        raise OSError("dns")

    monkeypatch.setattr(c._http, "request", failing)
    assert await c.warm_up() is False
    await c.aclose()


# ---------------------------------------------------------------- errors -> resilience
async def _no_sleep(_s):
    return None


@pytest.mark.parametrize(
    ("exc", "kind", "retryable", "provider"),
    [
        (status_error(anthropic.RateLimitError, 429), "llm_rate_limited", True, True),
        (status_error(anthropic.InternalServerError, 500), "llm_http_500", True, True),
        (status_error(anthropic.OverloadedError, 529), "llm_http_529", True, True),
        (status_error(anthropic.BadRequestError, 400), "llm_http_400", False, False),
        (status_error(anthropic.AuthenticationError, 401), "llm_auth", False, False),
        (status_error(anthropic.PermissionDeniedError, 403), "llm_auth", False, False),
        (status_error(anthropic.NotFoundError, 404), "llm_http_404", False, True),
        (connection_error(), "llm_unreachable", True, True),
        (timeout_error(), "llm_timeout", False, True),
    ],
)
async def test_error_mapping(exc, kind, retryable, provider):
    fake = FakeAnthropic([Reply(error=exc)])
    with pytest.raises(LLMError) as got:
        [x async for x in client(fake).stream(msgs())]
    err = got.value
    assert err.__cause__ is exc and err.kind == kind
    assert is_retryable(err) is retryable and is_provider_failure(err) is provider


def test_translate_unexpected_and_validation_errors():
    assert translate(ValueError("x")).kind == "llm_unexpected"
    bad = anthropic.APIResponseValidationError(
        response=status_error(anthropic.InternalServerError, 200).response, body=None
    )
    err = translate(bad)  # status 200 but garbage: same classification as the openai SDK's
    assert err.user_message == "⚠️ The AI provider had an error — try again."


async def test_retry_once_before_output_then_answer():
    fake = FakeAnthropic(
        [Reply(error=status_error(anthropic.OverloadedError, 529)), Reply(text="fine")]
    )
    chat = ResilientChat(client(fake), retries=1, sleep=_no_sleep)
    assert [x async for x in chat.stream(msgs())] == ["fine"]
    assert len(fake.calls) == 2


async def test_retry_after_header_is_honoured():
    slept: list[float] = []

    async def sleep(s):
        slept.append(s)

    fake = FakeAnthropic(
        [
            Reply(error=status_error(anthropic.RateLimitError, 429, {"retry-after": "3"})),
            Reply(text="ok"),
        ]
    )
    chat = ResilientChat(client(fake), retries=1, sleep=sleep, rand=lambda: 0.0)
    assert await chat.complete(msgs()) == "ok"
    assert slept == [3.0]


async def test_fallback_model_on_provider_failure_and_not_on_400():
    err500 = status_error(anthropic.InternalServerError, 500)
    fake = FakeAnthropic(default=Reply(error=err500))
    fb = FakeAnthropic(default="from sonnet")
    chat = ResilientChat(
        client(fake), fallback=client(fb, "claude-sonnet-5-5"), retries=1, sleep=_no_sleep
    )
    assert "".join([x async for x in chat.stream(msgs())]) == "from sonnet"
    assert len(fake.calls) == 2 and fb.calls[0]["model"] == "claude-sonnet-5-5"
    assert chat.fallback_use.count == 1

    fake = FakeAnthropic(default=Reply(error=status_error(anthropic.BadRequestError, 400)))
    fb = FakeAnthropic(default="never")
    chat = ResilientChat(client(fake), fallback=client(fb, "claude-sonnet-5-5"), sleep=_no_sleep)
    with pytest.raises(LLMError):
        await chat.complete(msgs())
    assert len(fake.calls) == 1 and not fb.calls


async def test_no_retry_after_output_started():
    fake = FakeAnthropic(
        [Reply(text="abcdefghijkl", chunk=3, error=connection_error(), raise_at=2)],
        default="never",
    )
    chat = ResilientChat(client(fake), retries=1, sleep=_no_sleep)
    got: list[str] = []
    with pytest.raises(LLMError):
        async for x in chat.stream(msgs()):
            got.append(x)
    assert got == ["abc", "def"] and len(fake.calls) == 1


async def test_breaker_opens_on_repeated_provider_failures():
    fake = FakeAnthropic(default=Reply(error=connection_error()))
    breaker = CircuitBreaker(threshold=2)
    chat = ResilientChat(client(fake), breaker=breaker, retries=0, sleep=_no_sleep)
    for _ in range(2):
        with pytest.raises(LLMError):
            await chat.complete(msgs())
    assert breaker.state == "open"
    with pytest.raises(LLMError, match="failing right now"):
        await chat.complete(msgs())
    assert len(fake.calls) == 2


# ---------------------------------------------------------------- cost
def test_price_table():
    assert set(PRICES) == {
        "claude-opus-5-6",
        "claude-sonnet-5-6",
        # targets of the server-side refusal fallback
        "claude-opus-5",
        "claude-opus-4-8",
        "claude-sonnet-5",
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-haiku-5-5",
        "claude-fable-5-2",
        "claude-fable-5-1",
    }
    u = SimpleNamespace(
        input_tokens=1_000_000,
        cache_read_input_tokens=1_000_000,
        cache_creation_input_tokens=1_000_000,
        output_tokens=1_000_000,
    )
    for opus in ("claude-opus-5-6", "claude-opus-5-5"):
        assert usage_cost(opus, u) == pytest.approx(4 + 0.20 + 5 + 20)
    for sonnet in ("claude-sonnet-5-6", "claude-sonnet-5-5"):
        assert usage_cost(sonnet, u) == pytest.approx(2 + 0.10 + 2.5 + 10)
    for old_opus in ("claude-opus-5", "claude-opus-4-8"):
        assert usage_cost(old_opus, u) == pytest.approx(5 + 0.50 + 6.25 + 25)
    assert usage_cost("claude-sonnet-5", u) == pytest.approx(2 + 0.20 + 2.5 + 10)
    # Fable: cache reads 0.025x input, cache writes 1.25x input, no long-context card.
    assert usage_cost("claude-fable-5-2", u) == pytest.approx(8 + 0.20 + 10 + 40)
    assert usage_cost("claude-fable-5-1", u) == pytest.approx(10 + 0.25 + 12.5 + 50)
    # 3M prompt tokens: Haiku's long-context card ($0.50 / $2.50, cache reads 0.1x).
    assert usage_cost("claude-haiku-5-5", u) == pytest.approx(0.50 + 0.05 + 0.625 + 2.50)
    small = SimpleNamespace(
        input_tokens=1000,
        cache_read_input_tokens=0,
        cache_creation_input_tokens=0,
        output_tokens=100,
    )
    assert usage_cost("claude-haiku-5-5", small) == pytest.approx((100 + 50) / 1e6)


def test_unknown_model_cost_is_unknown_not_a_crash():
    u = SimpleNamespace(input_tokens=10, output_tokens=10)
    assert usage_cost("claude-unknown-9", u) is None
    assert usage_cost(None, u) is None
    weird = SimpleNamespace(iterations=[SimpleNamespace(type="compaction")])
    assert usage_cost("claude-opus-5-5", weird) is None


async def test_unknown_model_streams_with_cost_unknown():
    fake = FakeAnthropic([Reply(text="hi")])
    info = CallInfo()
    with telemetry.summon("question", 1, 2) as ev:
        assert [x async for x in client(fake, "claude-next").stream(msgs(), info=info)] == ["hi"]
    assert info.cost is None and ev.cost is None and info.prompt_tokens == 1000


# ---------------------------------------------------------------- pipeline on top
async def test_pipeline_header_and_trailer_parsing_unchanged(db, clock):
    await seed_dispute(db)
    head = json.dumps({"kind": "verdict", "winner": "Kim"})
    body = "⚖️ Kim wins — she linked a source; Bob linked a feeling."
    sdk = FakeAnthropic([Reply(text=f"{head}\n{body}\n" + json.dumps({"ids": [1, 2]}), chunk=5)])
    sel = FakeAnthropic([selector_reply()])
    r = await make(
        db,
        clock,
        sel=client(sel, "claude-haiku-5-5"),
        arbiter=client(sdk),
        selector_skip_messages=0,
    ).run(req(), Rec())
    assert r.kind == "verdict" and r.text == body
    assert '"ids"' not in r.text and '"kind"' not in r.text
    v = await db.last_verdict(CHAN_A)
    assert v is not None and v.winner == "Kim"
    call = sdk.calls[0]
    assert call["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert call["messages"][0]["role"] == "user"
    assert sel.calls[0]["model"] == "claude-haiku-5-5" and sel.calls[0]["beta"] is False


async def test_pipeline_truncated_reply_is_retried_with_lowest_effort(db, clock):
    await seed_dispute(db)
    head = json.dumps({"kind": "verdict", "winner": "Kim"})
    sdk = FakeAnthropic(
        [
            Reply(text=f"{head}\n⚖️ Kim wi", stop_reason="max_tokens"),
            Reply(text=f"{head}\n⚖️ Kim wins — receipts."),
        ]
    )
    r = await make(db, clock, arbiter=client(sdk, effort="medium")).run(req(), Rec())
    assert r.text == "⚖️ Kim wins — receipts."
    assert [c["output_config"]["effort"] for c in sdk.calls] == ["medium", "low"]
    assert sdk.calls[1]["max_tokens"] == 2 * sdk.calls[0]["max_tokens"] - THINKING_HEADROOM


# ---------------------------------------------------------------- review follow-ups
def sse_error(error_type: str) -> anthropic.APIStatusError:
    """What the SDK raises for an SSE `error` event: built on the stream's 200 response."""
    from .fakes.anthropic_sdk import REQUEST

    body = {"type": "error", "error": {"type": error_type, "message": "x"}}
    response = httpx2.Response(200, request=REQUEST)
    return anthropic.AsyncAnthropic(api_key="k")._make_status_error(
        "x", body=body, response=response
    )


@pytest.mark.parametrize(
    ("error_type", "status", "retryable", "provider"),
    [
        ("overloaded_error", 529, True, True),
        ("api_error", 500, True, True),
        ("rate_limit_error", 429, True, True),
        ("invalid_request_error", 400, False, False),
        ("something_new", 502, True, True),
    ],
)
@pytest.mark.parametrize("raise_at", [0, 1])
async def test_mid_stream_error_event_is_classified_by_type(
    error_type, status, retryable, provider, raise_at
):
    exc = sse_error(error_type)
    assert exc.status_code == 200  # the misleading status the SDK reports
    fake = FakeAnthropic([Reply(text="abcdefghijkl", error=exc, raise_at=raise_at)])
    with pytest.raises(LLMError) as got:
        [x async for x in client(fake).stream(msgs())]
    err = got.value
    assert err.kind == ("llm_rate_limited" if status == 429 else f"llm_http_{status}")
    assert is_retryable(err) is retryable and is_provider_failure(err) is provider


async def test_overload_event_before_text_is_retried():
    fake = FakeAnthropic([Reply(error=sse_error("overloaded_error")), Reply(text="fine")])
    chat = ResilientChat(client(fake), retries=1, sleep=_no_sleep)
    assert [x async for x in chat.stream(msgs())] == ["fine"]


@pytest.mark.parametrize(
    ("make_exc", "kind", "retryable"),
    [
        (lambda r: httpx2.ReadTimeout("idle", request=r), "llm_timeout", False),
        (
            lambda r: httpx2.RemoteProtocolError("dropped", request=r),
            "llm_unreachable",
            True,
        ),
    ],
)
async def test_raw_transport_errors_mid_stream(make_exc, kind, retryable):
    from .fakes.anthropic_sdk import REQUEST

    fake = FakeAnthropic([Reply(text="abcdef", chunk=3, error=make_exc(REQUEST), raise_at=1)])
    with pytest.raises(LLMError) as got:
        [x async for x in client(fake).stream(msgs())]
    assert got.value.kind == kind
    assert is_provider_failure(got.value) and is_retryable(got.value) is retryable


def test_openrouter_translate_maps_raw_transport_errors_too():
    from arbiter.llm import _translate

    req_ = httpx2.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    assert _translate(httpx2.ReadTimeout("x", request=req_)).kind == "llm_timeout"
    assert _translate(httpx2.ReadError("x", request=req_)).kind == "llm_unreachable"


async def test_mid_stream_fallback_block_updates_the_model():
    fake = FakeAnthropic([Reply(text="answer", fallback_to="claude-opus-5")])
    with telemetry.summon("question", 1, 2) as ev:
        assert "".join([x async for x in client(fake).stream(msgs())]) == "answer"
    assert ev.model == "claude-opus-5"


async def test_cost_uses_merged_counts_when_the_delta_omits_input():
    fake = FakeAnthropic(
        [Reply(text="hi", input_tokens=1000, cache_read=500, output_tokens=10, delta_input=False)]
    )
    info = CallInfo()
    assert [x async for x in client(fake).stream(msgs(), info=info)] == ["hi"]
    assert info.prompt_tokens == 1500 and info.cached_tokens == 500
    assert info.cost == pytest.approx((1000 * 4.0 + 500 * 0.20 + 10 * 20.0) / 1e6)


async def test_failed_open_is_not_counted_as_a_call():
    fake = FakeAnthropic([Reply(error=status_error(anthropic.InternalServerError, 500))])
    with telemetry.summon("question", 1, 2) as ev, pytest.raises(LLMError):
        [x async for x in client(fake).stream(msgs())]
    assert ev.llm_calls == 0 and fake.beta.messages.closed == 0


async def test_context_window_exceeded_is_not_the_retry_path():
    fake = FakeAnthropic([Reply(text="x", stop_reason="model_context_window_exceeded")])
    info = CallInfo()
    [x async for x in client(fake).stream(msgs(), info=info)]
    assert info.finish_reason == "model_context_window_exceeded" and not info.truncated


def test_ignored_openrouter_settings_are_named_at_start(monkeypatch, tmp_path, caplog):
    from arbiter.anthropic_llm import build_clients

    _env(
        monkeypatch,
        tmp_path,
        LLM_PROVIDER="anthropic",
        ANTHROPIC_API_KEY=SECRET,
        SELECTOR_API_KEY="sk-or-secret-value",
        LLM_FALLBACK_BASE_URL="https://example.com/v1",
    )
    with caplog.at_level(logging.WARNING):
        build_clients(Settings())  # type: ignore[call-arg]
    assert "ignores SELECTOR_API_KEY, LLM_FALLBACK_BASE_URL" in caplog.text
    assert "sk-or-secret-value" not in caplog.text and SECRET not in caplog.text


def test_a_refused_opus_5_6_call_stays_priced_after_its_fallback():
    """usage.iterations of a declined claude-opus-5-6 attempt served by a permitted fallback."""
    for target in ("claude-opus-5-5", "claude-opus-5", "claude-opus-4-8"):
        attempts = [
            SimpleNamespace(type="message", model="claude-opus-5-6", input_tokens=1000),
            SimpleNamespace(
                type="fallback_message", model=target, input_tokens=1000, output_tokens=100
            ),
        ]
        cost = usage_cost("claude-opus-5-6", SimpleNamespace(iterations=attempts))
        assert cost is not None and cost > 0.004
