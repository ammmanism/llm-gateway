"""Composable guardrail pipeline: input check -> dispatch -> output check.

Usage around any upstream call::

    pipe = GuardrailPipeline(observer=observer)
    checked = pipe.check_input(prompt)            # raises 400 on block
    result = await pipe.process_output(raw_text, request=request_dict,
                                       repair_fn=re_dispatch, input_result=checked)
    async for chunk in pipe.stream_guard(upstream_chunks, request=request_dict):
        ...

Streaming contract: without a JSON schema, chunks pass through lazily and
untouched (zero added latency, placeholders split across chunks are the
caller's problem — restore on the assembled text). With a schema, chunks
are buffered and validated/repaired at end-of-stream, then yielded as one
final chunk, since schema validity is only decidable on complete output.
"""

from collections.abc import AsyncIterable
from dataclasses import dataclass
from typing import Any

from gateway.guardrails.input_guards import (
    GuardAction,
    InjectionScore,
    PIIRedactor,
    PromptInjectionDetector,
    RedactionResult,
)
from gateway.guardrails.observability import GuardrailObserver
from gateway.guardrails.output_guards import (
    OutputGuardrails,
    RepairFn,
    extract_schema,
)

__all__ = ["GuardrailPipeline", "InputGuardResult"]


@dataclass(frozen=True)
class InputGuardResult:
    """Outcome of the pre-dispatch check; ``text`` is safe to dispatch."""

    text: str
    injection: InjectionScore
    redaction: RedactionResult


class GuardrailPipeline:
    def __init__(
        self,
        pii_redactor: PIIRedactor | None = None,
        injection_detector: PromptInjectionDetector | None = None,
        output_guards: OutputGuardrails | None = None,
        observer: GuardrailObserver | None = None,
        pii_action: GuardAction = GuardAction.REDACT,
        injection_action: GuardAction = GuardAction.BLOCK,
        injection_threshold: float = 0.6,
        restore_pii: bool = True,
    ):
        self.observer = observer or GuardrailObserver()
        self.pii = pii_redactor or PIIRedactor(
            observer=self.observer, action=pii_action
        )
        self.injection = injection_detector or PromptInjectionDetector(
            observer=self.observer,
            block_threshold=injection_threshold,
            action=injection_action,
        )
        self.output = output_guards or OutputGuardrails(observer=self.observer)
        # Share one observer unless a guard was injected with its own.
        for guard in (self.pii, self.injection, self.output):
            if getattr(guard, "observer", None) is None:
                guard.observer = self.observer
        self.restore_pii = restore_pii

    # ------------------------------------------------------------- input
    def check_input(self, text: str) -> InputGuardResult:
        """Injection score/block first, then PII redact/block/audit."""
        score = self.injection.check(text)
        redacted = self.pii.redact(text)
        return InputGuardResult(text=redacted.text, injection=score, redaction=redacted)

    # ------------------------------------------------------------- output
    def restore_output(self, value: Any, result: InputGuardResult | None) -> Any:
        """Undo placeholders in a complete output (str or parsed JSON)."""
        if not self.restore_pii or result is None or not result.redaction.mapping:
            return value
        mapping = result.redaction.mapping
        if isinstance(value, str):
            return PIIRedactor.restore(value, mapping)
        if isinstance(value, list):
            return [self.restore_output(v, result) for v in value]
        if isinstance(value, dict):
            return {k: self.restore_output(v, result) for k, v in value.items()}
        return value

    async def process_output(
        self,
        text: str,
        *,
        request: dict[str, Any] | None = None,
        schema: dict[str, Any] | None = None,
        repair_fn: RepairFn | None = None,
        input_result: InputGuardResult | None = None,
    ) -> Any:
        """Schema-validate (+1 repair) when required; restore PII after.

        Returns the parsed value for schema requests, else restored text.
        Raises OutputGuardrailError (422) if still invalid after repair.
        """
        schema = schema if schema is not None else extract_schema(request)
        value = await self.output.enforce(text, schema, repair_fn=repair_fn)
        return self.restore_output(value, input_result)

    def validate_output(self, text: str, schema: dict[str, Any]) -> Any:
        """Sync, no-repair variant of process_output's schema check."""
        return self.output.validate(text, schema)

    # ---------------------------------------------------------- streaming
    async def stream_guard(
        self,
        chunks: AsyncIterable[str],
        *,
        request: dict[str, Any] | None = None,
        schema: dict[str, Any] | None = None,
        repair_fn: RepairFn | None = None,
        input_result: InputGuardResult | None = None,
    ) -> AsyncIterable[str]:
        """Yield SSE-safe chunks; buffer only for schema-enforced streams."""
        schema = schema if schema is not None else extract_schema(request)
        if schema is None:
            async for chunk in chunks:
                yield chunk
            return
        buffered = [chunk async for chunk in chunks]
        value = await self.process_output(
            "".join(buffered),
            schema=schema,
            repair_fn=repair_fn,
            input_result=input_result,
        )
        import json

        yield value if isinstance(value, str) else json.dumps(value)
