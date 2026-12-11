"""Offline verification for src/gateway/streaming/ (SSE meter + net guards)."""

import asyncio

import httpx
import pytest
from fastapi import FastAPI

from gateway.streaming import (
    ConcurrencyGate,
    MaxBodySizeMiddleware,
    PayloadTooLargeError,
    SSEMeter,
    SSRFBlockedError,
    enforce_content_length,
    validate_upstream_url,
)


def word_tokens(text: str) -> int:
    return len(text.split())


def make_meter(**kw):
    kw.setdefault("token_counter", word_tokens)
    kw.setdefault("pricing", {"test-model": (0.001, 0.002)})
    return SSEMeter(**kw)


@pytest.mark.asyncio
async def test_sse_chunk_passthrough_and_final_telemetry():
    meter = make_meter()
    finals = []

    async def chunks():
        yield "hello "
        yield "brave "
        yield "new world"

    out = [
        c
        async for c in meter.meter_stream(
            chunks(),
            model="test-model",
            prompt_text="say hi there",
            on_final=finals.append,
        )
    ]
    assert out == ["hello ", "brave ", "new world"]  # untouched passthrough
    assert len(finals) == 1 and len(meter.results) == 1
    tele = finals[0]
    assert tele.status == "completed"
    assert tele.prompt_tokens == 3
    assert tele.completion_tokens == 4  # 1 + 1 + 2 words
    assert tele.total_tokens == 7
    assert tele.cost_usd == pytest.approx(3 * 0.001 + 4 * 0.002)
    assert tele.chunks == 3
    assert tele.ttft_ms >= 0 and tele.itl_ms >= 0 and tele.latency_ms >= 0


@pytest.mark.asyncio
async def test_abrupt_disconnect_releases_slot_and_emits_aborted():
    meter = make_meter()
    gate = ConcurrencyGate(max_inflight=1)
    finals = []

    async def chunks():
        yield "first"
        yield "second"
        yield "third"  # pragma: no cover - never reached

    stream = meter.meter_stream(
        chunks(),
        model="test-model",
        prompt_text="hi",
        on_final=finals.append,
        gate=gate,
    )
    first = await anext(stream)
    assert first == "first"
    assert gate.inflight == 1

    await stream.aclose()  # client vanishes mid-stream
    assert gate.inflight == 0  # slot released in finally
    assert len(finals) == 1
    assert finals[0].status == "aborted"
    assert finals[0].completion_tokens == 1
    assert meter.results[0].status == "aborted"


@pytest.mark.asyncio
async def test_cancellation_releases_slot_and_telemetry():
    meter = make_meter()
    gate = ConcurrencyGate(max_inflight=2)
    finals = []

    async def slow_chunks():
        yield "tick"
        await asyncio.sleep(60)
        yield "tock"  # pragma: no cover

    async def consume():
        async for _ in meter.meter_stream(
            slow_chunks(), model="m", prompt_text="p", on_final=finals.append, gate=gate
        ):
            pass

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert gate.inflight == 0
    assert finals and finals[0].status == "aborted"


@pytest.mark.asyncio
async def test_meter_upstream_error_still_emits_and_releases():
    meter = make_meter()
    gate = ConcurrencyGate(max_inflight=1)
    finals = []

    async def failing():
        yield "partial"
        raise RuntimeError("upstream exploded")

    with pytest.raises(RuntimeError, match="upstream exploded"):
        async for _ in meter.meter_stream(
            failing(), model="m", prompt_text="p", on_final=finals.append, gate=gate
        ):
            pass
    assert gate.inflight == 0
    assert finals[0].status == "error"
    assert finals[0].error == "upstream exploded"


@pytest.mark.asyncio
async def test_gate_rejects_when_full():
    gate = ConcurrencyGate(max_inflight=1)
    async with gate.slot():
        with pytest.raises(RuntimeError, match="concurrency limit"):
            async with gate.slot():
                pass  # pragma: no cover
    assert gate.inflight == 0


# --------------------------------------------------------------------- SSRF


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/v1/chat",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "http://192.168.1.1/admin",
        "http://[::1]/",
        "http://localhost:8000/",
        "ftp://api.example.com/file",
        "https://user:pass@api.example.com/v1",
        "gopher://example.com/",
    ],
)
def test_ssrf_blocks_private_and_metadata_targets(url):
    with pytest.raises(SSRFBlockedError):
        validate_upstream_url(url)


def test_ssrf_allowlist_and_local_mock_mode():
    # Explicit allowlist wins, even for a private IP (local mock upstream).
    ok = validate_upstream_url("http://127.0.0.1:9999/mock", allowlist=("127.0.0.1",))
    assert ok.startswith("http://127.0.0.1")
    # allow_private=True is the documented local-mock escape hatch.
    assert validate_upstream_url("http://10.0.0.9/x", allow_private=True)
    # Public DNS name passes with no allowlist configured...
    assert validate_upstream_url("https://api.openai.com/v1")
    # ...but not when an allowlist is configured and does not match.
    with pytest.raises(SSRFBlockedError):
        validate_upstream_url(
            "https://evil.example.com/v1", allowlist=("api.openai.com",)
        )
    assert validate_upstream_url(
        "https://api.openai.com/v1", allowlist=("api.openai.com",)
    )


# ---------------------------------------------------------------- body size


def test_enforce_content_length_413_semantics():
    enforce_content_length({"content-length": "10"}, max_bytes=100)  # no raise
    with pytest.raises(PayloadTooLargeError) as exc:
        enforce_content_length({"content-length": "101"}, max_bytes=100)
    assert exc.value.status_code == 413


@pytest.mark.asyncio
async def test_body_size_middleware_rejects_oversized_requests():
    app = FastAPI()

    @app.post("/echo")
    async def echo():
        return {"ok": True}

    app.add_middleware(MaxBodySizeMiddleware, max_bytes=10)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        big = await client.post("/echo", content=b"x" * 64)
        assert big.status_code == 413
        assert big.json()["error"]["type"] == "payload_too_large"
        small = await client.post("/echo", content=b"hi")
        assert small.status_code == 200
