"""Observability hooks: structured logs, Prometheus counter, span events.

Every guardrail hit is emitted through ``GuardrailObserver.emit`` which:

1. increments the ``gateway_guardrail_triggers_total{guard, action}``
   Prometheus counter (best-effort: created lazily, and an in-memory mirror
   is always kept so tests/operators can read counts without a registry),
2. writes a structured log record (``guardrail_trigger``) with guard/action
   fields, and
3. records a span event when an OpenTelemetry span (or any object with
   ``add_event``) is supplied via ``span_provider``.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger("gateway.guardrails")

COUNTER_NAME = "gateway_guardrail_triggers_total"


@dataclass(frozen=True)
class GuardrailEvent:
    guard: str
    action: str
    detail: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


class _LazyPrometheusCounter:
    """Creates the labelled counter on first use; no-op if unavailable."""

    def __init__(self, counter: Any = None):
        self._counter = counter
        self._tried = counter is not None

    def inc(self, guard: str, action: str) -> None:
        if not self._tried:
            self._tried = True
            try:
                from prometheus_client import Counter

                self._counter = Counter(
                    COUNTER_NAME,
                    "Guardrail triggers by guard and action",
                    ["guard", "action"],
                )
            except Exception:  # noqa: BLE001 - metrics must never break traffic
                self._counter = None
        if self._counter is not None:
            try:
                self._counter.labels(guard=guard, action=action).inc()
            except Exception:  # noqa: BLE001
                pass


class GuardrailObserver:
    """Fan-out sink for guardrail hits: metrics + logs + span events."""

    def __init__(
        self,
        metrics: Any = None,
        span_provider: Callable[[], Any] | None = None,
        counter: Any = None,
    ):
        # ``metrics`` may be a ready counter (labels(...).inc()) for tests.
        self._prom = _LazyPrometheusCounter(counter if counter is not None else metrics)
        self._span_provider = span_provider
        self.counts: dict[tuple[str, str], int] = {}

    def emit(
        self, guard: str, action: str, detail: str = "", **metadata: Any
    ) -> GuardrailEvent:
        event = GuardrailEvent(
            guard=guard, action=action, detail=detail, metadata=metadata
        )
        self.counts[(guard, action)] = self.counts.get((guard, action), 0) + 1
        self._prom.inc(guard, action)
        logger.warning(
            "guardrail_trigger",
            extra={
                "guardrail_guard": guard,
                "guardrail_action": action,
                "guardrail_detail": detail,
                **_safe(metadata),
            },
        )
        span = self._current_span()
        if span is not None:
            try:
                span.add_event(
                    "gateway.guardrail_trigger",
                    {
                        "guard": guard,
                        "action": action,
                        "detail": detail,
                        **{k: str(v) for k, v in metadata.items()},
                    },
                )
            except Exception:  # noqa: BLE001 - spans must never break traffic
                pass
        return event

    def _current_span(self) -> Any:
        if self._span_provider is not None:
            try:
                return self._span_provider()
            except Exception:  # noqa: BLE001
                return None
        try:
            from opentelemetry import trace

            return trace.get_current_span()
        except Exception:  # noqa: BLE001
            return None

    def snapshot(self) -> dict[tuple[str, str], int]:
        return dict(self.counts)


def _safe(metadata: dict[str, Any]) -> dict[str, Any]:
    """LogRecord extra keys must not collide with reserved LogRecord attrs."""
    reserved = {
        "name",
        "msg",
        "args",
        "levelname",
        "levelno",
        "pathname",
        "filename",
        "module",
        "exc_info",
        "exc_text",
        "stack_info",
        "lineno",
        "funcName",
        "created",
        "msecs",
        "relativeCreated",
        "thread",
        "threadName",
        "processName",
        "process",
        "message",
        "asctime",
        "taskName",
    }
    return {
        f"guardrail_{k}": v
        for k, v in metadata.items()
        if k not in reserved and "guardrail_" + k not in reserved
    }
