"""Network-facing guards: SSRF URL allowlist + request body size limit.

SSRF validation is deterministic and offline: it blocks non-http(s)
schemes, embedded credentials, metadata/localhost names, and IP literals
in private/loopback/link-local/reserved ranges — unless the host is
explicitly allowlisted or ``allow_private=True`` (local mock mode).
DNS *names* are checked against the allowlist when one is configured;
resolution-time (rebinding/TOCTOU) checks remain the dialer's job and are
documented here rather than faked with live DNS in unit tests.
"""

import ipaddress
import json
from collections.abc import Iterable, Mapping
from urllib.parse import urlparse

_BLOCKED_NAMES = {"localhost", "metadata.google.internal"}


class SSRFBlockedError(ValueError):
    status_code = 400

    def to_payload(self) -> dict:
        return {"error": {"type": "ssrf_blocked", "message": str(self)}}


class PayloadTooLargeError(ValueError):
    status_code = 413

    def __init__(self, content_length: int, max_bytes: int):
        self.content_length, self.max_bytes = content_length, max_bytes
        super().__init__(
            f"request body {content_length} bytes exceeds limit of {max_bytes} bytes"
        )

    def to_payload(self) -> dict:
        return {
            "error": {
                "type": "payload_too_large",
                "max_bytes": self.max_bytes,
                "content_length": self.content_length,
            }
        }


def _host_allowed(host: str, allowlist: Iterable[str]) -> bool:
    for entry in allowlist:
        entry = entry.strip().lower()
        if entry == host or (entry.startswith(".") and host.endswith(entry)):
            return True
    return False


def validate_upstream_url(
    url: str, allowlist: Iterable[str] = (), allow_private: bool = False
) -> str:
    """Return ``url`` unchanged if safe, else raise ``SSRFBlockedError``."""
    allowlist = tuple(allowlist)
    if not url or not isinstance(url, str):
        raise SSRFBlockedError("upstream URL must be a non-empty string")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise SSRFBlockedError(f"blocked upstream scheme: {parsed.scheme!r}")
    if parsed.username or parsed.password:
        raise SSRFBlockedError("URLs with embedded credentials are blocked")
    try:
        host = (parsed.hostname or "").lower().rstrip(".")
        _ = parsed.port
    except ValueError as exc:
        raise SSRFBlockedError(f"invalid upstream URL: {exc}") from exc
    if not host:
        raise SSRFBlockedError("upstream URL has no host")
    if _host_allowed(host, allowlist):
        return url
    if host in _BLOCKED_NAMES and not allow_private:
        raise SSRFBlockedError(f"blocked upstream host: {host}")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None  # DNS name: allowlist (when configured) is the gate
    if ip is not None:
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ) and not allow_private:
            raise SSRFBlockedError(f"blocked private/reserved upstream IP: {host}")
        return url
    if allowlist and not allow_private:
        raise SSRFBlockedError(f"upstream host not in allowlist: {host}")
    return url


def enforce_content_length(headers: Mapping[str, str], max_bytes: int) -> None:
    """Raise PayloadTooLargeError (413 semantics) when over the limit."""
    raw = headers.get("content-length") or headers.get("Content-Length")
    if raw is None:
        return
    try:
        length = int(raw)
    except (TypeError, ValueError):
        return  # unparsable: let downstream validation reject it
    if length > max_bytes:
        raise PayloadTooLargeError(length, max_bytes)


class MaxBodySizeMiddleware:
    """Pure-ASGI middleware rejecting oversized bodies with 413 upfront."""

    def __init__(self, app, max_bytes: int = 1_000_000):
        self.app, self.max_bytes = app, max_bytes

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in scope.get("headers", [])
            }
            try:
                enforce_content_length(headers, self.max_bytes)
            except PayloadTooLargeError as exc:
                body = json.dumps(exc.to_payload()).encode()
                await send(
                    {
                        "type": "http.response.start",
                        "status": 413,
                        "headers": [
                            ("content-type", b"application/json"),
                            ("content-length", str(len(body)).encode()),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)
