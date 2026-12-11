"""Streaming SSE metering with disconnect-safe cleanup.

``SSEMeter.meter_stream`` passes chunks through untouched while metering
prompt/completion tokens, final USD cost, TTFT (time to first token) and
ITL (mean inter-token latency = generation span / completion tokens).
Telemetry is emitted **exactly once from a ``finally:`` block** and the
in-flight concurrency slot is released there too, so an abrupt client
abort (generator close / task cancellation) still produces clean final
telemetry with ``status="aborted"`` instead of leaking the slot.
"""

import asyncio
import logging
import time
from collections.abc import AsyncIterable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

TokenCounter = Callable[[str], int]
CostFn = Callable[[str, int, int], float]


def approx_tokens(text: str) -> int:
    """Deterministic fallback estimator (~4 chars/token); inject a real
    tokenizer (e.g. tiktoken) for production-accurate metering."""
    return max(0, (len(text) + 3) // 4) if text else 0


@dataclass(frozen=True)
class StreamTelemetry:
    model: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_usd: float
    ttft_ms: float
    itl_ms: float
    latency_ms: float
    chunks: int
    status: str  # completed | aborted | error
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "cost_usd": self.cost_usd,
            "ttft_ms": round(self.ttft_ms, 3),
            "itl_ms": round(self.itl_ms, 3),
            "latency_ms": round(self.latency_ms, 3),
            "chunks": self.chunks,
            "status": self.status,
            "error": self.error,
        }


class ConcurrencyGate:
    """Bounded in-flight counter; release is idempotent-safe via finally."""

    def __init__(self, max_inflight: int = 100):
        if max_inflight < 1:
            raise ValueError("max_inflight must be positive")
        self.max_inflight = max_inflight
        self._inflight = 0

    @property
    def inflight(self) -> int:
        return self._inflight

    async def try_acquire(self) -> bool:
        if self._inflight >= self.max_inflight:
            return False
        self._inflight += 1
        return True

    async def release(self) -> None:
        self._inflight = max(0, self._inflight - 1)

    @asynccontextmanager
    async def slot(self):
        if not await self.try_acquire():
            raise RuntimeError("concurrency limit reached")
        try:
            yield
        finally:
            await self.release()


class SSEMeter:
    """Meters streamed completions; see module docstring for the contract."""

    def __init__(
        self,
        token_counter: TokenCounter | None = None,
        pricing: dict[str, tuple[float, float]] | None = None,
        cost_fn: CostFn | None = None,
        clock: Callable[[], float] | None = None,
    ):
        self._count = token_counter or approx_tokens
        self._pricing = pricing or {}
        self._cost_fn = cost_fn
        self._clock = clock or time.monotonic
        self.results: list[StreamTelemetry] = []

    def _cost(self, model: str, prompt_tokens: int, completion_tokens: int) -> float:
        if self._cost_fn is not None:
            return float(self._cost_fn(model, prompt_tokens, completion_tokens))
        in_rate, out_rate = self._pricing.get(model, (0.0, 0.0))
        return prompt_tokens * in_rate + completion_tokens * out_rate

    async def meter_stream(
        self,
        chunks: AsyncIterable[str],
        *,
        model: str = "",
        prompt_text: str = "",
        on_final: Callable[[StreamTelemetry], None] | None = None,
        gate: ConcurrencyGate | None = None,
    ) -> AsyncIterable[str]:
        started = self._clock()
        first_at: float | None = None
        last_at: float | None = None
        completion_tokens = 0
        chunk_count = 0
        status, error = "completed", None
        acquired = False
        try:
            if gate is not None:
                acquired = await gate.try_acquire()
                if not acquired:
                    status, error = "error", "concurrency limit reached"
                    raise RuntimeError(error)
            async for chunk in chunks:
                now = self._clock()
                if first_at is None:
                    first_at = now
                last_at = now
                chunk_count += 1
                completion_tokens += self._count(chunk)
                yield chunk
        except (GeneratorExit, asyncio.CancelledError):
            status = "aborted"
            raise
        except BaseException as exc:  # noqa: BLE001 - telemetry, then re-raise
            status, error = "error", str(exc)
            raise
        finally:
            ended = self._clock()
            prompt_tokens = self._count(prompt_text)
            ttft_ms = (first_at - started) * 1000.0 if first_at is not None else 0.0
            span_s = (last_at - first_at) if (first_at and last_at) else 0.0
            itl_ms = span_s * 1000.0 / completion_tokens if completion_tokens else 0.0
            telemetry = StreamTelemetry(
                model=model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens,
                cost_usd=self._cost(model, prompt_tokens, completion_tokens),
                ttft_ms=ttft_ms,
                itl_ms=itl_ms,
                latency_ms=(ended - started) * 1000.0,
                chunks=chunk_count,
                status=status,
                error=error,
            )
            self.results.append(telemetry)
            logger.info("sse_stream_final", extra={"stream": telemetry.to_dict()})
            if on_final is not None:
                try:
                    on_final(telemetry)
                except Exception:  # noqa: BLE001 - callback must not break cleanup
                    logger.warning("sse on_final callback failed", exc_info=True)
            if acquired and gate is not None:
                await gate.release()
