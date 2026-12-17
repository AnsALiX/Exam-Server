"""Convert a metrics log (JSON lines, see metrics.py) to CSV for plotting.

Owner: Member C (folder); written together with metrics.py, Member B.

    python analysis/metrics_to_csv.py server.jsonl server.csv

Design
------
One line becomes one row. Nested names are joined with dots, for example
latency_ms.SAVE.p99. The input is only read, never changed. A missing value becomes
an empty cell and never 0, because "not measured" and "zero" are different.

A server that was killed can leave one incomplete line. Such lines are skipped and
reported on stderr, so that a gap in the data is never silent.
"""

from __future__ import annotations

import csv
import json
import sys
from typing import Any


def flatten(value: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """Turn {"a": {"b": 1}} into {"a.b": 1}."""
    row: dict[str, Any] = {}
    for key, item in value.items():
        if isinstance(item, dict):
            row.update(flatten(item, f"{prefix}{key}."))
        else:
            row[prefix + key] = item
    return row


def convert(source: str, target: str) -> tuple[int, list[int]]:
    """Return the number of rows written and the numbers of the skipped lines."""
    rows, skipped = [], []
    with open(source, encoding="utf-8", errors="replace") as file:
        for number, line in enumerate(file, 1):
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                skipped.append(number)
                continue
            if isinstance(value, dict):
                rows.append(flatten(value))
            else:
                skipped.append(number)  # the rest of a cut line can be a number
    if not rows:
        raise ValueError(f"{source} contains no samples")

    # All columns of all rows, in the order in which they first appear.
    columns = list(dict.fromkeys(column for row in rows for column in row))
    with open(target, "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, columns, restval="")
        writer.writeheader()
        writer.writerows(rows)  # None is written as an empty cell
    return len(rows), skipped


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit("usage: python analysis/metrics_to_csv.py INPUT.jsonl OUTPUT.csv")
    count, skipped = convert(sys.argv[1], sys.argv[2])
    print(f"wrote {count} rows to {sys.argv[2]}")
    if skipped:
        print(f"WARNING: skipped unreadable lines: {skipped}", file=sys.stderr)


if __name__ == "__main__":
    main()
