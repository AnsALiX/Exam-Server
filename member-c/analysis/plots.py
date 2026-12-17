"""Figures from the experiment CSVs: one PNG per figure.

Owner: Member C

    python -m analysis.plots E2 E4        # or no names: every experiment with a CSV

Design
------
Reads evidence/<exp>/<exp>_summary.csv (analysis/summarize.py) and writes
evidence/<exp>/figures/<exp>_<figure>.png. The CSV is the table behind every figure.

- save_latency: SAVE p50, p95 and p99 for each configuration
- save_p99_by_group: SAVE p99 of the lab, hostel and mobile groups
- fairness: Jain's index of the students' mean SAVE latency within each group
- counters: one small panel per kernel counter and TIME_WAIT count that is not zero

Bars show the mean over the seeds; the whiskers the 95% confidence interval, when there
is more than one seed. A run with a compressed exam is labeled with its time scale in the
subtitle, because its request rate per student is that many times higher.

Colours: the first three slots of a validated categorical palette (blue, orange, aqua),
which stay apart for colour-blind readers. A group keeps its colour in every figure. Two of
the three are light on white, so every bar also has its value printed, and every chart with
more than one series has a legend.
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections import defaultdict
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # files only, no window
import matplotlib.pyplot as plt  # noqa: E402

EVIDENCE = Path(__file__).resolve().parent.parent / "evidence"
SERIES = ("#257de0", "#f47230", "#00b894")  # slots 1 to 3; checked with validate_palette.js
GROUP_COLOURS = dict(zip(("lab", "hostel", "mobile"), SERIES))
INK, INK_SOFT, GRID = "#191919", "#666666", "#e6e6e6"


def read(experiment: str) -> tuple[dict, list[str], float]:
    """{config: {metric: (mean, ci, n)}}, the configurations in order, the time scale."""
    table, order, scale = defaultdict(dict), [], 1.0
    with open(EVIDENCE / experiment / f"{experiment}_summary.csv", encoding="utf-8") as file:
        for row in csv.DictReader(file):
            if not row["metric"]:
                continue
            if row["config"] not in order:
                order.append(row["config"])
            ci = float(row["ci95"]) if row["ci95"] else None
            table[row["config"]][row["metric"]] = (float(row["mean"]), ci, int(row["n"]))
            if row["time_scale"]:
                scale = max(scale, float(row["time_scale"]))
    return table, order, scale


def style(ax) -> None:
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(INK_SOFT)
    ax.tick_params(colors=INK_SOFT, labelcolor=INK)
    ax.yaxis.grid(True, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)


def subtitle(experiment: str, scale: float, seeds: int) -> str:
    parts = [f"mean of {seeds} seed{'s' if seeds != 1 else ''}"]
    parts.append("whiskers: 95% CI" if seeds > 1 else "1 seed: no confidence interval")
    text = " · ".join(parts)
    if scale != 1:
        # Own line: on a narrow figure the joined text runs off the right edge.
        text += f"\ntime scale {scale:g}x: exam compressed, {scale:g}x the request rate per student"
    return text


def grouped_bars(experiment, title, table, order, scale, metrics, names, colours, unit, path):
    """Bars per configuration, one series per metric."""
    present = [(m, n, c) for m, n, c in zip(metrics, names, colours) if any(m in table[k] for k in order)]
    if not present:
        return None
    seeds = max(table[k][m][2] for k in order for m, _, _ in present if m in table[k])
    fig, ax = plt.subplots(figsize=(max(6.0, 1.3 * len(order) * len(present) / 2 + 3), 4.2), dpi=150)
    width = 0.8 / len(present)
    for i, (metric, name, colour) in enumerate(present):
        xs, heights, errors = [], [], []
        for j, config in enumerate(order):
            if metric in table[config]:
                mean, ci, _ = table[config][metric]
                xs.append(j - 0.4 + width * (i + 0.5))
                heights.append(mean)
                errors.append(ci or 0)
        bars = ax.bar(xs, heights, width, color=colour, edgecolor="white", linewidth=2,
                      label=name if len(present) > 1 else None)
        if any(errors):
            ax.errorbar(xs, heights, yerr=errors, fmt="none", ecolor=INK_SOFT, elinewidth=1, capsize=3)
        ax.bar_label(bars, labels=[f"{h:.3g}" for h in heights], padding=2, fontsize=7, color=INK)
    ax.set_xticks(range(len(order)), order, rotation=20 if len(order) > 4 else 0, ha="right" if len(order) > 4 else "center")
    ax.set_ylabel(unit, color=INK)
    style(ax)
    if len(present) > 1:
        # Right of the plot, so it never covers a bar or its value label.
        ax.legend(frameon=False, fontsize=8, labelcolor=INK, loc="upper left", bbox_to_anchor=(1.01, 1))
    fig.suptitle(f"{experiment}: {title}", color=INK, fontsize=11, x=0.02, ha="left")
    ax.set_title(subtitle(experiment, scale, seeds), color=INK_SOFT, fontsize=7.5, loc="left")
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)
    return path


def counters(experiment, table, order, scale, path):
    """Small multiples: each counter on its own axis, because their scales differ."""
    names = sorted({m for k in order for m in table[k]
                    if (m.startswith(("server_", "clients_")) or m.startswith("time_wait"))
                    and any(table[c].get(m, (0,))[0] for c in order)})
    if not names:
        return None
    columns = min(3, len(names))
    rows = (len(names) + columns - 1) // columns
    fig, axes = plt.subplots(rows, columns, figsize=(3.6 * columns, 2.8 * rows + 0.8), dpi=150, squeeze=False)
    seeds = 1
    for ax, metric in zip(axes.flat, names):
        values = [table[c].get(metric, (0.0, None, 0)) for c in order]
        seeds = max(seeds, *(v[2] for v in values))
        bars = ax.bar(range(len(order)), [v[0] for v in values], 0.6, color=SERIES[0], edgecolor="white", linewidth=2)
        if any(v[1] for v in values):
            ax.errorbar(range(len(order)), [v[0] for v in values], yerr=[v[1] or 0 for v in values],
                        fmt="none", ecolor=INK_SOFT, elinewidth=1, capsize=3)
        ax.bar_label(bars, labels=[f"{v[0]:.3g}" for v in values], padding=2, fontsize=7, color=INK)
        ax.set_title(metric.replace("_", " "), color=INK, fontsize=8, loc="left")
        ax.set_xticks(range(len(order)), order, fontsize=7, rotation=20 if len(order) > 3 else 0)
        style(ax)
    for ax in list(axes.flat)[len(names):]:
        ax.set_visible(False)
    fig.suptitle(f"{experiment}: kernel counters and TIME_WAIT (counts per run)\n"
                 f"{subtitle(experiment, scale, seeds)}", color=INK, fontsize=9, x=0.02, ha="left")
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)
    return path


def plot(experiment: str) -> list[Path]:
    table, order, scale = read(experiment)
    folder = EVIDENCE / experiment / "figures"
    folder.mkdir(exist_ok=True)
    groups = ("lab", "hostel", "mobile")
    made = [
        grouped_bars(experiment, "SAVE latency", table, order, scale,
                     ("save_p50_ms", "save_p95_ms", "save_p99_ms"), ("p50", "p95", "p99"), SERIES,
                     "milliseconds", folder / f"{experiment}_save_latency.png"),
        grouped_bars(experiment, "SAVE p99 by client group", table, order, scale,
                     [f"save_p99_ms_{g}" for g in groups], groups, [GROUP_COLOURS[g] for g in groups],
                     "milliseconds", folder / f"{experiment}_save_p99_by_group.png"),
        grouped_bars(experiment, "fairness within each group\n(Jain's index of mean SAVE latency, 1 = equal)",
                     table, order, scale, [f"jain_save_latency_{g}" for g in groups], groups,
                     [GROUP_COLOURS[g] for g in groups], "Jain's index", folder / f"{experiment}_fairness.png"),
        counters(experiment, table, order, scale, folder / f"{experiment}_counters.png"),
    ]
    return [path for path in made if path is not None]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One PNG per figure")
    parser.add_argument("experiments", nargs="*")
    args = parser.parse_args(argv)
    names = args.experiments or sorted(p.parent.name for p in EVIDENCE.glob("E[0-9]/E[0-9]_summary.csv"))
    for name in names:
        for path in plot(name):
            print(path.relative_to(EVIDENCE.parent))
    return 0


if __name__ == "__main__":
    sys.exit(main())
