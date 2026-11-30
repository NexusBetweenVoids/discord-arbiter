"""LLMClient against the fake OpenAI-compatible HTTP server (tests/fakes/openai_server.py)."""

from __future__ import annotations

import logging

import pytest

from arbiter.llm import CallInfo, LLMClient, LLMError, reasoning_param

from .fakes.openai_server import FakeOpenAIServer


@pytest.fixture
async def server():
    srv = FakeOpenAIServer(
        [
            {"match": "slow", "response": "late", "delay": 0.6},
            {"match": "boom", "status": 500, "response": "upstream exploded"},
            {"match": "selector", "response": '{"intent":"question"}'},
            {"response": '{"kind":"answer"}\nHello from the fake server.'},
        ]
    )
    url = await srv.start()
    srv.url = url
    yield srv
    await srv.stop()


def client(url, **kw):
    return LLMClient(
        base_url=url,
        api_key="test-key",
        model="fake/model",
        provider_prefs={"data_collection": "deny"},
        **kw,
    )


async def test_complete_sends_temperature_zero_and_provider_prefs(server):
    c = client(server.url)
    out = await c.complete([{"role": "system", "content": "selector"}], json_mode=True)
    assert out == '{"intent":"question"}'
    body = server.requests[-1]
    assert body["temperature"] == 0
    assert body["provider"] == {"data_collection": "deny"}
    assert body["response_format"] == {"type": "json_object"}
    assert body["model"] == "fake/model"
    await c.aclose()


async def test_stream(server):
    c = client(server.url)
    chunks = [x async for x in c.stream([{"role": "user", "content": "hi"}])]
    assert len(chunks) > 1
    assert "".join(chunks) == '{"kind":"answer"}\nHello from the fake server.'
    assert server.requests[-1]["stream"] is True
    await c.aclose()


async def test_persistent_client_reused(server):
    c = client(server.url)
    first = c._client  # noqa: SLF001
    await c.complete([{"role": "user", "content": "a"}])
    await c.complete([{"role": "user", "content": "b"}])
    assert c._client is first  # noqa: SLF001
    await c.aclose()


async def test_timeout_maps_to_one_line_error(server):
    c = client(server.url, timeout=0.3)
    with pytest.raises(LLMError) as exc:
        await c.complete([{"role": "user", "content": "slow"}])
    assert exc.value.user_message == "⚠️ The AI provider timed out — try again."
    await c.aclose()


async def test_http_error_maps_to_one_line_error(server):
    c = client(server.url)
    with pytest.raises(LLMError) as exc:
        await c.complete([{"role": "user", "content": "boom"}])
    assert "\n" not in exc.value.user_message and exc.value.user_message.startswith("⚠️")
    with pytest.raises(LLMError):
        _ = [x async for x in c.stream([{"role": "user", "content": "boom"}])]
    await c.aclose()


async def test_no_provider_prefs_means_no_extra_body(server):
    c = LLMClient(base_url=server.url, api_key="k", model="m", provider_prefs={})
    await c.complete([{"role": "user", "content": "x"}])
    assert "provider" not in server.requests[-1]
    await c.aclose()


async def test_server_script_endpoint(server):
    import aiohttp

    async with aiohttp.ClientSession() as s:
        async with s.post(
            server.url.replace("/v1", "/_script"), json=[{"response": "scripted"}]
        ) as r:
            assert (await r.json())["rules"] == 1
        async with s.get(server.url + "/models") as r:
            assert (await r.json())["data"][0]["id"] == "fake/model"
    c = client(server.url)
    assert await c.complete([{"role": "user", "content": "x"}]) == "scripted"
    await c.aclose()


async def test_pipeline_end_to_end_over_http(db, clock):
    """Real LLMClient + Pipeline against the scripted fake server (example_script.json)."""
    import json
    from pathlib import Path

    from arbiter.pipeline import Pipeline, PipelineConfig, SummonRequest

    from .conftest import CHAN_A, GUILD, NOW, msg

    rules = json.loads((Path(__file__).parent / "fakes" / "example_script.json").read_text())
    srv = FakeOpenAIServer(rules)
    url = await srv.start()
    await db.watch_channel(CHAN_A, GUILD)
    await db.insert_messages(
        [
            msg("pineapple on pizza is great", author=1, name="Kim", t=NOW - 60, id=1),
            msg("pineapple is a crime", author=2, name="Bob", t=NOW - 30, id=2),
        ]
    )
    llm = client(url)
    p = Pipeline(db, PipelineConfig(), selector=llm, arbiter=llm, clock=clock)

    class P:
        async def status(self, t):
            pass

        async def partial(self, t):
            pass

    r = await p.run(SummonRequest(GUILD, CHAN_A, 2, "Bob", "who's right?"), P())
    assert r.kind == "verdict" and r.text.startswith("⚖️ Kim wins")
    assert srv.requests[-1]["stream"] is True and srv.requests[-1]["temperature"] == 0
    await llm.aclose()
    await srv.stop()


# ---------------------------------------------------------------- reasoning control / usage
@pytest.mark.parametrize(
    "value,expected",
    [
        ("off", {"effort": "none"}),
        ("", {"effort": "none"}),
        ("minimal", {"effort": "minimal", "exclude": True}),
        ("LOW", {"effort": "low", "exclude": True}),
        ("256", {"max_tokens": 256, "exclude": True}),
        ("default", None),
    ],
)
def test_reasoning_param(value, expected):
    assert reasoning_param(value) == expected


def test_reasoning_param_rejects_garbage():
    with pytest.raises(ValueError):
        reasoning_param("lots")


async def test_reasoning_is_sent_and_can_be_forced_off(server):
    c = client(server.url, reasoning={"effort": "low", "exclude": True})
    await c.complete([{"role": "user", "content": "a"}])
    assert server.requests[-1]["reasoning"] == {"effort": "low", "exclude": True}
    await c.complete([{"role": "user", "content": "a"}], reasoning_off=True)
    assert server.requests[-1]["reasoning"] == {"effort": "none"}
    _ = [x async for x in c.stream([{"role": "user", "content": "a"}], reasoning_off=True)]
    assert server.requests[-1]["reasoning"] == {"effort": "none"}
    assert server.requests[-1]["stream_options"] == {"include_usage": True}
    await c.aclose()
    d = client(server.url, reasoning=None)
    await d.complete([{"role": "user", "content": "a"}])
    assert "reasoning" not in server.requests[-1]
    await d.aclose()


LENGTH_USAGE = {
    "prompt_tokens": 9000,
    "completion_tokens": 350,
    "total_tokens": 9350,
    "completion_tokens_details": {"reasoning_tokens": 330},
}


async def test_finish_reason_and_usage_reported_and_logged(caplog):
    srv = FakeOpenAIServer(
        [
            {
                "response": "Sol's strongest point was",
                "finish_reason": "length",
                "usage": LENGTH_USAGE,
            }
        ]
    )
    url = await srv.start()
    c = client(url)
    caplog.set_level(logging.DEBUG, logger="arbiter.llm")
    info = CallInfo()
    await c.complete([{"role": "user", "content": "x"}], info=info)
    assert info.finish_reason == "length" and info.truncated
    assert (info.prompt_tokens, info.completion_tokens, info.reasoning_tokens) == (9000, 350, 330)
    sinfo = CallInfo()
    text = "".join([x async for x in c.stream([{"role": "user", "content": "x"}], info=sinfo)])
    assert text == "Sol's strongest point was"
    assert sinfo.finish_reason == "length" and sinfo.reasoning_tokens == 330
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2 and all("finish_reason=length" in r.getMessage() for r in warnings)
    assert any("reasoning=330" in r.getMessage() for r in caplog.records if r.levelno == 10)
    # never any message content in these log lines
    assert not any("strongest" in r.getMessage() for r in caplog.records)
    await c.aclose()
    await srv.stop()
