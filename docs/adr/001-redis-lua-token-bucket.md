# ADR 001 — Atomic Redis Lua token bucket for RPM/TPM rate limiting

- **Status:** Accepted (implemented in PR #1, hardened by the chaos suite in PR #4)
- **Date:** 2026-12-11
- **Deciders:** Staff Backend & AI Infrastructure

## Context

The gateway enforces per-virtual-key RPM (requests/min) and TPM
(tokens/min) limits, returning standard `X-RateLimit-*` headers and 429s.
The first implementation (superseded) used a Redis pipeline in two
round-trips: `HMGET tokens,last_update` → compute refill client-side →
`HMSET` the new balance. Between the read and the write, other instances
read the same stale balance and also admitted traffic — a classic
read-modify-write race. Under a thundering herd the limiter silently
overshoots its configured limit, which is exactly when limits matter most.

## Decision

Enforce both buckets with **one Lua script executed atomically by Redis**
via cached `EVALSHA` (`SCRIPT LOAD` once per process):

- The script refills the request bucket and the token bucket, computes the
  wait imposed by *either* deficit, and deducts **only if both afford the
  cost** — denial never partially deducts.
- Redis executes Lua scripts atomically, so check-and-deduct is race-free
  across processes with no locks, no `WATCH` retry loops, and a single
  network round-trip per admission decision.
- On a `NOSCRIPT` reply (script cache flushed, Redis restart, failover)
  the limiter reloads the script and retries **exactly once**, then falls
  back to the configured `RATE_LIMIT_FAIL_MODE` (`open`|`closed`).
- Fractional results (`retry_after`, reset timestamps, USD amounts in the
  sibling budget script) are returned as **strings**: Redis truncates Lua
  number replies to integers, which silently turned `$0.10` remaining
  budget into `0` during testing (see postmortem 001).

## Alternatives considered

| Option | Why rejected |
|---|---|
| Read-modify-write pipeline (original) | Non-atomic across instances; overshoot under concurrency (demonstrated by the herd test losing exactly this invariant). |
| `WATCH`/`MULTI` optimistic transactions | Correct but retry-loop latency under contention, and two buckets means two watched keys with frequent aborts during bursts. |
| Per-instance in-memory buckets | Limits multiply by instance count; no global per-key guarantee. |
| Fixed-window `INCR` counters | Atomic, but allows 2× bursts at window boundaries and cannot express token-weighted (TPM) costs with refill semantics. |

## Consequences

- **Latency:** one Redis round-trip per request; headers ride the same
  script's return value. Script text is cached by SHA after first load.
- **Failure modes are explicit:** Redis down ⇒ `fail_open` (serve,
  log) or `fail_closed` (503, never an unhandled 500), per
  `RATE_LIMIT_FAIL_MODE`.
- **Operational caveat:** anything that flushes the script cache
  (`SCRIPT FLUSH`, restart) costs one reload; the chaos suite injects
  exactly this mid-traffic and asserts zero leaked `NOSCRIPT` errors.
- **Script management:** the Lua text is versioned with the code; a
  deploy changes the SHA atomically, old cached copies are harmless.

## Evidence

- `tests/test_gateway_resilience.py::test_script_load_caching_and_noscript_recovery`
- `tests/chaos/test_chaos_resilience.py::test_thundering_herd_atomic_limit_and_deterministic_guards`
  — 50 concurrent checks against a 10 RPM bucket admit **exactly 10**.
- Load-manifest run (PR #4): burst scenario of 160 requests against a
  10 RPM key produced 10 admissions and 150 clean 429s, 0 errors
  (`benchmarks/results/loadtest_summary.json`).
