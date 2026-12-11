"""v1.0.0 release-audit regression tests (PR #6 gates 4/5 fixes)."""

import pytest
from fastapi.testclient import TestClient

from gateway.streaming.net_guards import SSRFBlockedError, validate_provider_url
from llm_gateway.core.server import app
from llm_gateway.providers.ollama import OllamaProvider
from llm_gateway.providers.vllm import VLLMProvider


def test_healthz_alias_is_unauthenticated():
    client = TestClient(app, raise_server_exceptions=False)
    assert client.get("/health").status_code == 200
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json()["status"] == "healthy"


def test_main_app_enforces_body_size_limit_413():
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post(
        "/generate",
        content=b"x" * 1_000_001,
        headers={"Authorization": "Bearer sk-demo", "Content-Type": "application/json"},
    )
    assert resp.status_code == 413
    assert resp.json()["error"]["type"] == "payload_too_large"


def test_provider_url_ssrf_validation(monkeypatch):
    monkeypatch.delenv("UPSTREAM_ALLOWLIST", raising=False)
    monkeypatch.delenv("ALLOW_LOCAL_PROVIDERS", raising=False)
    # Local-by-design defaults keep working.
    OllamaProvider()
    VLLMProvider()
    # Metadata endpoint is never implicitly allowed, even for local providers.
    with pytest.raises(SSRFBlockedError):
        OllamaProvider(base_url="http://169.254.169.254/latest")
    # Private LAN requires explicit allowlist.
    with pytest.raises(SSRFBlockedError):
        VLLMProvider(base_url="http://192.168.1.50:8000/v1")
    monkeypatch.setenv("UPSTREAM_ALLOWLIST", "192.168.1.50")
    VLLMProvider(base_url="http://192.168.1.50:8000/v1")
    # Disabling local providers removes the loopback allowance.
    monkeypatch.setenv("ALLOW_LOCAL_PROVIDERS", "false")
    monkeypatch.delenv("UPSTREAM_ALLOWLIST", raising=False)
    with pytest.raises(SSRFBlockedError):
        validate_provider_url("http://localhost:11434", local_by_design=True)
