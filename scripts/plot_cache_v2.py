"""Plot semantic_cache_v2.csv → assets/semantic_cache_precision_latency.png."""

import argparse
import csv
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", default="benchmarks/results/semantic_cache_v2.csv")
    parser.add_argument("--out", default="assets/semantic_cache_precision_latency.png")
    args = parser.parse_args()

    with Path(args.csv).open(newline="") as fh:
        rows = [{k: float(v) for k, v in row.items()} for row in csv.DictReader(fh)]
    thresholds = [r["threshold"] for r in rows]

    plt.style.use("dark_background")
    fig, axes = plt.subplots(1, 2, figsize=(14, 5))
    fig.patch.set_facecolor("#111318")

    ax = axes[0]
    ax.plot(
        thresholds,
        [r["precision"] for r in rows],
        color="#5ce08a",
        lw=2,
        marker="o",
        label="precision",
    )
    ax.plot(
        thresholds,
        [r["fp_collision_rate"] for r in rows],
        color="#ff5c5c",
        lw=2,
        marker="s",
        label="FP collision rate",
    )
    ax.plot(
        thresholds,
        [r["recall"] for r in rows],
        color="#4cc3ff",
        lw=2,
        marker="^",
        ls="--",
        label="recall",
    )
    ax.set_xlabel("cosine similarity threshold")
    ax.set_ylabel("rate")
    ax.set_ylim(-0.05, 1.05)
    ax.set_title("Precision / FP Collisions vs Threshold", loc="left")
    ax.grid(alpha=0.25)
    ax.legend(frameon=False, fontsize=9)

    ax = axes[1]
    width = 0.35
    positions = list(range(len(thresholds)))
    ax.bar(
        [p - width / 2 for p in positions],
        [r["l1_p99_ms"] for r in rows],
        width=width,
        color="#4cc3ff",
        label="L1 exact p99",
    )
    ax.bar(
        [p + width / 2 for p in positions],
        [r["l2_p99_ms"] for r in rows],
        width=width,
        color="#ffb84c",
        label="L2 semantic p99",
    )
    ax.set_xticks(positions, [str(t) for t in thresholds])
    ax.set_xlabel("cosine similarity threshold")
    ax.set_ylabel("p99 latency (ms)")
    ax.set_title("Hit Latency by Threshold (two replicas, shared Redis)", loc="left")
    ax.grid(alpha=0.25, axis="y")
    ax.legend(frameon=False, fontsize=9)

    fig.suptitle(
        "Semantic Cache v2 — precision/latency sweep "
        f"(replica hit rate {rows[0]['replica_hit_rate']:.0%})",
        fontsize=13,
        y=1.02,
    )
    fig.tight_layout()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=200, bbox_inches="tight", facecolor=fig.get_facecolor())
    print(f"wrote {out} ({out.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
