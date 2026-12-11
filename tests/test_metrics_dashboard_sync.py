"""Contract gate: every dashboard PromQL metric must exist in /metrics.

Parses all PromQL expressions in infra/grafana/dashboards/
llm_gateway_overview.json, extracts referenced metric names, and asserts
each one is a family in the live rendered metrics output — zero orphan
panels. Also validates provisioning YAML, dashboard dark theme/panels,
OTel GenAI span privacy defaults, and the deterministic mock upstream.
"""

import importlib.util
import json
import re
from pathlib import Path

import httpx
import pytest
import yaml

from gateway.telemetry import metrics as gw_metrics
from gateway.telemetry.otel import annotate_span

ROOT = Path(__file__).resolve().parents[1]


def _load_mock_app():
    # tools/ is not on sys.path under the bare `pytest` binary (CI);
    # load by file path so this works under both invocation styles.
    spec = importlib.util.spec_from_file_location(
        "mock_upstream", ROOT / "tools" / "mock_upstream.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.app


mock_app = _load_mock_app()
DASHBOARD = ROOT / "infra/grafana/dashboards/llm_gateway_overview.json"
_PROMQL_WORDS = {
    "rate",
    "sum",
    "by",
    "avg",
    "clamp_min",
    "histogram_quantile",
    "delta",
    "increase",
    "on",
    "ignoring",
    "group_left",
    "group_right",
    "offset",
    "and",
    "or",
    "unless",
    "le",
    "true",
    "false",
    "min",
    "max",
}


def _collect_exprs(node, acc):
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "expr" and isinstance(value, str):
                acc.append(value)
            else:
                _collect_exprs(value, acc)
    elif isinstance(node, list):
        for item in node:
            _collect_exprs(item, acc)


def _dashboard_metric_names() -> set[str]:
    dashboard = json.loads(DASHBOARD.read_text())
    exprs: list[str] = []
    _collect_exprs(dashboard, exprs)
    assert exprs, "dashboard must contain PromQL expressions"
    names: set[str] = set()
    for expr in exprs:
        cleaned = re.sub(r'"[^"]*"', "", expr)  # quoted label values
        cleaned = re.sub(r"\{[^}]*\}", "", cleaned)  # label selectors
        cleaned = re.sub(
            r"\b(?:by|without)\s*\([^)]*\)", "", cleaned
        )  # grouping labels
        # (?<![A-Za-z0-9_:]) keeps e.g. the "e" of 1e-9 out of the tokens.
        for token in re.findall(r"(?<![A-Za-z0-9_:])[a-zA-Z_:][a-zA-Z0-9_:]*", cleaned):
            if token in _PROMQL_WORDS:
                continue
            for suffix in ("_bucket", "_sum", "_count"):
                if token.endswith(suffix):
                    token = token[: -len(suffix)]
                    break
            names.add(token)
    return names


@pytest.fixture(scope="module", autouse=True)
def _seed_metrics():
    """Create labelled children so every family has live samples."""
    gw_metrics.record_request(
        model="mock-model", duration_seconds=0.12, input_tokens=10, output_tokens=5
    )
    gw_metrics.record_proxy_overhead("mock-model", 0.002)
    gw_metrics.record_cache("mock-model", hit=True, saved_usd=0.01)
    gw_metrics.record_cache("mock-model", hit=False)
    gw_metrics.record_cost("mock-model", "mock-primary", 0.02)
    gw_metrics.record_fallback("primary", "secondary")
    gw_metrics.set_circuit_breaker_state("primary", "OPEN")
    gw_metrics.record_guardrail_trigger("pii_redactor", "redact")
    gw_metrics.record_rate_limit_rejected(429)
    gw_metrics.record_rate_limit_rejected(402)


def test_dashboard_promql_metrics_exist_in_live_metrics_output():
    referenced = _dashboard_metric_names()
    assert referenced, "no metrics referenced by dashboard"
    live_families = gw_metrics.metric_families()
    orphans = referenced - live_families
    assert not orphans, f"dashboard references metrics missing from /metrics: {orphans}"


def test_required_metric_families_are_emitted():
    families = gw_metrics.metric_families()
    for metric in [
        "gen_ai_client_operation_duration_seconds",
        "gen_ai_client_token_usage_total",
        "gateway_proxy_overhead_seconds",
        "gateway_semantic_cache_hits_total",
        "gateway_semantic_cache_misses_total",
        "gateway_cost_saved_usd_total",
        "gateway_cost_usd_total",
        "gateway_circuit_breaker_state",
        "gateway_guardrail_triggers_total",
        "gateway_rate_limit_rejected_total",
    ]:
        assert metric in families, metric


def test_dashboard_structure_dark_theme_and_required_panels():
    dashboard = json.loads(DASHBOARD.read_text())
    assert dashboard["style"] == "dark"
    titles = " ".join(p["title"].lower() for p in dashboard["panels"])
    for needle in [
        "rps",
        "overhead",
        "cache hit ratio",
        "usd saved",
        "token",
        "cost burn",
        "circuit breaker",
        "guardrail",
    ]:
        assert needle in titles, needle


def test_provisioning_yaml_syntax_and_wiring():
    ds = yaml.safe_load(
        (ROOT / "infra/grafana/provisioning/datasources/prometheus.yml").read_text()
    )
    entry = ds["datasources"][0]
    assert entry["type"] == "prometheus" and entry["isDefault"] is True
    assert entry["url"] == "http://prometheus:9090"

    prov = yaml.safe_load(
        (ROOT / "infra/grafana/provisioning/dashboards/dashboard.yml").read_text()
    )
    provider = prov["providers"][0]
    assert provider["type"] == "file"
    assert provider["options"]["path"] == "/var/lib/grafana/dashboards"

    prom = yaml.safe_load((ROOT / "infra/prometheus/prometheus.yml").read_text())
    jobs = {j["job_name"]: j for j in prom["scrape_configs"]}
    assert "gateway" in jobs and jobs["gateway"]["metrics_path"] == "/metrics"


def test_compose_stack_shape():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    services = compose["services"]
    for name in [
        "gateway",
        "redis",
        "mock-upstream-primary",
        "mock-upstream-secondary",
        "prometheus",
        "grafana",
    ]:
        assert name in services, name
    gateway = services["gateway"]
    for dependency in ["redis", "mock-upstream-primary", "mock-upstream-secondary"]:
        assert gateway["depends_on"][dependency]["condition"] == "service_healthy"
    grafana_env = services["grafana"]["environment"]
    assert grafana_env["GF_AUTH_ANONYMOUS_ENABLED"] == "true"
    assert grafana_env["GF_AUTH_ANONYMOUS_ORG_ROLE"] == "Viewer"


# ------------------------------------------------------------------ OTel


class _FakeSpan:
    def __init__(self):
        self.attrs: dict = {}

    def set_attribute(self, key, value):
        self.attrs[key] = value


def test_genai_span_attributes_and_privacy_default(monkeypatch):
    monkeypatch.delenv("OTEL_CAPTURE_CONTENT", raising=False)
    span = _FakeSpan()
    annotate_span(
        span,
        response_model="mock-model",
        input_tokens=11,
        output_tokens=7,
        finish_reasons=["stop"],
        cache_hit=True,
        cache_similarity=0.98,
        fallback_used=False,
        guardrail_action="redact",
        cost_usd=0.001,
        prompt="secret prompt",
        completion="secret completion",
    )
    assert span.attrs["gen_ai.response.model"] == "mock-model"
    assert span.attrs["gen_ai.usage.input_tokens"] == 11
    assert span.attrs["gen_ai.usage.output_tokens"] == 7
    assert span.attrs["gen_ai.response.finish_reasons"] == ("stop",)
    assert span.attrs["gateway.cache.hit"] is True
    assert span.attrs["gateway.cache.similarity"] == pytest.approx(0.98)
    assert span.attrs["gateway.cost_usd"] == pytest.approx(0.001)
    # Privacy by default: bodies are never recorded.
    assert "gen_ai.prompt" not in span.attrs
    assert "gen_ai.completion" not in span.attrs

    monkeypatch.setenv("OTEL_CAPTURE_CONTENT", "true")
    span2 = _FakeSpan()
    annotate_span(span2, prompt="p", completion="c")
    assert span2.attrs["gen_ai.prompt"] == "p"


# ------------------------------------------------------------ mock upstream


async def _mock_call(method, path, **kwargs):
    transport = httpx.ASGITransport(app=mock_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://mock") as client:
        return await client.request(method, path, **kwargs)


@pytest.mark.asyncio
async def test_mock_upstream_json_and_streaming():
    health = await _mock_call("GET", "/health")
    assert health.status_code == 200 and health.json()["status"] == "ok"

    payload = {
        "model": "mock-model",
        "messages": [{"role": "user", "content": "hello there"}],
    }
    done = await _mock_call("POST", "/v1/chat/completions", json=payload)
    assert done.status_code == 200
    body = done.json()
    assert "mock response" in body["choices"][0]["message"]["content"]
    assert body["usage"]["total_tokens"] > 0

    streamed = await _mock_call(
        "POST", "/v1/chat/completions", json={**payload, "stream": True}
    )
    assert streamed.status_code == 200
    assert "data: [DONE]" in streamed.text
    assert "chat.completion.chunk" in streamed.text


@pytest.mark.asyncio
async def test_mock_upstream_fault_injection_headers():
    payload = {"messages": [{"role": "user", "content": "hi"}]}
    failed = await _mock_call(
        "POST",
        "/v1/chat/completions",
        json=payload,
        headers={"X-Mock-Fail-Rate": "1.0"},
    )
    assert failed.status_code == 503

    bad = await _mock_call(
        "POST", "/v1/chat/completions", json=payload, headers={"X-Mock-Bad-Json": "1"}
    )
    assert bad.status_code == 200
    assert bad.json()["choices"][0]["message"]["content"] == "{not valid json"
