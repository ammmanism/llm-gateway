"""Micro-benchmark: guardrail latency on standard payloads (<2ms budget).

Writes benchmarks/results/guardrails.csv (committed evidence for any
latency claim). Usage: python benchmarks/bench_guardrails.py [--iterations N]
"""

import argparse
import csv
import json
import logging
import statistics
import time
from pathlib import Path

from gateway.guardrails import GuardrailPipeline, OutputGuardrails

# Observer logging is measured separately in tests; keep bench output clean
# and exclude console I/O (not guardrail CPU latency) from the numbers.
_log = logging.getLogger("gateway.guardrails")
_log.handlers = [logging.NullHandler()]
_log.propagate = False

BENIGN = (
    "Explain how our Python service should retry failed payment webhooks. "
    "Cover exponential backoff with jitter, idempotency keys per attempt, "
    "dead-letter handling after five failures, and how to surface a concise "
    "summary in the admin dashboard without leaking internal stack traces "
    "to API clients. Include a small code sketch and operational trade-offs "
    "for a team of four engineers shipping weekly releases."
)
WITH_PII = (
    "User jane.doe@example.com (phone +1 (415) 555-0132) reports card "
    "4111 1111 1111 1111 charged twice; our sk-live-9f8e7d6c5b4a3210 key "
    "was pasted in ticket 4821. Summarize the refund steps."
)
SCHEMA = {
    "type": "object",
    "required": ["summary", "severity"],
    "properties": {
        "summary": {"type": "string"},
        "severity": {"type": "string", "enum": ["low", "high"]},
    },
    "additionalProperties": False,
}
VALID_JSON = '{"summary": "retry with backoff", "severity": "low"}'


def timeit_ms(fn, iterations: int) -> tuple[float, float, float]:
    samples = []
    for _ in range(iterations):
        start = time.perf_counter_ns()
        fn()
        samples.append((time.perf_counter_ns() - start) / 1e6)
    samples.sort()
    p50 = statistics.median(samples)
    p95 = samples[min(len(samples) - 1, int(len(samples) * 0.95))]
    return p50, p95, statistics.fmean(samples)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--iterations", type=int, default=2000)
    parser.add_argument("--out", default="benchmarks/results/guardrails.csv")
    args = parser.parse_args()

    pipe = GuardrailPipeline()
    guards = OutputGuardrails()
    rows = [
        (
            "input_benign",
            len(BENIGN),
            timeit_ms(lambda: pipe.check_input(BENIGN), args.iterations),
        ),
        (
            "input_with_pii",
            len(WITH_PII),
            timeit_ms(lambda: pipe.check_input(WITH_PII), args.iterations),
        ),
        (
            "output_schema_valid",
            len(VALID_JSON),
            timeit_ms(lambda: guards.validate(VALID_JSON, SCHEMA), args.iterations),
        ),
    ]
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "payload",
                "bytes",
                "iterations",
                "p50_ms",
                "p95_ms",
                "mean_ms",
                "budget_ms",
            ]
        )
        for name, size, (p50, p95, mean) in rows:
            writer.writerow(
                [
                    name,
                    size,
                    args.iterations,
                    f"{p50:.4f}",
                    f"{p95:.4f}",
                    f"{mean:.4f}",
                    "2.0",
                ]
            )
            print(f"{name}: p50={p50:.4f}ms p95={p95:.4f}ms mean={mean:.4f}ms")
    print(f"wrote {out}")
    payloads = {
        name: {"bytes": size, "p50_ms": p50, "p95_ms": p95, "mean_ms": mean}
        for name, size, (p50, p95, mean) in rows
    }
    report = {
        "iterations": args.iterations,
        "budget_ms": 2.0,
        "under_budget": all(p["p95_ms"] < 2.0 for p in payloads.values()),
        "payloads": payloads,
    }
    json_out = out.with_name("guardrails_latency.json")
    json_out.write_text(json.dumps(report, indent=2) + "\n")
    print(f"wrote {json_out} under_budget={report['under_budget']}")


if __name__ == "__main__":
    main()
