"""SSE streaming cache: accumulate-while-streaming + spec-compliant replay.

``StreamingCacheWriter.wrap`` passes chunks through untouched (no added
latency) while accumulating them; only on a clean ``[DONE]`` completion
is the assembled response stored to L1/L2. An aborted stream stores
nothing. ``replay_sse`` re-emits a cached completion as OpenAI-style
SSE chunks ending in ``data: [DONE]`` (callers tag it with
``X-Gateway-Cache: HIT-L1|HIT-L2``).
"""

import json
from collections.abc import AsyncIterable

from gateway.cache.backend import (
    CachedResponse,
    Embedding,
    SemanticCacheBackend,
    SemanticHit,
)


def _sse_chunk(
    model: str,
    delta: dict,
    finish_reason: str | None = None,
    usage: dict | None = None,
    chunk_id: str = "chatcmpl-cache",
) -> str:
    payload: dict = {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if usage is not None:
        payload["usage"] = usage
    return f"data: {json.dumps(payload)}\n\n"


def sse_content(chunks: list[str]) -> str:
    """Extract assistant text from accumulated OpenAI SSE chunks."""
    parts: list[str] = []
    for chunk in chunks:
        for line in chunk.splitlines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                continue
            try:
                parsed = json.loads(data)
            except ValueError:
                parts.append(data)
                continue
            for choice in parsed.get("choices", []):
                parts.append(choice.get("delta", {}).get("content", ""))
    return "".join(parts)


class StreamingCacheWriter:
    """Async passthrough wrapper that stores completed streams."""

    def __init__(
        self,
        backend: SemanticCacheBackend,
        namespace: str,
        exact_key: str,
        embedding: Embedding | None = None,
        model: str = "",
        ttl_seconds: int = 3600,
        prompt_tokens: int = 0,
    ):
        self.backend = backend
        self.namespace = namespace
        self.exact_key = exact_key
        self.embedding = embedding
        self.model = model
        self.ttl_seconds = ttl_seconds
        self.prompt_tokens = prompt_tokens
        self.stored = False

    async def wrap(self, chunks: AsyncIterable[str]) -> AsyncIterable[str]:
        seen: list[str] = []
        completed = False
        try:
            async for chunk in chunks:
                seen.append(chunk)
                if "[DONE]" in chunk:
                    completed = True
                yield chunk
        except GeneratorExit:
            completed = False
            raise
        finally:
            if completed and not self.stored:
                content = sse_content(seen)
                if content:
                    response = CachedResponse(
                        content=content,
                        model=self.model,
                        prompt_tokens=self.prompt_tokens,
                        completion_tokens=max(1, len(content.split())),
                    )
                    await self.backend.set_exact(
                        self.namespace, self.exact_key, response, self.ttl_seconds
                    )
                    if self.embedding is not None:
                        await self.backend.store_semantic(
                            self.namespace, self.embedding, response, self.ttl_seconds
                        )
                    self.stored = True


async def replay_sse(
    response: CachedResponse, model: str = "", chunk_words: int = 4
) -> AsyncIterable[str]:
    """Yield a cached completion as OpenAI SSE chunks + usage + [DONE]."""
    model = model or response.model
    yield _sse_chunk(model, {"role": "assistant", "content": ""})
    words = response.content.split(" ")
    for i in range(0, max(1, len(words)), chunk_words):
        piece = " ".join(words[i : i + chunk_words])
        if i:
            piece = " " + piece
        yield _sse_chunk(model, {"content": piece})
    usage = {
        "prompt_tokens": response.prompt_tokens,
        "completion_tokens": response.completion_tokens,
        "total_tokens": response.prompt_tokens + response.completion_tokens,
    }
    yield _sse_chunk(model, {}, "stop", usage)
    yield "data: [DONE]\n\n"


def x_cache_header(hit: SemanticHit | None, exact: bool) -> str:
    if exact:
        return "HIT-L1"
    return "HIT-L2" if hit is not None else "MISS"
