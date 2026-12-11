# 2-Minute Demo Script (Loom walkthrough)

Total runtime: ~2 minutes. Stack: the 1-command compose stack
(gateway + Redis + 2 mock upstreams + Prometheus + Grafana), zero paid
API keys. Record at 1080p, slide-deck closed, terminal + browser only.

## Before you hit record (3 capture steps for the Grafana screenshot)

1. **Boot the stack** (terminal, repo root):
   ```bash
   docker compose up -d --build
   curl -s http://localhost:8000/health   # gateway up
   curl -s http://localhost:3000/api/health  # grafana up
   ```
2. **Generate live data** so panels are populated:
   ```bash
   make loadtest   # python fallback runner (or: k6 run benchmarks/loadtest_k6.js)
   ```
   Then open <http://localhost:3000> → *LLM Gateway Overview*.
   Anonymous Viewer is enabled — no login needed.
3. **Capture the screenshot** at `assets/grafana_dashboard.png`:
   browser DevTools → "Capture screenshot" (or your OS snipping tool),
   frame the full dashboard, save/overwrite `assets/grafana_dashboard.png`,
   then commit it. (The file committed in PR #5 is a panel-layout preview
   rendered from the dashboard JSON by
   `python scripts/render_dashboard_preview.py`; replace it with this
   live capture when recording.)

## Minute 0:00 — Positioning (10 seconds)

> "llm-gateway is the production ingress in front of your inference
> stack: auth, budgets, rate limits, guardrails, cache, failover,
> telemetry — every number on this page is reproducible from a
> committed CSV/JSON artifact."

Show the README top-fold: badges, ecosystem diagram, lifecycle diagram.

## Minute 0:20 — One-command proof

```bash
docker compose up -d
make loadtest
```

Point at `assets/gateway_loadtest.png`: overhead p95 **1.73 ms** against
the 5 ms SLO line, 150 clean 429s, 120/120 failovers absorbed, $0.312
simulated cache saving — all from `benchmarks/results/loadtest_summary.json`.

## Minute 0:50 — Sandbox click-through (no install)

Open <http://localhost:8080/demo> (or the Render sandbox URL), click in
order and narrate the status + `x-latency-ms` line under each result:

1. **PII redaction** — email/card/key in the prompt; upstream sees
   placeholders, client sees restored values.
2. **Injection block** — 400 `guardrail_blocked` with rule IDs.
3. **JSON-schema repair** — mock returns prose; one bounded repair
   retry returns schema-valid JSON (422 if it ever failed twice).
4. **Circuit-breaker failover** — primary forced to 503
   (`X-Mock-Fail-Rate: 1.0`); `x-fallback-used: true`, still 200.
5. **Semantic cache hit** — second identical prompt: `x-cache-hit: true`.

## Minute 1:30 — Grafana + chaos story

Switch to Grafana `:3000`: RPS by model/status, overhead vs E2E
latency, cache economics, breaker state. Mention the chaos suite by
name (`tests/chaos/test_chaos_resilience.py`): Redis drop, `SCRIPT
FLUSH`, hanging upstream, truncated SSE, thundering herd — and ADR 001
for why the Lua limiter is atomic. Close on the repo layout:
`src/gateway/{middleware,auth,resilience,guardrails,streaming,telemetry}`.
