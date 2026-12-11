# Postmortem 001 — Chaos resilience audit (PRs #1–#4)

- **Status:** Closed — all invariants below are covered by regression tests.
- **Scope:** Fault-injection findings across the Lua rate limiter, virtual
  key budgets, circuit-breaker router, guardrails, and SSE metering.
  Each entry: symptom → root cause → invariant added → regression test.

## 1. Lua float truncation silently zeroed USD budgets

- **Symptom:** Budget reservation reported `remaining_usd = 0.0` with
  `spent_usd = 0.0` while the request was admitted — accounting was wrong
  by two orders of magnitude for cent-level amounts.
- **Root cause:** Redis converts Lua *number* replies to integers. The
  budget script returned `0.10`/`0.20`; clients received `0`.
- **Invariant:** Every fractional value crossing the Lua boundary
  (USD amounts, `retry_after`, reset timestamps) is returned as a
  **string** and parsed client-side.
- **Regression test:** `tests/test_gateway_resilience.py::test_auth_middleware_402_allowlist_and_cost_recording`
  and the atomic-reserve assertions in the virtual-key store tests.
- **Residual risk:** the pre-existing `llm_gateway/auth/budget_enforcer.py`
  uses the same numeric-return pattern and should get the same fix.

## 2. `NOSCRIPT` storms after script-cache eviction

- **Symptom:** After `SCRIPT FLUSH` (deploy scripts, Redis failover), the
  first requests per process would error instead of recovering.
- **Root cause:** `EVALSHA` against a flushed cache raises `NOSCRIPT`;
  the limiter treated any Redis exception as an outage.
- **Invariant:** `NOSCRIPT` ⇒ reload via `SCRIPT LOAD` and retry
  **exactly once**; only then apply the outage policy.
- **Regression test:** `test_script_load_caching_and_noscript_recovery`
  (PR #1) and chaos test 2 (`test_script_flush_during_active_traffic_recovers`),
  which flushes mid-traffic and asserts every in-flight check completes.

## 3. Shadow provider hang could stall the primary path

- **Symptom:** A hanging canary/shadow upstream kept follow-up work (and
  its task) alive indefinitely; unbounded mirroring under load leaked tasks.
- **Root cause:** Fire-and-forget `create_task` with no timeout and no
  concurrency bound.
- **Invariant:** Shadow calls run in a **bounded, tracked** task set with
  a hard `asyncio.wait_for` timeout and a drop counter at saturation; the
  primary result never awaits them.
- **Regression test:** `test_shadow_mirror_does_not_block_when_shadow_hangs`
  (PR #1) and chaos test 3 for the primary-path analogue (dispatch
  timeout → breaker → failover inside a bounded SLA).

## 4. Schema validation latency blew the 2 ms guardrail budget

- **Symptom:** Micro-benchmark p95 for output validation was **3.51 ms**
  against a 2 ms budget (`benchmarks/results/guardrails.csv`, first run).
- **Root cause:** `jsonschema` validator construction (metaclass
  selection + `check_schema`) ran on *every* request.
- **Invariant:** Compiled validators are cached per schema
  (`functools.lru_cache` on the canonical schema JSON); per-request work
  is parse + `iter_errors` only.
- **Regression evidence:** re-run p95 **0.20 ms**
  (`benchmarks/results/guardrails_latency.json`, `under_budget: true`),
  plus corrected class instantiation (`validator_for` returns a class)
  caught by `test_valid_json_passes_through`.

## 5. SSE disconnects leaked concurrency slots (and finalizer tasks)

- **Symptom:** Clients aborting mid-stream left in-flight slots occupied;
  a naive task-count assertion also showed a pending
  `async_generator_athrow` finalizer task after `aclose()`.
- **Root cause:** Cleanup lived on the success path; generator-close
  finalization is asynchronous and settles over several loop turns.
- **Invariant:** Telemetry emission and slot release happen in a
  `finally:` block exactly once, with `status="aborted"` on
  `GeneratorExit`/`CancelledError`; tests assert slot release immediately
  and zero leaked tasks after a bounded finalizer settle.
- **Regression test:** `tests/test_streaming_metering.py` (disconnect +
  cancellation cases) and chaos test 4 (truncated stream + abort).

## 6. CI-only import failure masked by local invocation style

- **Symptom:** PR #3 CI failed at collection:
  `ModuleNotFoundError: No module named 'tools'`, while local runs passed.
- **Root cause:** Local `python -m pytest` puts the cwd on `sys.path`;
  CI's bare `pytest` binary does not, and `tools/` is not a packaged
  distribution.
- **Invariant:** Tests must not depend on cwd-relative imports; load
  sibling executables by file path (`importlib.util.spec_from_file_location`).
- **Regression test:** `tests/test_metrics_dashboard_sync.py` now passes
  under bare `pytest` in CI (PR #10 checks green after fix commit `c875378`).

## 7. Load-test “overhead” was misclassified during failover

- **Symptom:** Fault-injection scenario reported 17 ms gateway overhead
  p95, apparently breaching the 5 ms SLO, despite the handler doing
  sub-millisecond work.
- **Root cause:** The measurement subtracted only the *successful*
  upstream attempt; failed attempts and retry backoff (including
  Windows timer overshoot on `asyncio.sleep`) were counted as overhead.
- **Invariant:** Overhead attribution accumulates **all** upstream
  attempt time plus measured per-request backoff (via `ContextVar`) and
  subtracts both; the definition is documented in
  `benchmarks/run_loadtest.py`.
- **Regression evidence:** corrected manifest run — overhead p50
  **0.57 ms**, p95 **1.73 ms**, p99 **2.77 ms** over 756 requests with
  120/120 injected 503s absorbed by failover and zero user-facing errors
  (`benchmarks/results/loadtest_summary.json`, chart
  `assets/gateway_loadtest.png`).

## Open follow-ups

- Apply the string-return fix to `llm_gateway/auth/budget_enforcer.py` (§1).
- Wire `src/gateway/*` components into `core/server.py` behind the
  existing app (deliberately deferred per PR scope).
- DNS-rebinding (SSRF TOCTOU) validation at dial time for dynamic
  upstream URLs (see `src/gateway/streaming/net_guards.py` docstring).
