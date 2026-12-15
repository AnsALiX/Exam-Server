"""Quick benchmark of the two flush policies in store.py. INDICATIVE ONLY.

This is not experiment E3: each case runs once, without a network, server or
confidence interval. Run it inside the container:

    docker run --rm --network none -v "<repo>:/app" exam-server \
        python scripts/bench_store.py [seconds per case]

Each caller is a thread that saves in a loop and waits for each save to return.
Latency is the time that one save() call takes, including waiting for its turn.
"""

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from store import GROUP_COMMIT, PER_SAVE, AnswerStore  # noqa: E402

ANSWER = "x" * 500


def percentile(ordered, share):
    return ordered[min(len(ordered) - 1, int(len(ordered) * share))]


def run_case(policy, callers, seconds):
    with tempfile.TemporaryDirectory(prefix="bench-store-") as folder:
        store = AnswerStore(os.path.join(folder, "exam.db"), policy)
        for i in range(callers):
            store.create_session(f"t{i}", f"student{i}")
        commits_before = store.stats()["commits"]
        times = [[] for _ in range(callers)]
        barrier = threading.Barrier(callers + 1)
        stop = threading.Event()

        def caller(i):
            barrier.wait()
            seq = 0
            while not stop.is_set():
                seq += 1
                started = time.perf_counter()
                store.save(f"t{i}", seq, f"Q{seq % 40}", ANSWER, False)
                times[i].append(time.perf_counter() - started)

        threads = [threading.Thread(target=caller, args=(i,)) for i in range(callers)]
        for thread in threads:
            thread.start()
        barrier.wait()
        started = time.perf_counter()
        time.sleep(seconds)
        stop.set()
        for thread in threads:
            thread.join()
        elapsed = time.perf_counter() - started
        commits = store.stats()["commits"] - commits_before
        store.close()

    ordered = sorted(t for per_caller in times for t in per_caller)
    print(
        f"{policy:<13}{callers:>8}{len(ordered) / elapsed:>10.0f}"
        f"{percentile(ordered, 0.50) * 1000:>10.1f}"
        f"{percentile(ordered, 0.99) * 1000:>10.1f}"
        f"{len(ordered) / commits:>14.1f}",
        flush=True,
    )


def main():
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 5
    print("INDICATIVE ONLY, not experiment E3")
    print(f"{'policy':<13}{'callers':>8}{'saves/s':>10}{'p50 ms':>10}{'p99 ms':>10}{'saves/commit':>14}")
    for policy in (PER_SAVE, GROUP_COMMIT):
        for callers in (1, 50, 500):
            run_case(policy, callers, seconds)


if __name__ == "__main__":
    main()
