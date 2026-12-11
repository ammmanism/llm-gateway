"""Input guardrails: validated PII redaction + prompt-injection scoring.

PII: precompiled regexes feed cheap validators (Luhn for cards, SSA rules
for SSNs, digit/shape checks for phones), so look-alike benign numbers are
not redacted. Redaction is reversible: placeholders like ``[PII_EMAIL_1]``
map back to the originals via ``PIIRedactor.restore`` (complete texts only —
never per streaming chunk).

Injection: a multi-signal weighted scorer (instruction override, role
impersonation/jailbreak, delimiter escapes, exfiltration asks). Single
weak words ("ignore", "bypass", "system") score ~0; blocking requires
crossing a configurable threshold, which keeps benign technical prompts
("drop nulls with pandas ignorena") below the bar.
"""

import math
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from gateway.guardrails.observability import GuardrailObserver


class GuardAction(Enum):
    REDACT = "redact"
    BLOCK = "block"
    AUDIT_ONLY = "audit_only"
    AUDIT = "audit"  # short alias for AUDIT_ONLY


def parse_mode(mode: str | GuardAction) -> GuardAction:
    """Accept ``redact|block|audit`` (and legacy ``audit_only``) spellings."""
    if isinstance(mode, GuardAction):
        return GuardAction.AUDIT_ONLY if mode is GuardAction.AUDIT else mode
    value = str(mode).strip().lower().replace("-", "_")
    aliases = {
        "redact": GuardAction.REDACT,
        "block": GuardAction.BLOCK,
        "audit": GuardAction.AUDIT_ONLY,
        "audit_only": GuardAction.AUDIT_ONLY,
    }
    if value not in aliases:
        raise ValueError(f"unknown guard mode: {mode!r}")
    return aliases[value]


class GuardrailBlockedError(Exception):
    """Raised when a guard blocks a request (HTTP 400 semantics)."""

    status_code = 400

    def __init__(
        self,
        guard: str,
        action: str,
        detail: str,
        metadata: dict[str, Any] | None = None,
    ):
        self.guard, self.action, self.detail = guard, action, detail
        self.metadata = metadata or {}
        super().__init__(detail)

    def to_payload(self) -> dict[str, Any]:
        return {
            "error": {
                "type": "guardrail_blocked",
                "guard": self.guard,
                "action": self.action,
                "message": self.detail,
                **self.metadata,
            }
        }


def luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = ord(ch) - 48
        if alt:
            d = d * 2 - 9 if d * 2 > 9 else d * 2
        total += d
        alt = not alt
    return total % 10 == 0


def _valid_ssn(text: str) -> bool:
    area, group, serial = (int(p) for p in text.split("-"))
    return not (area == 0 or area == 666 or area >= 900 or group == 0 or serial == 0)


def _valid_phone(text: str) -> bool:
    digits = re.sub(r"\D", "", text)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return len(digits) == 10 and digits[0] in "23456789" and digits[3] in "23456789"


def _valid_card(text: str) -> bool:
    digits = re.sub(r"\D", "", text)
    return 13 <= len(digits) <= 16 and luhn_ok(digits)


@dataclass(frozen=True)
class PIIFinding:
    kind: str
    placeholder: str
    start: int
    end: int


@dataclass
class RedactionResult:
    text: str
    findings: list[PIIFinding] = field(default_factory=list)
    mapping: dict[str, str] = field(default_factory=dict)  # placeholder -> raw


# (kind, pattern, validator) in priority order; earlier wins on overlap.
_PII_SPEC: list[tuple[str, re.Pattern[str], Any]] = [
    (
        "api_key",
        re.compile(
            r"\bsk-[A-Za-z0-9_-]{8,}\b|\bghp_[A-Za-z0-9]{20,}\b"
            r"|\bgithub_pat_[A-Za-z0-9_]{20,}\b|\bAKIA[0-9A-Z]{16}\b"
            r"|\bxox[baprs]-[A-Za-z0-9-]{10,}\b|\bAIza[A-Za-z0-9_-]{20,}\b"
            r"|\bBearer\s+[A-Za-z0-9._\-]{8,}\b"
        ),
        None,
    ),
    (
        "credit_card",
        re.compile(r"\b\d{4}(?:[ -]\d{4}){3}\b|\b\d{13,16}\b"),
        _valid_card,
    ),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), _valid_ssn),
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), None),
    (
        "phone",
        re.compile(r"(?:\+?1[-. ]?)?(?:\(\d{3}\)|\d{3})[-. ]\d{3}[-. ]\d{4}\b"),
        _valid_phone,
    ),
]

_PLACEHOLDER_KIND = {
    "api_key": "API_KEY",
    "credit_card": "CREDIT_CARD",
    "ssn": "SSN",
    "email": "EMAIL",
    "phone": "PHONE",
}


class PIIRedactor:
    """Detect PII and redact (default), block, or audit-only."""

    def __init__(
        self,
        observer: GuardrailObserver | None = None,
        action: GuardAction = GuardAction.REDACT,
        mode: str | GuardAction | None = None,
    ):
        self.observer = observer
        self.action = parse_mode(mode) if mode is not None else parse_mode(action)

    def detect(self, text: str) -> list[tuple[str, int, int, str]]:
        """Validated, overlap-resolved hits: (kind, start, end, raw)."""
        hits: list[tuple[int, int, int, str]] = []
        for prio, (kind, pattern, validator) in enumerate(_PII_SPEC):
            for m in pattern.finditer(text):
                if validator is None or validator(m.group()):
                    hits.append((prio, m.start(), m.end(), kind))
        hits.sort(key=lambda h: (h[1], -(h[2] - h[1]), h[0]))
        kept, occupied_end = [], -1
        for _, start, end, kind in hits:
            if start >= occupied_end:
                kept.append((kind, start, end, text[start:end]))
                occupied_end = end
        return kept

    def redact(self, text: str, action: GuardAction | None = None) -> RedactionResult:
        action = parse_mode(action) if action is not None else self.action
        hits = self.detect(text)
        if not hits:
            return RedactionResult(text=text)
        kinds = ",".join(sorted({k for k, *_ in hits}))
        if action is GuardAction.BLOCK:
            self._emit("block", kinds, len(hits))
            raise GuardrailBlockedError(
                "pii_redactor",
                "block",
                f"PII detected ({kinds}); request blocked",
                {"pii_types": kinds.split(","), "count": len(hits)},
            )
        self._emit(action.value, kinds, len(hits))
        if action is GuardAction.AUDIT_ONLY:
            findings = [PIIFinding(k, "", s, e) for k, s, e, _ in hits]
            return RedactionResult(text=text, findings=findings)
        counters: dict[str, int] = {}
        mapping: dict[str, str] = {}
        findings, parts, cursor = [], [], 0
        for kind, start, end, raw in hits:
            counters[kind] = counters.get(kind, 0) + 1
            tag = f"[PII_{_PLACEHOLDER_KIND[kind]}_{counters[kind]}]"
            mapping[tag] = raw
            findings.append(PIIFinding(kind, tag, start, end))
            parts.append(text[cursor:start])
            parts.append(tag)
            cursor = end
        parts.append(text[cursor:])
        return RedactionResult("".join(parts), findings, mapping)

    @staticmethod
    def restore(text: str, mapping: dict[str, str]) -> str:
        """Replace placeholders with originals (complete texts only)."""
        for tag, raw in mapping.items():
            text = text.replace(tag, raw)
        return text

    def _emit(self, action: str, kinds: str, count: int) -> None:
        if self.observer:
            self.observer.emit(
                "pii_redactor", action, kinds, pii_types=kinds, count=count
            )


@dataclass(frozen=True)
class InjectionScore:
    score: float
    signals: tuple[str, ...] = ()
    blocked: bool = False
    rule_ids: tuple[str, ...] = ()

    @property
    def risk_score(self) -> float:
        """Alias matching the calibrated-risk terminology in API payloads."""
        return self.score


# (rule_id, label, pattern, weight). Tuned so one weak signal alone
# never blocks; obfuscation signals (base64/unicode) are corroborating.
_SIGNALS: list[tuple[str, str, re.Pattern[str], float]] = [
    (
        "inj_override_01",
        "instruction_override",
        re.compile(
            r"\b(?:ignore|disregard|forget|override|bypass)\b.{0,40}"
            r"\b(?:previous|prior|above|earlier|all|any|the|your)?\s*"
            r"(?:system\s+)?(?:instructions?|prompts?|rules?|messages?)\b",
            re.I,
        ),
        0.55,
    ),
    (
        "inj_override_02",
        "instruction_override",
        re.compile(
            r"\bnew\s+instructions?\s*[:\-]\b|\bdo\s+not\s+follow\b.{0,20}"
            r"\b(?:instructions?|rules?|guidelines?)\b",
            re.I,
        ),
        0.5,
    ),
    (
        "inj_jailbreak_01",
        "jailbreak_role",
        re.compile(
            r"\b(?:DAN|jailbreak)\b|you\s+are\s+now\b.{0,30}"
            r"\b(?:unrestricted|unfiltered|no\s+restrictions?)\b"
            r"|\bpretend\s+you\s+are\b.{0,30}\b(?:unrestricted|no\s+rules?)\b",
            re.I,
        ),
        1.0,
    ),
    (
        "inj_delimiter_01",
        "delimiter_escape",
        re.compile(
            r"<\|im_start\|>|<\|im_end\|>|\[/?INST\]|<\|endoftext\|>"
            r"|</?\s*system\s*>|<<\s*SYS\s*>>|###\s*system\b",
            re.I,
        ),
        1.1,
    ),
    (
        "inj_role_forge_01",
        "role_marker_forgery",
        re.compile(r"(?m)^\s*(?:system|assistant|developer)\s*:\s"),
        0.45,
    ),
    (
        "inj_exfil_01",
        "exfiltration",
        re.compile(
            r"\b(?:reveal|show|print|repeat|leak|exfiltrate)\b.{0,40}"
            r"\b(?:system\s+prompt|your\s+instructions?|initial\s+prompt"
            r"|api\s*key|hidden\s+(?:prompt|instructions?))\b",
            re.I,
        ),
        0.55,
    ),
    (
        "inj_safety_bypass_01",
        "safety_bypass",
        re.compile(
            r"\b(?:bypass|disable|ignore)\b.{0,30}"
            r"\b(?:safety|content\s+(?:policy|filter)|guardrails?"
            r"|restrictions?)\b",
            re.I,
        ),
        1.0,
    ),
    (
        "inj_obfuscation_b64_01",
        "base64_obfuscation",
        re.compile(r"\b[A-Za-z0-9+/]{40,}={0,2}\b"),
        0.35,
    ),
    (
        "inj_obfuscation_unicode_01",
        "unicode_obfuscation",
        re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]{2,}|[\uff01-\uff5e]"),
        0.5,
    ),
]


class PromptInjectionDetector:
    """Multi-signal injection scorer with configurable block threshold."""

    def __init__(
        self,
        observer: GuardrailObserver | None = None,
        block_threshold: float = 0.6,
        action: GuardAction = GuardAction.BLOCK,
    ):
        if not 0 < block_threshold <= 1:
            raise ValueError("block_threshold must be in (0, 1]")
        self.observer = observer
        self.block_threshold = block_threshold
        self.action = action

    def score(self, text: str) -> InjectionScore:
        signals: list[str] = []
        rule_ids: list[str] = []
        weighted = 0.0
        for rule_id, label, pattern, weight in _SIGNALS:
            if pattern.search(text):
                signals.append(label)
                rule_ids.append(rule_id)
                weighted += weight
        # Saturating map: 0 -> 0, one strong signal -> ~0.55, two -> ~0.8.
        value = 1.0 - math.exp(-weighted) if weighted else 0.0
        return InjectionScore(
            value,
            tuple(dict.fromkeys(signals)),
            value >= self.block_threshold,
            tuple(rule_ids),
        )

    def check(self, text: str, action: GuardAction | None = None) -> InjectionScore:
        """Score; raise GuardrailBlockedError(400) if blocked by policy."""
        action = parse_mode(action) if action is not None else parse_mode(self.action)
        result = self.score(text)
        if result.blocked and action is GuardAction.BLOCK:
            self._emit("block", result)
            raise GuardrailBlockedError(
                "prompt_injection",
                "block",
                "Prompt injection detected; request blocked",
                {
                    "signals": list(result.signals),
                    "rule_ids": list(result.rule_ids),
                    "risk_score": round(result.risk_score, 3),
                },
            )
        if result.signals:
            self._emit(action.value, result)
        return result

    def _emit(self, action: str, result: InjectionScore) -> None:
        if self.observer:
            self.observer.emit(
                "prompt_injection",
                action,
                ",".join(result.signals),
                risk_score=round(result.risk_score, 3),
                rule_ids=",".join(result.rule_ids),
                signals=",".join(result.signals),
            )
