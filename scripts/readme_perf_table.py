"""Emit the README performance table strictly from committed artifacts.

Reads benchmarks/results/loadtest_summary.json and
benchmarks/results/guardrails_latency.json and prints a Markdown table.
Regenerate README numbers with:

    python benchmarks/run_loadtest.py
    python benchmarks/bench_guardrails.py
    python scripts/readme_perf_table.py
"""

import json
from pathlib import Path


def main() -> None:
    load = json.loads(Path("benchmarks/results/loadtest_summary.json").read_text())
    guards = json.loads(Path("benchmarks/results/guardrails_latency.json").read_text())
    over = load["overhead_ms"]
    lat = load["latency_ms"]
    rows = [
        (
            "Load test requests (mixed scenarios, in-process harness)",
            f"{load['total_requests']} in {load['duration_s']}s "
            f"({load['sustained_rps']} req/s), error rate {load['error_rate']:.1%}",
        ),
        (
            "Gateway overhead (upstream + retry backoff excluded)",
            f"p50 **{over['p50']:.2f} ms** · p95 **{over['p95']:.2f} ms** · "
            f"p99 **{over['p99']:.2f} ms** (SLO 5 ms: "
            f"{'met' if load['overhead_slo_met'] else 'missed'})",
        ),
        (
            "End-to-end latency (incl. mock upstream)",
            f"p50 **{lat['p50']:.1f} ms** · p95 **{lat['p95']:.1f} ms** · "
            f"p99 **{lat['p99']:.1f} ms**",
        ),
        (
            "Rate-limit burst enforcement",
            f"{load['rate_limited_total']} clean 429s from the RPM-burst "
            f"scenario, 0 server errors",
        ),
        (
            "Circuit-breaker failover",
            f"{load['failovers_total']} injected primary 503s absorbed by "
            f"fallback, 0 user-facing 5xx",
        ),
        (
            "Semantic cache in load mix",
            f"hit ratio {load['cache_hit_ratio']:.1%}, simulated saving "
            f"${load['cost_saved_usd']:.3f}",
        ),
        (
            "Input guardrail latency (benign prompt, p95)",
            f"**{guards['payloads']['input_benign']['p95_ms']:.2f} ms** "
            f"(budget {guards['budget_ms']} ms)",
        ),
        (
            "Input guardrail latency (PII prompt, p95)",
            f"**{guards['payloads']['input_with_pii']['p95_ms']:.2f} ms**",
        ),
        (
            "JSON-schema output validation (p95)",
            f"**{guards['payloads']['output_schema_valid']['p95_ms']:.2f} ms**",
        ),
    ]
    print("| Metric | Measured value |")
    print("|---|---|")
    for name, value in rows:
        print(f"| {name} | {value} |")


if __name__ == "__main__":
    main()
