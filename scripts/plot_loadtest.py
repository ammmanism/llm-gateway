"""Generate assets/gateway_loadtest.png from load-test manifest data.

Reads benchmarks/results/loadtest_summary.json +
benchmarks/results/loadtest_timeseries.csv (produced by
benchmarks/run_loadtest.py or the k6 suite) and renders a high-DPI
dark publication chart with three panels:

1. Sustained RPS & Error Rate
2. P50/P95/P99 Gateway Overhead ms with the 5 ms SLO line
3. Cache Hit Ratio & Simulated Cost Saved

Usage: python scripts/plot_loadtest.py [--summary FILE] [--timeseries FILE]
                                       [--out assets/gateway_loadtest.png]
"""

import argparse
import csv
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402


def _load_rows(path: Path) -> list[dict[str, float]]:
    with path.open(newline="") as fh:
        return [{k: float(v) for k, v in row.items()} for row in csv.DictReader(fh)]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary", default="benchmarks/results/loadtest_summary.json")
    parser.add_argument(
        "--timeseries", default="benchmarks/results/loadtest_timeseries.csv"
    )
    parser.add_argument("--out", default="assets/gateway_loadtest.png")
    parser.add_argument("--dpi", type=int, default=200)
    args = parser.parse_args()

    summary = json.loads(Path(args.summary).read_text())
    rows = _load_rows(Path(args.timeseries))
    seconds = [r["second"] for r in rows]

    plt.style.use("dark_background")
    fig, axes = plt.subplots(1, 3, figsize=(18, 5.2))
    fig.patch.set_facecolor("#111318")

    # Panel 1: sustained RPS + error rate.
    ax = axes[0]
    ax.plot(
        seconds,
        [r["rps"] for r in rows],
        color="#4cc3ff",
        lw=2,
        marker="o",
        ms=4,
        label="RPS",
    )
    ax.set_xlabel("elapsed (s)")
    ax.set_ylabel("requests/s")
    ax.set_title("Sustained RPS & Error Rate", loc="left", fontsize=12)
    ax.grid(alpha=0.25)
    twin = ax.twinx()
    twin.bar(
        seconds,
        [r["error_rate"] * 100 for r in rows],
        width=0.6,
        color="#ff5c5c",
        alpha=0.65,
        label="error %",
    )
    twin.set_ylabel("error %")
    twin.set_ylim(0, 5)
    handles1, labels1 = ax.get_legend_handles_labels()
    handles2, labels2 = twin.get_legend_handles_labels()
    ax.legend(
        handles1 + handles2,
        labels1 + labels2,
        loc="upper right",
        fontsize=8,
        frameon=False,
    )

    # Panel 2: gateway overhead percentiles vs 5ms SLO.
    ax = axes[1]
    ax.plot(
        seconds,
        [r["overhead_p95_ms"] for r in rows],
        color="#ffb84c",
        lw=2,
        marker="o",
        ms=4,
        label="overhead p95",
    )
    ax.axhline(5.0, color="#ff5c5c", ls="--", lw=1.6, label="5 ms SLO")
    ax.set_xlabel("elapsed (s)")
    ax.set_ylabel("gateway overhead (ms)")
    ax.set_title(
        "Gateway Overhead (subtracted upstream latency)", loc="left", fontsize=12
    )
    ax.grid(alpha=0.25)
    overall = summary.get("overhead_ms", {})
    ax.annotate(
        f"overall p50={overall.get('p50', 0):.2f}ms\n"
        f"p95={overall.get('p95', 0):.2f}ms p99={overall.get('p99', 0):.2f}ms",
        xy=(0.03, 0.96),
        xycoords="axes fraction",
        va="top",
        fontsize=9,
    )
    ax.legend(loc="lower right", fontsize=8, frameon=False)

    # Panel 3: cache economics.
    ax = axes[2]
    cumulative_saved = []
    running = 0.0
    for row in rows:
        running += row["cost_saved_usd"]
        cumulative_saved.append(running)
    ax.bar(
        seconds,
        [r["cache_hits"] for r in rows],
        width=0.6,
        color="#5ce08a",
        alpha=0.8,
        label="cache hits/s",
    )
    ax.set_xlabel("elapsed (s)")
    ax.set_ylabel("cache hits per second")
    ax.set_title("Cache Hits & Simulated Cost Saved", loc="left", fontsize=12)
    ax.grid(alpha=0.25)
    twin = ax.twinx()
    twin.plot(
        seconds,
        cumulative_saved,
        color="#c792ff",
        lw=2,
        marker="o",
        ms=4,
        label="cumulative USD saved",
    )
    twin.set_ylabel("cumulative USD saved ($)")
    handles1, labels1 = ax.get_legend_handles_labels()
    handles2, labels2 = twin.get_legend_handles_labels()
    ax.legend(
        handles1 + handles2,
        labels1 + labels2,
        loc="upper right",
        fontsize=8,
        frameon=False,
    )
    ax.annotate(
        f"cost saved ${summary.get('cost_saved_usd', 0):.3f}",
        xy=(0.03, 0.96),
        xycoords="axes fraction",
        va="top",
        fontsize=9,
    )

    fig.suptitle(
        f"llm-gateway load test — {summary.get('total_requests', '?')} requests, "
        f"error rate {summary.get('error_rate', 0):.1%}, "
        f"{summary.get('rate_limited_total', 0)} clean 429s, "
        f"{summary.get('failovers_total', 0)} failovers absorbed "
        f"(mode: {summary.get('mode', '?')})",
        fontsize=13,
        y=1.02,
    )
    fig.tight_layout()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=args.dpi, bbox_inches="tight", facecolor=fig.get_facecolor())
    print(f"wrote {out} ({out.stat().st_size} bytes, dpi={args.dpi})")


if __name__ == "__main__":
    main()
