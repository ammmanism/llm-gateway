"""Gateway telemetry: OTel GenAI spans + Prometheus metrics."""

from gateway.telemetry.metrics import (
    metric_families,
    metrics_as_text,
    record_cache,
    record_cost,
    record_fallback,
    record_guardrail_trigger,
    record_proxy_overhead,
    record_rate_limit_rejected,
    record_request,
    render_metrics,
    set_circuit_breaker_state,
)
from gateway.telemetry.otel import (
    annotate_span,
    capture_content_enabled,
    genai_span,
)

__all__ = [
    "annotate_span",
    "capture_content_enabled",
    "genai_span",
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
