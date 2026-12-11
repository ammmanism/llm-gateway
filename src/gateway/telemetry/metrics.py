"""Prometheus metrics for the gateway (GenAI + gateway families).

Uses a dedicated registry so these families never collide with the
guardrail observer's lazily-created default-registry counter when both
are loaded in one process. ``render_metrics`` is the ``/metrics`` body.
"""

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

REGISTRY = CollectorRegistry()

_OPERATION_DURATION = Histogram(
    "gen_ai_client_operation_duration_seconds",
    "GenAI client operation duration",
    ["operation", "model"],
    registry=REGISTRY,
)
_TOKEN_USAGE = Counter(
    "gen_ai_client_token_usage_total",
    "GenAI tokens used",
    ["model", "token_type"],
    registry=REGISTRY,
)
_PROXY_OVERHEAD = Histogram(
    "gateway_proxy_overhead_seconds",
    "Gateway proxy overhead",
    ["model"],
    registry=REGISTRY,
)
_CACHE_HITS = Counter(
    "gateway_semantic_cache_hits_total",
    "Semantic cache hits",
    ["model"],
    registry=REGISTRY,
)
_CACHE_MISSES = Counter(
    "gateway_semantic_cache_misses_total",
    "Semantic cache misses",
    ["model"],
    registry=REGISTRY,
)
_COST_SAVED = Counter(
    "gateway_cost_saved_usd_total", "USD saved by semantic cache", registry=REGISTRY
)
_COST = Counter(
    "gateway_cost_usd_total",
    "USD cost by model/provider",
    ["model", "provider"],
    registry=REGISTRY,
)
_CB_STATE = Gauge(
    "gateway_circuit_breaker_state",
    "Circuit breaker state (1 = current state for provider)",
    ["provider", "state"],
    registry=REGISTRY,
)
_GUARDRAIL_TRIGGERS = Counter(
    "gateway_guardrail_triggers_total",
    "Guardrail triggers",
    ["guard", "action"],
    registry=REGISTRY,
)
_RATE_LIMIT_REJECTED = Counter(
    "gateway_rate_limit_rejected_total",
    "Requests rejected by policy",
    ["status"],
    registry=REGISTRY,
)
_REQUESTS = Counter(
    "gateway_requests_total",
    "Gateway requests by model/status",
    ["model", "status"],
    registry=REGISTRY,
)
_FALLBACKS = Counter(
    "gateway_fallback_total",
    "Provider fallbacks",
    ["from_provider", "to_provider"],
    registry=REGISTRY,
)

_CB_STATES = ("CLOSED", "OPEN", "HALF_OPEN")


def record_request(
    model: str = "",
    operation: str = "chat",
    duration_seconds: float | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    status: str = "success",
) -> None:
    _REQUESTS.labels(model=model, status=status).inc()
    if duration_seconds is not None:
        _OPERATION_DURATION.labels(operation=operation, model=model).observe(
            duration_seconds
        )
    if input_tokens:
        _TOKEN_USAGE.labels(model=model, token_type="input").inc(input_tokens)
    if output_tokens:
        _TOKEN_USAGE.labels(model=model, token_type="output").inc(output_tokens)


def record_proxy_overhead(model: str, seconds: float) -> None:
    _PROXY_OVERHEAD.labels(model=model).observe(seconds)


def record_cache(
    miss_hit_model: str = "", *, hit: bool, saved_usd: float = 0.0
) -> None:
    if hit:
        _CACHE_HITS.labels(model=miss_hit_model).inc()
        if saved_usd > 0:
            _COST_SAVED.inc(saved_usd)
    else:
        _CACHE_MISSES.labels(model=miss_hit_model).inc()


def record_cost(model: str, provider: str, usd: float) -> None:
    if usd > 0:
        _COST.labels(model=model, provider=provider).inc(usd)


def record_fallback(from_provider: str, to_provider: str) -> None:
    _FALLBACKS.labels(from_provider=from_provider, to_provider=to_provider).inc()


def set_circuit_breaker_state(provider: str, state: str) -> None:
    normalized = state.upper()
    for candidate in _CB_STATES:
        _CB_STATE.labels(provider=provider, state=candidate).set(
            1.0 if candidate == normalized else 0.0
        )


def record_guardrail_trigger(guard: str, action: str) -> None:
    _GUARDRAIL_TRIGGERS.labels(guard=guard, action=action).inc()


def record_rate_limit_rejected(status: int | str) -> None:
    _RATE_LIMIT_REJECTED.labels(status=str(status)).inc()


def render_metrics() -> bytes:
    return generate_latest(REGISTRY)


def metrics_as_text() -> str:
    return render_metrics().decode("utf-8", errors="replace")


def metric_families() -> set[str]:
    """Family names visible in the rendered /metrics output."""
    families: set[str] = set()
    for line in metrics_as_text().splitlines():
        if line.startswith("# TYPE "):
            families.add(line.split()[2])
    return families


__all__: list[str] = [
    "REGISTRY",
    "metric_families",
    "metrics_as_text",
    "record_cache",
    "record_cost",
    "record_fallback",
    "record_guardrail_trigger",
    "record_proxy_overhead",
    "record_rate_limit_rejected",
    "record_request",
    "render_metrics",
    "set_circuit_breaker_state",
]
