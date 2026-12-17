"""Measure what recording metrics costs. INDICATIVE ONLY.

    python scripts/bench_metrics.py

Run it inside the container. The costs include the loop around each call, so they
are slightly too high.
"""

import json
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from metrics import Metrics, Sampler  # noqa: E402

CALLS = 200_000


def record_request(metrics):
    metrics.request_started("SAVE")
    metrics.request_finished("SAVE", "ACK", 0.0123)


def cost_us(call, threads=1):
    """Time for each call in microseconds, with all threads sharing the work."""
    each = CALLS // threads
    barrier = threading.Barrier(threads + 1)

    def work():
        barrier.wait()
        for _ in range(each):
            call()

    workers = [threading.Thread(target=work) for _ in range(threads)]
    for worker in workers:
        worker.start()
    barrier.wait()
    started = time.perf_counter()
    for worker in workers:
        worker.join()
    return (time.perf_counter() - started) / (each * threads) * 1e6


def main():
    metrics = Metrics()
    print("INDICATIVE ONLY")
    for threads in (1, 8, 64):
        print(
            f"{threads:>3} thread(s): increment {cost_us(lambda: metrics.increment('bytes_in', 10), threads):.2f} us, "
            f"whole request {cost_us(lambda: record_request(metrics), threads):.2f} us"
        )
    started = time.perf_counter()
    for _ in range(200):
        metrics.snapshot()
    print(f"one snapshot: {(time.perf_counter() - started) / 200 * 1e3:.2f} ms")
    with tempfile.TemporaryDirectory() as folder:
        line = Sampler(metrics, f"{folder}/a.jsonl", interval=60).stop()
    size = len(json.dumps(line))
    print(f"one line: {size} bytes, {size * 3600 / 1e6:.1f} MB per hour at 1 s")


if __name__ == "__main__":
    main()
