"""Render a panel-layout preview of the Grafana dashboard as a PNG.

Reads infra/grafana/dashboards/llm_gateway_overview.json (panel titles +
PromQL) and benchmarks/results/loadtest_summary.json, and draws a dark
preview image at assets/grafana_dashboard.png. This is a *preview
render*, not a live screenshot — docs/demo_script.md gives the exact
3-step commands to capture the real Grafana UI.
"""

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import FancyBboxPatch  # noqa: E402


def main() -> None:
    dashboard = json.loads(
        Path("infra/grafana/dashboards/llm_gateway_overview.json").read_text()
    )
    summary = json.loads(Path("benchmarks/results/loadtest_summary.json").read_text())
    panels = dashboard["panels"]

    fig, axes = plt.subplots(2, 3, figsize=(18, 9))
    fig.patch.set_facecolor("#111318")
    for ax, panel in zip(axes.flat, panels):
        ax.set_facecolor("#181b20")
        ax.axis("off")
        expr = panel["targets"][0]["expr"] if panel.get("targets") else ""
        box = FancyBboxPatch(
            (0.02, 0.08),
            0.96,
            0.84,
            boxstyle="round,pad=0.02,rounding_size=0.03",
            facecolor="#1c1f26",
            edgecolor="#30363d",
        )
        ax.add_patch(box)
        ax.text(
            0.06,
            0.88,
            panel["title"][:52],
            color="#e6edf3",
            fontsize=11,
            weight="bold",
            va="top",
            wrap=True,
        )
        ax.text(
            0.06,
            0.62,
            expr[:110] + ("…" if len(expr) > 110 else ""),
            color="#7ee787",
            fontsize=8,
            family="monospace",
            va="top",
            wrap=True,
        )
    for ax in axes.flat[len(panels) :]:
        ax.axis("off")
    fig.suptitle(
        f"LLM Gateway Overview — dashboard preview (live data: "
        f"{summary['total_requests']} req, overhead p95 "
        f"{summary['overhead_ms']['p95']:.2f} ms, "
        f"cache saved ${summary['cost_saved_usd']:.3f})",
        color="#e6edf3",
        fontsize=15,
        y=0.98,
    )
    fig.text(
        0.5,
        0.02,
        "Preview rendered from infra/grafana/dashboards/llm_gateway_overview.json "
        "· capture the live Grafana UI per docs/demo_script.md (3 steps)",
        ha="center",
        color="#8b949e",
        fontsize=10,
    )
    out = Path("assets/grafana_dashboard.png")
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=160, bbox_inches="tight", facecolor=fig.get_facecolor())
    print(f"wrote {out} ({out.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
