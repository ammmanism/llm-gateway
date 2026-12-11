"""Deterministic mock LLM upstream (zero paid API keys).

Mimics OpenAI ``POST /v1/chat/completions`` (JSON + SSE streaming) so the
full gateway stack — circuit breakers, guardrails, cache, telemetry —
runs locally and in CI against ``mock-upstream-primary`` /
``mock-upstream-secondary`` with no external calls.

Fault injection per request via headers:
- ``X-Mock-Fail-Rate: 0.0-1.0`` — probability of an HTTP 503
- ``X-Mock-Delay-Ms: <int>``     — extra latency before responding
- ``X-Mock-Bad-Json: 1``          — 200 with malformed JSON in content

Base latency/name/port come from ``MOCK_BASE_LATENCY_MS`` / ``MOCK_NAME`` /
``MOCK_PORT`` environment variables.
"""

import asyncio
import json
import os
import random
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel

MOCK_NAME = os.environ.get("MOCK_NAME", "mock-primary")
MOCK_MODEL = os.environ.get("MOCK_MODEL", "mock-model")
BASE_LATENCY_MS = float(os.environ.get("MOCK_BASE_LATENCY_MS", "25"))
PORT = int(os.environ.get("MOCK_PORT", "8001"))

app = FastAPI(title=f"Mock Upstream [{MOCK_NAME}]")

_state = {"requests": 0, "started": time.monotonic()}


class ChatMessage(BaseModel):
    role: str = "user"
    content: str = ""


class ChatRequest(BaseModel):
    model: str | None = None
    messages: list[ChatMessage] = []
    stream: bool = False
    max_tokens: int | None = None
    temperature: float | None = None


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes"}


def _last_user_text(req: ChatRequest) -> str:
    for message in reversed(req.messages):
        if message.role == "user" and message.content:
            return message.content
    return req.messages[-1].content if req.messages else ""


def _content_for(req: ChatRequest, headers) -> str:
    if _truthy(headers.get("x-mock-bad-json")):
        return "{not valid json"
    return f"[{MOCK_NAME}] mock response to: {_last_user_text(req)[:200]}"


def _usage(req: ChatRequest, content: str) -> dict:
    prompt = len(_last_user_text(req).split())
    completion = len(content.split())
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


async def _apply_faults(request: Request) -> JSONResponse | None:
    delay_ms = BASE_LATENCY_MS
    raw_delay = request.headers.get("x-mock-delay-ms")
    if raw_delay:
        try:
            delay_ms += max(0.0, float(raw_delay))
        except ValueError:
            pass
    if delay_ms > 0:
        await asyncio.sleep(delay_ms / 1000.0)
    raw_rate = request.headers.get("x-mock-fail-rate")
    if raw_rate:
        try:
            rate = min(1.0, max(0.0, float(raw_rate)))
        except ValueError:
            rate = 0.0
        if random.random() < rate:
            return JSONResponse(
                status_code=503,
                content={
                    "error": {
                        "message": f"mock {MOCK_NAME} injected failure",
                        "type": "mock_failure",
                    }
                },
            )
    return None


@app.get("/health")
async def health():
    return {"status": "ok", "mock": MOCK_NAME, "model": MOCK_MODEL}


@app.get("/metrics")
async def metrics():
    uptime = time.monotonic() - _state["started"]
    body = (
        "# TYPE mock_upstream_requests_total counter\n"
        f'mock_upstream_requests_total{{mock="{MOCK_NAME}"}} {_state["requests"]}\n'
        "# TYPE mock_upstream_uptime_seconds gauge\n"
        f'mock_upstream_uptime_seconds{{mock="{MOCK_NAME}"}} {uptime:.3f}\n'
    )
    return PlainTextResponse(body, media_type="text/plain")


@app.post("/v1/chat/completions")
async def chat_completions(req: ChatRequest, request: Request):
    _state["requests"] += 1
    fault = await _apply_faults(request)
    if fault is not None:
        return fault
    content = _content_for(req, request.headers)
    model = req.model or MOCK_MODEL
    if req.stream:
        return StreamingResponse(
            _sse_stream(model, content, req), media_type="text/event-stream"
        )
    return {
        "id": f"chatcmpl-mock-{MOCK_NAME}",
        "object": "chat.completion",
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": _usage(req, content),
    }


async def _sse_stream(model: str, content: str, req: ChatRequest):
    try:
        words = content.split(" ")
        yield _chunk(model, {"role": "assistant", "content": ""})
        for i, word in enumerate(words):
            piece = ("" if i == 0 else " ") + word
            yield _chunk(model, {"content": piece})
        yield _chunk(model, {}, finish_reason="stop", usage=_usage(req, content))
        yield "data: [DONE]\n\n"
    finally:
        pass  # nothing held across chunks; client abort needs no cleanup here


def _chunk(
    model: str, delta: dict, finish_reason: str | None = None, usage: dict | None = None
) -> str:
    payload = {
        "id": f"chatcmpl-mock-{MOCK_NAME}",
        "object": "chat.completion.chunk",
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if usage is not None:
        payload["usage"] = usage
    return f"data: {json.dumps(payload)}\n\n"


def main() -> None:
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()
