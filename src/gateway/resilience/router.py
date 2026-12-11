"""Per-provider circuit breaker, ordered failover, bounded shadow mirroring.

Retry policy is deliberately narrow: only 429/502/503/504 and
connect/read timeouts are retried (bounded exponential backoff + full
jitter); 400/401/403/404/422 are never retried or failed over. Shadow
mirroring runs in a bounded, tracked task set with a hard per-call
timeout, so a hanging shadow provider can neither delay nor fail the
primary response and never leaks tasks past ``drain_shadow``.
"""

import asyncio
import logging
import random
import time
from collections import deque
from collections.abc import Awaitable, Callable
from enum import Enum
from typing import Any

logger = logging.getLogger(__name__)

RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})
NON_RETRYABLE_STATUSES = frozenset({400, 401, 403, 404, 422})
_TIMEOUT_TYPES = (TimeoutError, asyncio.TimeoutError)


class CircuitState(Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class CircuitOpenError(Exception):
    def __init__(self, provider: str, retry_after: float):
        self.provider, self.retry_after = provider, retry_after
        super().__init__(f"Circuit OPEN for {provider}; retry after {retry_after:.1f}s")


class AllProvidersFailedError(Exception):
    def __init__(self, attempts: list[tuple[str, BaseException]]):
        self.attempts = attempts
        super().__init__(
            "All providers failed: " + "; ".join(f"{n}: {e}" for n, e in attempts)
        )


def status_of(exc: BaseException) -> int | None:
    for candidate in (exc, getattr(exc, "response", None)):
        if candidate is None:
            continue
        for attr in ("status_code", "status", "code"):
            value = getattr(candidate, attr, None)
            if isinstance(value, int):
                return value
    return None


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, _TIMEOUT_TYPES) or isinstance(exc, ConnectionError):
        return True
    status = status_of(exc)
    if status in NON_RETRYABLE_STATUSES:
        return False
    return status in RETRYABLE_STATUSES


class CircuitBreaker:
    """3-state breaker over a sliding window of recent outcomes."""

    def __init__(
        self,
        name: str = "provider",
        error_rate_threshold: float = 0.5,
        minimum_requests: int = 10,
        window_seconds: float = 60.0,
        recovery_timeout: float = 30.0,
        half_open_max_probes: int = 3,
        timeout_threshold: int | None = None,
        clock: Callable[[], float] | None = None,
    ):
        if not 0 < error_rate_threshold <= 1 or minimum_requests < 1:
            raise ValueError("invalid error_rate_threshold/minimum_requests")
        self.name = name
        self.error_rate_threshold = error_rate_threshold
        self.minimum_requests = minimum_requests
        self.window_seconds = window_seconds
        self.recovery_timeout = recovery_timeout
        self.half_open_max_probes = half_open_max_probes
        self.timeout_threshold = timeout_threshold
        self._clock = clock or time.monotonic
        self._state = CircuitState.CLOSED
        self._opened_at, self._probes = 0.0, 0
        self._window: deque[tuple[float, bool, bool]] = deque()

    @property
    def state(self) -> CircuitState:
        if (
            self._state is CircuitState.OPEN
            and self._clock() - self._opened_at >= self.recovery_timeout
        ):
            self._state, self._probes = CircuitState.HALF_OPEN, 0
        return self._state

    def _prune(self) -> None:
        cutoff = self._clock() - self.window_seconds
        while self._window and self._window[0][0] <= cutoff:
            self._window.popleft()

    @property
    def error_rate(self) -> float:
        self._prune()
        failures = sum(1 for _, ok, _ in self._window if not ok)
        return failures / len(self._window) if self._window else 0.0

    @property
    def timeout_count(self) -> int:
        self._prune()
        return sum(1 for _, _, t in self._window if t)

    async def acquire(self) -> None:
        state = self.state
        if state is CircuitState.CLOSED:
            return
        if state is CircuitState.HALF_OPEN and self._probes < self.half_open_max_probes:
            self._probes += 1
            return
        retry = max(0.1, self.recovery_timeout - (self._clock() - self._opened_at))
        raise CircuitOpenError(self.name, retry)

    async def record_success(self) -> None:
        if self.state is CircuitState.HALF_OPEN:
            self._state, self._probes = CircuitState.CLOSED, 0
            self._window.clear()
            return
        self._window.append((self._clock(), True, False))
        self._maybe_trip()

    async def record_failure(self, *, is_timeout: bool = False) -> None:
        if self.state is CircuitState.HALF_OPEN:
            self._trip()
            return
        self._window.append((self._clock(), False, is_timeout))
        self._maybe_trip()

    def _maybe_trip(self) -> None:
        self._prune()
        if (
            self.timeout_threshold is not None
            and self.timeout_count >= self.timeout_threshold
        ):
            self._trip()
        elif (
            len(self._window) >= self.minimum_requests
            and self.error_rate >= self.error_rate_threshold
        ):
            self._trip()

    def _trip(self) -> None:
        self._state, self._opened_at, self._probes = CircuitState.OPEN, self._clock(), 0

    async def reset(self) -> None:
        self._state, self._probes = CircuitState.CLOSED, 0
        self._window.clear()

    def __repr__(self) -> str:
        return (
            f"CircuitBreaker(name={self.name!r}, state={self.state.value}, "
            f"error_rate={self.error_rate:.2f})"
        )


CallFn = Callable[[str], Awaitable[Any]]
ShadowFn = Callable[[str], Awaitable[Any]]


class ProviderRouter:
    """Ordered fallback chain with retries, failover, bounded shadow mirror."""

    def __init__(
        self,
        breakers: dict[str, CircuitBreaker] | None = None,
        max_retries_per_provider: int = 2,
        backoff_base_seconds: float = 0.1,
        backoff_max_seconds: float = 5.0,
        shadow_timeout_seconds: float = 2.0,
        max_concurrent_shadow: int = 10,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        rng: random.Random | None = None,
        clock: Callable[[], float] | None = None,
    ):
        self.breakers = dict(breakers or {})
        self.max_retries_per_provider = max_retries_per_provider
        self.backoff_base_seconds = backoff_base_seconds
        self.backoff_max_seconds = backoff_max_seconds
        self.shadow_timeout_seconds = shadow_timeout_seconds
        self.max_concurrent_shadow = max_concurrent_shadow
        self._sleep = sleep or asyncio.sleep
        self._rng = rng or random.Random()
        self._clock = clock or time.monotonic
        self._shadow_tasks: set[asyncio.Task[Any]] = set()
        self.shadow_results: list[dict[str, Any]] = []
        self.shadow_dropped = 0

    def breaker(self, name: str) -> CircuitBreaker:
        return self.breakers.setdefault(name, CircuitBreaker(name=name))

    def backoff_delay(self, attempt: int) -> float:
        ceiling = min(
            self.backoff_max_seconds, self.backoff_base_seconds * (2**attempt)
        )
        return self._rng.uniform(0.0, ceiling)

    async def execute(
        self,
        fn: CallFn,
        providers: list[str],
        *,
        shadow_fn: ShadowFn | None = None,
        shadow_provider: str | None = None,
        shadow_sample_rate: float = 0.0,
        on_shadow_result: Callable[[dict[str, Any]], None] | None = None,
    ) -> Any:
        if not providers:
            raise ValueError("providers must be non-empty")
        if not 0.0 <= shadow_sample_rate <= 1.0:
            raise ValueError("shadow_sample_rate must be in [0, 1]")
        attempts: list[tuple[str, BaseException]] = []
        for provider in providers:
            breaker = self.breaker(provider)
            try:
                await breaker.acquire()
            except CircuitOpenError as exc:
                attempts.append((provider, exc))
                continue
            for attempt in range(self.max_retries_per_provider + 1):
                try:
                    result = await fn(provider)
                except Exception as exc:
                    if not _is_retryable(exc):
                        raise
                    await breaker.record_failure(
                        is_timeout=isinstance(exc, _TIMEOUT_TYPES)
                    )
                    attempts.append((provider, exc))
                    if attempt < self.max_retries_per_provider:
                        await self._sleep(self.backoff_delay(attempt))
                    continue
                await breaker.record_success()
                self._maybe_shadow(
                    shadow_fn,
                    shadow_provider or provider,
                    shadow_sample_rate,
                    on_shadow_result,
                )
                return result
        raise AllProvidersFailedError(attempts)

    def _maybe_shadow(self, shadow_fn, shadow_provider, rate, on_result) -> None:
        if shadow_fn is None or rate <= 0 or self._rng.random() >= rate:
            return
        live = sum(1 for t in self._shadow_tasks if not t.done())
        if live >= self.max_concurrent_shadow:
            self.shadow_dropped += 1
            logger.warning(
                "shadow mirror saturated; dropping sample for %s", shadow_provider
            )
            return
        task = asyncio.create_task(
            self._run_shadow(shadow_fn, shadow_provider, on_result)
        )
        self._shadow_tasks.add(task)
        task.add_done_callback(self._discard)

    def _discard(self, task: asyncio.Task[Any]) -> None:
        self._shadow_tasks.discard(task)

    async def _run_shadow(self, shadow_fn, provider, on_result) -> None:
        started = self._clock()
        entry: dict[str, Any] = {
            "provider": provider,
            "ok": False,
            "latency_ms": 0.0,
            "result": None,
            "error": None,
        }
        try:
            entry["result"] = await asyncio.wait_for(
                shadow_fn(provider), timeout=self.shadow_timeout_seconds
            )
            entry["ok"] = True
        except _TIMEOUT_TYPES:
            entry["error"] = "shadow_timeout"
            logger.warning(
                "shadow call to %s timed out after %.3fs",
                provider,
                self.shadow_timeout_seconds,
            )
        except Exception as exc:  # shadow failures logged, never raised
            entry["error"] = str(exc)
            logger.warning("shadow call to %s failed: %s", provider, exc)
        entry["latency_ms"] = (self._clock() - started) * 1000.0
        self.shadow_results.append(entry)
        if on_result is not None:
            on_result(entry)

    async def drain_shadow(self) -> None:
        """Await outstanding shadow tasks (shutdown/test drain point)."""
        if self._shadow_tasks:
            await asyncio.gather(*list(self._shadow_tasks), return_exceptions=True)

    wait_for_shadow = drain_shadow


ResilientProviderRouter = ProviderRouter
