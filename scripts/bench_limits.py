"""Measure what one decision of limits.py costs. INDICATIVE ONLY.

    python scripts/bench_limits.py

Run it inside the container. The costs include the loop around each call, so they
are slightly too high.
"""

import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import protocol as p  # noqa: E402
from limits import LimitsConfig, ServerLimits  # noqa: E402
from metrics import Metrics  # noqa: E402
from session import ConnState, ExamConfig  # noqa: E402

CALLS = 100_000
EXAM = ExamConfig(0, 1)  # long over, so waiting times are the normal ones
# So high that the benchmark is never refused unless it wants to be.
OPEN = {"ip_connections_per_second": 1e9, "ip_burst": 10**9}


def request(limits, conn, kind=p.SAVE, token=None):
    limits.request_arrived(conn)
    if limits.admit(conn, kind) is None:
        conn.token = token or conn.token
        limits.release(conn, kind)
    limits.request_replied(conn)


def login(limits, name):
    conn = ConnState("10.0.0.1")
    if limits.connection_opened(conn) is not None:
        raise RuntimeError("the benchmark must not be refused here")
    request(limits, conn, p.LOGIN, f"token-{name}")
    return conn


def cost_us(prepare, threads):
    """prepare(thread number) returns the call to repeat. Microseconds per call."""
    each = CALLS // threads
    barrier = threading.Barrier(threads + 1)

    def work(call):
        barrier.wait()
        for _ in range(each):
            call()

    workers = [threading.Thread(target=work, args=(prepare(i),)) for i in range(threads)]
    for worker in workers:
        worker.start()
    barrier.wait()
    started = time.perf_counter()
    for worker in workers:
        worker.join()
    return (time.perf_counter() - started) / (each * threads) * 1e6


def main():
    print("INDICATIVE ONLY")
    for threads in (1, 8, 64):
        fast = ServerLimits(
            LimitsConfig(token_requests_per_second=1e9, token_burst=10**9, **OPEN),
            EXAM,
            Metrics(),
        )
        empty = ServerLimits(LimitsConfig(**OPEN), EXAM, Metrics())
        slow = ServerLimits(
            LimitsConfig(token_requests_per_second=0.001, **OPEN), EXAM, Metrics()
        )
        full = ServerLimits(LimitsConfig(max_connections=1, **OPEN), EXAM, Metrics())
        login(full, "only")

        def requests(limits):
            def prepare(i):
                conn = login(limits, i)
                return lambda: request(limits, conn)

            return prepare

        def connection(i):
            return lambda: empty.connection_closed(login(empty, i))

        def refused(i):
            conn = ConnState("10.0.0.1")
            return lambda: full.connection_opened(conn)

        print(
            f"{threads:>3} thread(s): accepted request {cost_us(requests(fast), threads):.2f} us, "
            f"refused request {cost_us(requests(slow), threads):.2f} us, "
            f"connect+login+close {cost_us(connection, threads):.2f} us, "
            f"refused connection {cost_us(refused, threads):.2f} us"
        )


if __name__ == "__main__":
    main()
