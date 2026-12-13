"""Semantic cache backend protocol + shared value/embedding helpers.

Every backend namespaces state by ``namespace`` = ``org_id:team_id`` so
tenants can never collide. L1 (exact) keys are derived by ``exact_hash``
over the canonical request form; L2 (semantic) search is cosine
similarity over normalized embeddings within the tenant partition.
"""

import hashlib
import math
from dataclasses import dataclass
from typing import Any, Protocol, Sequence

from gateway.cache.serde import dumps_canonical

Embedding = Sequence[float]


@dataclass(frozen=True)
class CachedResponse:
    content: str
    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    finish_reason: str = "stop"
    provider: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "content": self.content,
            "model": self.model,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "finish_reason": self.finish_reason,
            "provider": self.provider,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CachedResponse":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass(frozen=True)
class SemanticHit:
    response: CachedResponse
    similarity: float


def temperature_bucket(temperature: float) -> str:
    """0.70/0.74 share a bucket ('0.7'); 0.75 rolls to '0.8'."""
    return f"{math.floor(float(temperature) * 10 + 0.5) / 10:.1f}"


def canonical_messages(messages: Sequence[Any]) -> list[dict[str, Any]]:
    """Reduce chat messages to the fields that affect the completion."""
    out: list[dict[str, Any]] = []
    for message in messages:
        if isinstance(message, dict):
            out.append(
                {
                    "role": message.get("role", "user"),
                    "content": message.get("content", ""),
                }
            )
        else:  # objects with role/content attributes
            out.append(
                {
                    "role": getattr(message, "role", "user"),
                    "content": getattr(message, "content", ""),
                }
            )
    return out


def exact_hash(model: str, temperature: float, messages: Sequence[Any]) -> str:
    """SHA-256 over canonical (model, temperature bucket, messages)."""
    payload = {
        "model": model,
        "temperature_bucket": temperature_bucket(temperature),
        "messages": canonical_messages(messages),
    }
    return hashlib.sha256(dumps_canonical(payload)).hexdigest()


def normalize_embedding(embedding: Embedding) -> tuple[float, ...]:
    vec = tuple(float(x) for x in embedding)
    norm = math.sqrt(sum(x * x for x in vec))
    if norm == 0.0:
        return vec
    return tuple(x / norm for x in vec)


def cosine(a: Embedding, b: Embedding) -> float:
    if len(a) != len(b):
        raise ValueError("embedding dimensions must match")
    return float(sum(x * y for x, y in zip(a, b)))


class SemanticCacheBackend(Protocol):
    """Pluggable two-tier cache contract (Redis or in-memory)."""

    async def get_exact(self, namespace: str, key: str) -> CachedResponse | None: ...

    async def set_exact(
        self, namespace: str, key: str, value: CachedResponse, ttl_seconds: int = 3600
    ) -> None: ...

    async def store_semantic(
        self,
        namespace: str,
        embedding: Embedding,
        value: CachedResponse,
        ttl_seconds: int = 3600,
    ) -> None: ...

    async def search_semantic(
        self, namespace: str, embedding: Embedding, threshold: float = 0.85
    ) -> SemanticHit | None: ...
