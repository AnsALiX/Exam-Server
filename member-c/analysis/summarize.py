"""Combines the runs of each experiment into one CSV: mean and 95% CI across seeds.

Owner: Member C

    python -m analysis.summarize E2 E4        # or no names: every experiment with runs

Design
------
Reads evidence/<exp>/<config>/<seed>/summary.json (written by experiments/harness.py) and
never changes them. Only complete, VALID runs count: a client-bound run measured the load
generator, and a folder named <seed>.invalid is not a seed. How many were left out is in
the CSV, so it cannot be hidden.

For every configuration and metric: n, mean, the half-width of the 95% confidence interval
(Student's t, because there are few seeds), min, max and the values of the seeds. With one
seed there is no interval, and the cell stays empty instead of showing 0.

Metrics: SAVE latency p50/p95/p99 (all and per group), connection setup p99, Jain's index
per student and within each group, error and timeout rates, the kernel counters of
interest on the server and the clients, the highest TIME_WAIT count, and the zero-loss
verdict (1 = PASS).

Writes evidence/<exp>/<exp>_summary.csv.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

EVIDENCE = Path(__file__).resolve().parent.parent / "evidence"
# Two-sided 95% quantiles of Student's t, by degrees of freedom.
_T95 = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365, 8: 2.306,
        9: 2.262, 10: 2.228, 12: 2.179, 15: 2.131, 20: 2.086, 30: 2.042}
COUNTERS = ("ListenOverflows", "ListenDrops", "TCPSynRetrans", "TCPTimeouts",
            "SyncookiesSent", "SyncookiesRecv")


def t95(degrees: int) -> float:
    # The next smaller entry: a slightly wider interval, never a narrower one.
    return _T95[max(k for k in _T95 if k <= degrees)] if degrees <= 30 else 1.960


def mean_ci(values: list[float]) -> tuple[float, float | None]:
    n = len(values)
    mean = sum(values) / n
    if n < 2:
        return mean, None
    sd = math.sqrt(sum((v - mean) ** 2 for v in values) / (n - 1))
    return mean, t95(n - 1) * sd / math.sqrt(n)


def metrics(summary: dict) -> dict[str, float | None]:
    clients = summary["clients"]
    row = {
        "save_p50_ms": clients["save_ms"].get("p50"),
        "save_p95_ms": clients["save_ms"].get("p95"),
        "save_p99_ms": clients["save_ms"].get("p99"),
        "setup_p99_ms": clients["setup_ms"].get("p99"),
        "jain_save_latency": clients["jain_save_latency"],
        "jain_saves_acked": clients["jain_saves_acked"],
        "error_rate": clients["error_rate"],
        "timeout_rate": clients["timeout_rate"],
        "zero_loss_pass": 1.0 if summary["zero_loss"] == "PASS" else 0.0,
        "acknowledged": summary["acknowledged"],
    }
    for group, spread in clients["save_ms_by_group"].items():
        row[f"save_p99_ms_{group}"] = spread.get("p99")
    for group, index in clients["jain_save_latency_by_group"].items():
        row[f"jain_save_latency_{group}"] = index
    for counter in COUNTERS:
        server, client_sum = None, 0
        for name, values in summary["counters"].items():
            value = values.get(f"TcpExt{counter}", 0)
            if name == "server":
                server = value
            else:
                client_sum += value
        row[f"server_{counter}"] = server
        row[f"clients_{counter}"] = client_sum
    states = summary["socket_states_max"]
    row["time_wait_max_server"] = states["server"].get("TIME-WAIT", 0)
    row["time_wait_max_clients"] = states["clients"].get("TIME-WAIT", 0)
    return row


def collect(experiment: str) -> tuple[dict, dict, dict]:
    """Per configuration: {metric: [values]}, the settings, and the runs left out."""
    values = defaultdict(lambda: defaultdict(list))
    settings, left_out = {}, defaultdict(list)
    for path in sorted((EVIDENCE / experiment).glob("*/*/summary.json")):
        seed_folder, config = path.parent.name, path.parent.parent.name
        summary = json.loads(path.read_text())
        if not seed_folder.isdigit():
            left_out[config].append(f"{seed_folder}: {summary['verdict']}")
            continue
        if summary.get("status") != "complete" or summary["verdict"] != "VALID":
            left_out[config].append(f"seed {seed_folder}: {summary['verdict']}")
            continue
        settings[config] = summary["settings"]
        for metric, value in metrics(summary).items():
            if value is not None:
                values[config][metric].append(float(value))
    return values, settings, left_out


def write_csv(experiment: str) -> Path | None:
    values, settings, left_out = collect(experiment)
    if not values:
        return None
    path = EVIDENCE / experiment / f"{experiment}_summary.csv"
    with open(path, "w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["experiment", "config", "metric", "n", "mean", "ci95", "min", "max",
                         "values", "time_scale", "left_out"])
        for config in sorted(set(values) | set(left_out)):
            for metric, series in sorted(values.get(config, {}).items()):
                mean, ci = mean_ci(series)
                writer.writerow([
                    experiment, config, metric, len(series), f"{mean:.6g}",
                    "" if ci is None else f"{ci:.6g}", f"{min(series):.6g}", f"{max(series):.6g}",
                    ";".join(f"{v:.6g}" for v in series),
                    settings.get(config, {}).get("time_scale", ""),
                    " | ".join(left_out.get(config, [])),
                ])
            if config not in values:  # every run of it was left out
                writer.writerow([experiment, config, "", 0, "", "", "", "", "", "",
                                 " | ".join(left_out[config])])
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One CSV per experiment")
    parser.add_argument("experiments", nargs="*")
    args = parser.parse_args(argv)
    names = args.experiments or sorted(p.name for p in EVIDENCE.glob("E[0-9]") if p.is_dir())
    for name in names:
        path = write_csv(name)
        print(f"{name}: {path.relative_to(EVIDENCE.parent) if path else 'no valid runs'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
