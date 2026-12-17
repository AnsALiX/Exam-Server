"""Samples the sockets of one container during a run. Runs inside the container.

Owner: Member C

    python -m experiments.sampler /evidence/E2/x/1/server --interval 1 --ti-every 5

Design
------
One long-running process instead of a "docker exec" every second: starting a process in
a container costs far more than reading its sockets. Writes until SIGTERM:

- PREFIX.states.jsonl: every interval, the number of TCP sockets in each state (ss -tan)
  and /proc/net/sockstat (sockets in use, orphans, TIME_WAIT, memory)
- PREFIX.ss_ti.txt: every ti_every intervals, "ss -tin" for the exam port: RTT, cwnd and
  retransmissions of each connection, at most max_lines lines each time

It runs on the container's CPUs. In the server container that is the server's CPUs, so
it is kept cheap: one ss call per second, a full ss -ti only every few seconds.
"""

from __future__ import annotations

import argparse
import json
import signal
import subprocess
import time
from collections import Counter
from pathlib import Path

PORT_FILTER = "( sport = :9000 or dport = :9000 )"


def socket_states(text: str) -> dict[str, int]:
    """Count the first column of "ss -Htan"."""
    return dict(Counter(line.split()[0] for line in text.splitlines() if line.strip()))


def sockstat(text: str) -> dict[str, dict[str, int]]:
    """Parse /proc/net/sockstat: "TCP: inuse 5 orphan 0 tw 3 alloc 7 mem 1"."""
    result = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        values = rest.split()
        result[name] = {values[i]: int(values[i + 1]) for i in range(0, len(values) - 1, 2)}
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("prefix", type=Path)
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--ti-every", type=int, default=5)
    parser.add_argument("--max-lines", type=int, default=2000)
    args = parser.parse_args(argv)

    stopping = []
    signal.signal(signal.SIGTERM, lambda *_: stopping.append(True))
    args.prefix.parent.mkdir(parents=True, exist_ok=True)
    with open(f"{args.prefix}.states.jsonl", "a", encoding="utf-8") as states, open(
        f"{args.prefix}.ss_ti.txt", "a", encoding="utf-8"
    ) as details:
        count = 0
        while not stopping:
            started = time.monotonic()
            ss = subprocess.run(["ss", "-Htan"], capture_output=True, text=True).stdout
            sample = {
                "t": round(time.time(), 3),
                "states": socket_states(ss),
                "sockstat": sockstat(Path("/proc/net/sockstat").read_text()),
            }
            states.write(json.dumps(sample) + "\n")
            states.flush()
            if count % args.ti_every == 0:
                ti = subprocess.run(
                    ["ss", "-tin", "state", "established", PORT_FILTER],
                    capture_output=True,
                    text=True,
                ).stdout.splitlines()
                details.write(f"# t={sample['t']} lines={len(ti)}\n")
                details.write("\n".join(ti[: args.max_lines]) + "\n")
                details.flush()
            count += 1
            time.sleep(max(0.0, args.interval - (time.monotonic() - started)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
