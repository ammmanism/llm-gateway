"""Output guardrails: JSON-Schema enforcement with one bounded self-repair.

When a request carries ``response_format={"type": "json_schema", ...}`` the
upstream text is parsed (tolerating a surrounding code fence) and validated
against the schema (``jsonschema``, declared in ``pyproject.toml``). On
failure, exactly one repair retry is issued through the caller-supplied
``repair_fn`` — an async callable that re-dispatches to the model with the
exact validation errors and the malformed output. A still-invalid repaired
response raises ``OutputGuardrailError`` (HTTP 422) with a diagnostic
payload instead of leaking schema-violating output downstream.
"""

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from gateway.guardrails.observability import GuardrailObserver

RepairFn = Callable[[str], Awaitable[str]]
_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.S)


@dataclass(frozen=True)
class SchemaIssue:
    path: str
    message: str
    keyword: str = ""
    schema_path: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "message": self.message,
            "keyword": self.keyword,
            "schema_path": list(self.schema_path),
        }


class OutputGuardrailError(Exception):
    """HTTP 422: output still schema-invalid after the one repair retry."""

    status_code = 422

    def __init__(self, issues: list[SchemaIssue], schema: dict[str, Any] | None = None):
        self.issues = issues
        self.schema = schema
        message = "; ".join(i.message for i in issues) or "invalid schema output"
        super().__init__(message)

    def to_payload(self) -> dict[str, Any]:
        return {
            "error": {
                "type": "schema_validation_failed",
                "message": "Model output failed JSON Schema validation "
                "after one repair retry",
                "errors": [i.to_dict() for i in self.issues],
            }
        }


def extract_schema(request: dict[str, Any] | None) -> dict[str, Any] | None:
    """Pull the schema out of an OpenAI-style ``response_format`` block."""
    if not request:
        return None
    fmt = request.get("response_format") or {}
    if fmt.get("type") == "json_object":
        return {"type": "object"}
    if fmt.get("type") != "json_schema":
        return None
    inner = fmt.get("json_schema") or {}
    schema = inner.get("schema") or fmt.get("schema")
    return schema if isinstance(schema, dict) else None


def parse_json_output(text: str) -> Any:
    """json.loads, tolerating one code fence / surrounding prose braces."""
    stripped = text.strip()
    fenced = _FENCE_RE.match(stripped)
    if fenced:
        stripped = fenced.group(1).strip()
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        start, end = stripped.find("{"), stripped.rfind("}")
        if start == -1 or end <= start:
            raise
        return json.loads(stripped[start : end + 1])


@lru_cache(maxsize=128)
def _compiled_validator(schema_json: str) -> Any:
    """Compile a schema once; validator construction dominates latency."""
    import jsonschema

    schema = json.loads(schema_json)
    validator_cls = jsonschema.validators.validator_for(schema)
    validator_cls.check_schema(schema)
    return validator_cls(schema)


def validate_against_schema(value: Any, schema: dict[str, Any]) -> list[SchemaIssue]:
    validator = _compiled_validator(json.dumps(schema, sort_keys=True))
    issues = [
        SchemaIssue(
            path="." + ".".join(str(p) for p in err.absolute_path)
            if err.absolute_path
            else "$",
            message=err.message,
            keyword=str(err.validator or ""),
            schema_path=tuple(str(p) for p in err.schema_path),
        )
        for err in validator.iter_errors(value)
    ]
    return sorted(issues, key=lambda i: i.path)


class OutputGuardrails:
    """Validate (and optionally one-shot repair) structured model output."""

    def __init__(self, observer: GuardrailObserver | None = None, max_repairs: int = 1):
        if max_repairs != 1:
            raise ValueError("bounded repair policy: max_repairs must be 1")
        self.observer = observer
        self.max_repairs = max_repairs

    def validate(self, text: str, schema: dict[str, Any]) -> Any:
        """Return the parsed value or raise OutputGuardrailError (no repair)."""
        try:
            value = parse_json_output(text)
        except (json.JSONDecodeError, ValueError) as exc:
            self._emit("parse_error", str(exc))
            raise OutputGuardrailError(
                [SchemaIssue("$", f"invalid JSON: {exc}")], schema
            ) from exc
        issues = validate_against_schema(value, schema)
        if issues:
            self._emit("schema_invalid", "; ".join(i.message for i in issues))
            raise OutputGuardrailError(issues, schema)
        return value

    async def enforce(
        self,
        text: str,
        schema: dict[str, Any] | None,
        repair_fn: RepairFn | None = None,
    ) -> Any:
        """Validate; on failure run ≤1 repair retry, else raise 422 payload."""
        if schema is None:
            return text
        try:
            return self.validate(text, schema)
        except OutputGuardrailError as first:
            if repair_fn is None:
                raise
            self._emit("repair_attempt", str(first))
            repaired = await repair_fn(build_repair_prompt(text, schema, first))
            try:
                value = self.validate(repaired, schema)
            except OutputGuardrailError as second:
                self._emit("repair_failed", str(second))
                raise second from first
            self._emit("repair_success", "")
            return value

    def _emit(self, action: str, detail: str) -> None:
        if self.observer:
            self.observer.emit("output_schema", action, detail[:200])


def build_repair_prompt(
    output: str, schema: dict[str, Any], error: OutputGuardrailError
) -> str:
    """Self-repair prompt carrying the exact validation errors."""

    def _fmt(issue: SchemaIssue) -> str:
        loc = "/".join(issue.schema_path) or "-"
        kw = issue.keyword or "?"
        return f"- {issue.path}: {issue.message} [keyword={kw} schema_path={loc}]"

    errors = "\n".join(_fmt(i) for i in error.issues)
    return (
        "Your previous response did not match the required JSON Schema.\n"
        f"Validation errors:\n{errors}\n\n"
        f"Required schema:\n{json.dumps(schema, indent=2)}\n\n"
        f"Previous (invalid) response:\n{output}\n\n"
        "Return ONLY corrected JSON matching the schema. No prose, no fences."
    )
