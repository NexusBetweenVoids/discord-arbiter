"""Fake OpenAI-compatible chat completions server for deterministic integration runs.

Run standalone:

    python -m tests.fakes.openai_server --port 8999 --script script.json

``script.json`` is a list of rules, checked in order (first match wins):

    [
      {"match": "context selector", "response": "{\"intent\": \"verdict\", ...}"},
      {"match": "Bob.*pizza", "response": "{\"kind\":\"verdict\",...}\n⚖️ Kim wins — ..."},
      {"response": "{\"kind\":\"answer\",\"winner\":null,\"ids\":[]}\nDefault answer."}
    ]

``match`` is a regex searched in the concatenated messages (system + user). A rule with
``"once": true`` is used only once. Other endpoints:
  GET  /v1/models            -> one fake model
  GET  /_requests            -> JSON list of received request bodies
  POST /_script              -> replace the rules (JSON body as above)
  POST /_reset               -> clear recorded requests
Supports ``stream: true`` (SSE) and optional ``delay`` (seconds), ``finish_reason`` (e.g.
"length") and ``usage`` (a usage object, also sent as a final chunk when the request asks
for ``stream_options.include_usage``) per rule.

Fault injection (round 12), per rule: ``model`` (regex the request's model must match),
``status`` + ``headers`` (e.g. ``{"Retry-After": "2"}``), ``garbage: true`` (HTTP 200 with a
non-JSON body), ``keepalive: true`` (never answers: SSE ``: OPENROUTER PROCESSING`` comments,
or whitespace for non-streaming requests, every ``keepalive_interval`` s) and ``drop_after: n``
(stream n chunks, then abort the connection).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import re
import time
from pathlib import Path
from typing import Any

from aiohttp import web

DEFAULT_RESPONSE = '{"kind":"answer","winner":null,"ids":[]}\nFake answer.'


class FakeOpenAIServer:
    def __init__(self, rules: list[dict[str, Any]] | None = None) -> None:
        self.rules: list[dict[str, Any]] = list(rules or [])
        self.requests: list[dict[str, Any]] = []
        self.app = web.Application()
        self.app.add_routes(
            [
                web.post("/v1/chat/completions", self.chat),
                web.post("/chat/completions", self.chat),
                web.get("/v1/models", self.models),
                web.get("/_requests", self.get_requests),
                web.post("/_script", self.set_script),
                web.post("/_reset", self.reset),
            ]
        )
        self._runner: web.AppRunner | None = None
        self.port: int | None = None

    # ------------------------------------------------------------------ lifecycle
    async def start(self, host: str = "127.0.0.1", port: int = 0) -> str:
        self._runner = web.AppRunner(self.app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, host, port)
        await site.start()
        server = site._server  # noqa: SLF001
        assert server is not None and server.sockets  # noqa: S101
        self.port = server.sockets[0].getsockname()[1]
        return f"http://{host}:{self.port}/v1"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    # ------------------------------------------------------------------ handlers
    def pick(self, body: dict[str, Any]) -> dict[str, Any]:
        text = "\n".join(str(m.get("content", "")) for m in body.get("messages", []))
        for i, rule in enumerate(self.rules):
            pat = rule.get("match")
            model_pat = rule.get("model")
            if model_pat is not None and not re.search(model_pat, str(body.get("model", ""))):
                continue
            if pat is None or re.search(pat, text, re.DOTALL):
                if rule.get("once"):
                    self.rules.pop(i)
                return rule
        return {"response": DEFAULT_RESPONSE}

    async def chat(self, request: web.Request) -> web.StreamResponse:
        body = await request.json()
        self.requests.append(body)
        rule = self.pick(body)
        if rule.get("status"):
            return web.json_response(
                {"error": {"message": rule.get("response", "error")}},
                status=int(rule["status"]),
                headers=rule.get("headers"),
            )
        if rule.get("garbage"):
            return web.Response(
                text="<html>502 Bad Gateway</html>", content_type="application/json"
            )
        if rule.get("keepalive"):
            return await self._keepalive(request, body, float(rule.get("keepalive_interval", 0.1)))
        if rule.get("delay"):
            await asyncio.sleep(float(rule["delay"]))
        content = str(rule.get("response", DEFAULT_RESPONSE))
        finish = str(rule.get("finish_reason", "stop"))
        usage = rule.get("usage") or {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
        model = body.get("model", "fake/model")
        created = int(time.time())
        if not body.get("stream"):
            return web.json_response(
                {
                    "id": "chatcmpl-fake",
                    "object": "chat.completion",
                    "created": created,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": content},
                            "finish_reason": finish,
                        }
                    ],
                    "usage": usage,
                }
            )
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        chunk_size = int(rule.get("chunk", 8))
        chunk_delay = float(rule.get("chunk_delay", 0))
        drop_after = rule.get("drop_after")
        for n, i in enumerate(range(0, len(content), chunk_size)):
            if drop_after is not None and n >= int(drop_after):
                assert request.transport is not None  # noqa: S101
                request.transport.abort()  # connection reset mid-stream
                return resp
            piece = content[i : i + chunk_size]
            event = {
                "id": "chatcmpl-fake",
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
            }
            await resp.write(f"data: {json.dumps(event)}\n\n".encode())
            if chunk_delay:
                await asyncio.sleep(chunk_delay)
        final = {
            "id": "chatcmpl-fake",
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
        }
        await resp.write(f"data: {json.dumps(final)}\n\n".encode())
        if (body.get("stream_options") or {}).get("include_usage"):
            tail = {**final, "choices": [], "usage": usage}
            await resp.write(f"data: {json.dumps(tail)}\n\n".encode())
        await resp.write(b"data: [DONE]\n\n")
        await resp.write_eof()
        return resp

    async def _keepalive(
        self, request: web.Request, body: dict[str, Any], interval: float
    ) -> web.StreamResponse:
        stream = bool(body.get("stream"))
        resp = web.StreamResponse(
            headers={"Content-Type": "text/event-stream" if stream else "application/json"}
        )
        await resp.prepare(request)
        ping = b": OPENROUTER PROCESSING\n\n" if stream else b" "
        with contextlib.suppress(ConnectionError, RuntimeError, asyncio.CancelledError):
            for _ in range(int(120 / interval)):  # bounded: never outlives a test run
                await resp.write(ping)
                await asyncio.sleep(interval)
        return resp

    async def models(self, request: web.Request) -> web.Response:
        return web.json_response(
            {"object": "list", "data": [{"id": "fake/model", "object": "model", "created": 0}]}
        )

    async def get_requests(self, request: web.Request) -> web.Response:
        return web.json_response(self.requests)

    async def set_script(self, request: web.Request) -> web.Response:
        self.rules = list(await request.json())
        return web.json_response({"rules": len(self.rules)})

    async def reset(self, request: web.Request) -> web.Response:
        self.requests.clear()
        return web.json_response({"ok": True})


async def _serve(host: str, port: int, rules: list[dict[str, Any]]) -> None:
    server = FakeOpenAIServer(rules)
    url = await server.start(host, port)
    print(f"Fake OpenAI-compatible server listening on {url} ({len(rules)} rules)", flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        await server.stop()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m tests.fakes.openai_server")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8999)
    p.add_argument("--script", type=Path, help="JSON file with response rules")
    args = p.parse_args(argv)
    rules = json.loads(args.script.read_text()) if args.script else []
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_serve(args.host, args.port, rules))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
