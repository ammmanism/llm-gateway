"""OpenTelemetry spans following the GenAI semantic conventions.

Emitted attributes (2026 GenAI semconv):
``gen_ai.operation.name``, ``gen_ai.request.model``,
``gen_ai.response.model``, ``gen_ai.usage.input_tokens``,
``gen_ai.usage.output_tokens``, ``gen_ai.response.finish_reasons``,
plus gateway attributes ``gateway.cache.hit``, ``gateway.cache.similarity``,
``gateway.fallback.used``, ``gateway.guardrail.action``,
``gateway.cost_usd``.

Privacy by default: raw prompt/completion bodies are NEVER recorded
unless ``OTEL_CAPTURE_CONTENT=true`` is explicitly set in the environment.
"""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

_TRUTHY = {"1", "true", "yes", "on"}


def capture_content_enabled() -> bool:
    return os.environ.get("OTEL_CAPTURE_CONTENT", "").strip().lower() in _TRUTHY


@contextmanager
def genai_span(
    operation: str = "chat", model: str = "", provider: str = "", **request_attrs: Any
) -> Iterator[Any]:
    """Yield the current OTel span with GenAI request attributes preset.

    Falls back to a no-op context when the OTel API/tracer is unavailable
    so instrumentation can never break request handling.
    """
    span: Any = None
    ctx: Any
    try:
        from opentelemetry import trace

        tracer = trace.get_tracer(__name__)
        ctx = tracer.start_as_current_span(f"gen_ai.{operation}")
    except Exception:  # noqa: BLE001 - telemetry must never break traffic
        ctx = _NoopSpanCtx()
    with ctx as active:
        span = active
        _set(span, "gen_ai.operation.name", operation)
        if model:
            _set(span, "gen_ai.request.model", model)
        if provider:
            _set(span, "gen_ai.provider.name", provider)
        for key, value in request_attrs.items():
            _set(span, key, value)
        yield span


class _NoopSpanCtx:
    def __enter__(self):
        return _NoopSpan()

    def __exit__(self, *exc):
        return False


class _NoopSpan:
    def set_attribute(self, key, value):  # noqa: D102
        pass

    def add_event(self, name, attributes=None):  # noqa: D102
        pass


def _set(span: Any, key: str, value: Any) -> None:
    if span is None or value is None:
        return
    try:
        span.set_attribute(key, value)
    except Exception:  # noqa: BLE001
        pass


def annotate_span(
    span: Any,
    *,
    response_model: str = "",
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    finish_reasons: list[str] | tuple[str, ...] | None = None,
    cache_hit: bool | None = None,
    cache_similarity: float | None = None,
    fallback_used: bool | None = None,
    guardrail_action: str | None = None,
    cost_usd: float | None = None,
    prompt: str | None = None,
    completion: str | None = None,
) -> None:
    """Annotate a span with GenAI response/usage + gateway attributes."""
    if response_model:
        _set(span, "gen_ai.response.model", response_model)
    if input_tokens is not None:
        _set(span, "gen_ai.usage.input_tokens", int(input_tokens))
    if output_tokens is not None:
        _set(span, "gen_ai.usage.output_tokens", int(output_tokens))
    if finish_reasons:
        _set(span, "gen_ai.response.finish_reasons", tuple(finish_reasons))
    if cache_hit is not None:
        _set(span, "gateway.cache.hit", bool(cache_hit))
    if cache_similarity is not None:
        _set(span, "gateway.cache.similarity", float(cache_similarity))
    if fallback_used is not None:
        _set(span, "gateway.fallback.used", bool(fallback_used))
    if guardrail_action:
        _set(span, "gateway.guardrail.action", guardrail_action)
    if cost_usd is not None:
        _set(span, "gateway.cost_usd", float(cost_usd))
    if capture_content_enabled():
        if prompt:
            _set(span, "gen_ai.prompt", prompt)
        if completion:
            _set(span, "gen_ai.completion", completion)
    _set(span, "gateway.content_captured", capture_content_enabled())
