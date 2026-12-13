"""Hot-path canonical serialization: orjson when available, stdlib fallback.

Canonical form (sorted keys, compact separators, UTF-8 bytes) is what the
L1 exact-hash is computed over, so `{"a":1,"b":2}` and `{"b":2,"a":1}` —
and orjson vs stdlib producers — hash identically.
"""

import json
from typing import Any

try:  # pragma: no cover - exercised implicitly by import in bench/tests
    import orjson

    BACKEND = "orjson"

    def dumps_canonical(obj: Any) -> bytes:
        return orjson.dumps(obj, option=orjson.OPT_SORT_KEYS)

    def loads(data: bytes | str) -> Any:
        return orjson.loads(data)

except ImportError:  # pragma: no cover - fallback path
    BACKEND = "stdlib-json"

    def dumps_canonical(obj: Any) -> bytes:
        return json.dumps(
            obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")

    def loads(data: bytes | str) -> Any:
        if isinstance(data, bytes):
            data = data.decode("utf-8")
        return json.loads(data)
