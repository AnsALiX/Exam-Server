"""Summary of a whole run, over all load generator processes.

Owner: Member C

    python -m loadgen.report /results/run1

Design
------
Reads every NAME.summary.json and NAME.events.jsonl of the run, and check.json if the
zero-loss check has run. Latencies are taken from the events and not from the processes'
summaries, because percentiles cannot be averaged. The run is INVALID if any process was
client-bound: its students waited for their own CPU, and their latencies say nothing
about the server. Writes run_summary.json and prints a short table.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path


def percentile(values: list[float], share: float) -> float:
    """Nearest rank: a value that was really measured."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def spread(values: list[float]) -> dict:
    if not values:
        return {"count": 0}
    return {
        "count": len(values),
        "p50": percentile(values, 0.50),
        "p95": percentile(values, 0.95),
        "p99": percentile(values, 0.99),
        "max": max(values),
    }


def summarize(folder: Path) -> dict:
    processes = [json.loads(path.read_text()) for path in sorted(folder.glob("*.summary.json"))]
    latency = defaultdict(list)  # (group, request) -> ms of ACKs
    setup = defaultdict(list)  # group -> ms
    for path in sorted(folder.glob("*.events.jsonl")):
        with open(path, encoding="utf-8") as file:
            for line in file:
                event = json.loads(line)
                if event["e"] == "reply" and event["code"] in ("ACK", "DUPLICATE_OK"):
                    latency[(event["g"], event["request"])].append(event["ms"])
                elif event["e"] == "connect" and event["ok"]:
                    setup[event["g"]].append(event["ms"])
    totals = Counter()
    for process in processes:
        totals.update(process["stats"])
    invalid = [p["name"] for p in processes if not p["guard"]["valid"]]
    check_path = folder / "check.json"
    check = json.loads(check_path.read_text()) if check_path.exists() else None
    return {
        "processes": [
            {
                "name": p["name"],
                "group": p["group"],
                "students": p["students"],
                "verdict": p["verdict"],
                "cpu": p["guard"],
            }
            for p in processes
        ],
        "students": sum(p["students"] for p in processes),
        "verdict": "INVALID (client-bound): " + ", ".join(invalid) if invalid else "VALID",
        "zero_loss": check["verdict"] if check else "NOT CHECKED",
        "totals": dict(sorted(totals.items())),
        "setup_ms": {group: spread(values) for group, values in sorted(setup.items())},
        "latency_ms": {
            f"{group} {request}": spread(values) for (group, request), values in sorted(latency.items())
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Summarize a load generator run")
    parser.add_argument("folder", type=Path)
    args = parser.parse_args(argv)
    summary = summarize(args.folder)
    (args.folder / "run_summary.json").write_text(json.dumps(summary, indent=2))

    print(f"students: {summary['students']}   run: {summary['verdict']}   "
          f"zero-loss: {summary['zero_loss']}")
    for process in summary["processes"]:
        cpu = process["cpu"]
        print(f"  {process['name']:<10} {process['students']:>5} students  CPUs {cpu['cpus']}  "
              f"busy {cpu['busy_samples']}/{cpu['samples']}  highest process "
              f"{cpu['highest']['process']:.0%}, cpuset {cpu['highest']['cpuset']:.0%}  "
              f"{process['verdict']}")
    print("  " + ", ".join(f"{key} {value}" for key, value in summary["totals"].items()))
    print(f"  {'ms':<22}{'count':>7}{'p50':>9}{'p95':>9}{'p99':>9}{'max':>9}")
    rows = [(f"setup {g}", s) for g, s in summary["setup_ms"].items()]
    rows += list(summary["latency_ms"].items())
    for name, s in rows:
        if s["count"]:
            print(f"  {name:<22}{s['count']:>7}{s['p50']:>9.1f}{s['p95']:>9.1f}"
                  f"{s['p99']:>9.1f}{s['max']:>9.1f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
