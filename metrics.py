"""Server-side counters, gauges and latency histograms.

Owner: Member B
Requirement F9 of the assignment brief (observability) and its metrics list in
section 4.3.

Design
------
All three servers record through this module, so their numbers have the same
meaning and can be compared. Every second, a background thread appends all values
to a file as one JSON line. Nothing is written for each request: that would cost
time on every request and distort what we measure.

What each metric is for:

    connections_accepted, _closed   E1 failure point, E2 burst, E4 who closes
    rejected, rejections,           E1 and E7: effect of the limits, by code, and by
      close_wait_full                 phase and reason (recorded by limits.py)
    requests, replies               throughput and error rate (brief 4.3)
    timeouts                        E6 dead peers, E7 slow clients
    duplicates                      E5: retries after lost ACKs
    late_requests                   E3: arrivals in the grace window
    bytes_in, bytes_out             E6 and E8: throughput
    gauge in_flight                 Little's Law (brief 4.4) and overload
    gauge store_queue               E3: waiting for the disk
    gauge pending_write_bytes       E6 and E8: clients that read slowly
    latency_ms                      E1, E3, E8: mean, p95 and p99 (brief 4.3)
    store (commit time, batch size) E3: cost of durability
    process (CPU, memory, files)    E1: resources at 2,000 clients

Latency is server-side: from the complete frame to the reply being written. The
time on the network is measured by the load generator.

Why histograms: keeping every value needs memory that grows with the load, and an
average hides the few students who had a very slow reply.

Why fixed buckets: every run and every server uses the same limits, so histograms
can be compared, and the difference between two samples is again a valid histogram.
That is how the percentiles of the last interval are made. Limits chosen from the
data would change from run to run. They grow by a constant factor, because latencies
here range from 0.1 ms to 60 s: the error is at most about 12% everywhere. Equal
steps would be either far too coarse at 1 ms or far too many.

Why one lock: "count += 1" reads, adds and writes. Python does not promise that no
other thread runs in between, which would lose an update. CPython 3.11 happens not to
switch threads there, but we do not rely on that. The lock also keeps the values of
one request together in every sample. It is held only for a few additions and never
during input or output, so it is also safe to use from an event loop.

How a server uses this module
-----------------------------
    metrics = Metrics()
    metrics.attach_store(store)
    metrics.register_gauge("sessions", ...)
    sampler = Sampler(metrics, path)

- connection_opened() after every accept(), also for a connection that is refused.
- Nothing for refusals by the limits: limits.py records them itself.
- request_started() when a frame is complete, and request_finished() when its reply
  is written. Call both for every request, also when the reply is None.
- increment("replies.BAD_FRAME") for a corrupted frame, which is not a request.
- connection_closed() exactly once for each opened connection.
- sampler.stop() at shutdown, before store.close().
"""

from __future__ import annotations

import errno
import json
import logging
import math
import os
import threading
import time
from bisect import bisect_left
from collections.abc import Callable
from pathlib import Path
from typing import Any

import protocol as p

log = logging.getLogger(__name__)

# --- Names --------------------------------------------------------------------

# "error" includes every close after an error message, such as BAD_FRAME or a
# session replaced by a newer login. "rst_takeover" is the reset after RESUME.
CLOSE_REASONS = ("normal", "idle", "error", "overload", "rst_takeover")
TIMEOUTS = ("first_frame", "read", "write", "idle")
REJECT_CODES = (p.RATE_LIMITED, p.OVERLOADED)
# Phase and reason of each refusal by limits.py.
REJECTIONS = (
    "before_login.max_connections",
    "before_login.ip_rate",
    "before_login.ip_connections",
    *(
        f"{phase}.{reason}"
        for phase in ("before_login", "after_login")
        for reason in ("in_flight", "connection_requests", "unregistered")
    ),
    "after_login.token_rate",
)
REPLY_CODES = (p.ACK, p.DUPLICATE_OK, *sorted(p.ERROR_CODES))
REQUEST_TYPES = tuple(sorted(p.REQUEST_TYPES))

# All names exist from the start. Every sample then has the same fields, and a
# misspelled name raises an error instead of creating a new counter.
COUNTERS = (
    "connections_accepted",
    *(f"connections_closed.{reason}" for reason in CLOSE_REASONS),
    *(f"rejected.{code}" for code in REJECT_CODES),
    *(f"rejections.{name}" for name in REJECTIONS),
    # Connections that were reset because too many were already waiting to close.
    "close_wait_full",
    *(f"requests.{kind}" for kind in REQUEST_TYPES),
    "requests_finished",
    # Finished without a reply, because another connection took over.
    "requests_dropped",
    *(f"replies.{code}" for code in REPLY_CODES),
    *(f"timeouts.{kind}" for kind in TIMEOUTS),
    "duplicates",
    "late_requests",
    "bytes_in",
    "bytes_out",
)

# Read by calling a function that the server registers. None until then.
REGISTERED_GAUGES = ("sessions", "pending_write_bytes")

# --- Histogram ----------------------------------------------------------------

BUCKETS_PER_DECADE = 20  # each limit is 10^(1/20), or 12.2%, above the previous one
_SMALLEST = 0.0001  # 0.1 ms
_LARGEST = 60.0
# Upper limits in seconds. One more bucket holds everything above the last limit.
BUCKET_LIMITS = [
    _SMALLEST * 10 ** (i / BUCKETS_PER_DECADE)
    for i in range(
        math.ceil(BUCKETS_PER_DECADE * math.log10(_LARGEST / _SMALLEST)) + 1
    )
]


class Histogram:
    """Counts of durations in fixed buckets. Not locked: see Metrics."""

    def __init__(self) -> None:
        self.counts = [0] * (len(BUCKET_LIMITS) + 1)
        self.total = 0
        self.sum = 0.0
        self.max = 0.0

    def add(self, seconds: float) -> None:
        self.counts[bisect_left(BUCKET_LIMITS, seconds)] += 1
        self.total += 1
        self.sum += seconds
        if seconds > self.max:
            self.max = seconds

    def copy(self) -> Histogram:
        other = Histogram()
        other.counts = self.counts.copy()
        other.total, other.sum, other.max = self.total, self.sum, self.max
        return other

    def since(self, earlier: Histogram) -> Histogram:
        """Return only what was added after earlier, an older copy of this one."""
        other = Histogram()
        other.counts = [now - then for now, then in zip(self.counts, earlier.counts)]
        other.total = self.total - earlier.total
        other.sum = self.sum - earlier.sum
        # The exact maximum of the interval is not known. This one is never too low.
        other.max = self.max
        return other

    def percentile(self, share: float) -> float | None:
        """Return the value that share of all durations do not exceed.

        The result is the upper limit of the bucket, so it may be up to 12% too
        high but never too low. A target such as "p99 under 1 s" is therefore never
        reported as met when it was not.
        """
        if self.total == 0:
            return None
        rank = math.ceil(share * self.total)
        seen = 0
        for index, count in enumerate(self.counts):
            seen += count
            if seen >= rank:
                break
        if index == len(BUCKET_LIMITS):
            return self.max  # above the last limit; the maximum is all we know
        return min(BUCKET_LIMITS[index], self.max)

    def summary_ms(self) -> dict[str, float | None]:
        """Return count, mean, percentiles and maximum, in milliseconds."""

        def ms(seconds: float | None) -> float | None:
            return None if seconds is None else round(seconds * 1000, 3)

        return {
            "count": self.total,
            "mean": ms(self.sum / self.total) if self.total else None,
            "p50": ms(self.percentile(0.50)),
            "p95": ms(self.percentile(0.95)),
            "p99": ms(self.percentile(0.99)),
            "max": ms(self.max) if self.total else None,
        }


def _batch_summary(sizes: dict[int, int]) -> dict[str, float | None]:
    """Exact figures, because batch sizes are small whole numbers."""
    total = sum(sizes.values())
    if total == 0:
        return {"mean": None, "p50": None, "max": None}
    seen = 0
    for size in sorted(sizes):
        seen += sizes[size]
        if seen >= total / 2:
            break
    operations = sum(size * count for size, count in sizes.items())
    return {"mean": round(operations / total, 2), "p50": size, "max": max(sizes)}


# --- Process statistics -------------------------------------------------------


class ProcessStats:
    """CPU, memory, files and threads of this process, from /proc/self.

    The files stay open. In E1 the server may run out of file descriptors, and
    opening /proc would then fail at the very moment we want to measure.
    """

    def __init__(self) -> None:
        try:
            self._stat = os.open("/proc/self/stat", os.O_RDONLY)
            self._statm = os.open("/proc/self/statm", os.O_RDONLY)
        except FileNotFoundError:
            self._stat = None  # not Linux; all values are None
            return
        self._ticks = os.sysconf("SC_CLK_TCK")
        self._page = os.sysconf("SC_PAGE_SIZE")

    def read(self) -> dict[str, float | int | None]:
        if self._stat is None:
            return dict.fromkeys(("cpu_seconds", "rss_bytes", "open_fds", "threads"))
        # The second field is the program name in brackets and may contain spaces,
        # so start counting after the last bracket.
        fields = os.pread(self._stat, 4096, 0).rpartition(b")")[2].split()
        # Fields 14, 15 and 20 in "man proc"; the first one here is number 3.
        user, system, threads = int(fields[11]), int(fields[12]), int(fields[17])
        resident_pages = int(os.pread(self._statm, 4096, 0).split()[1])
        return {
            "cpu_seconds": (user + system) / self._ticks,
            "rss_bytes": resident_pages * self._page,
            "open_fds": self._open_fds(),
            "threads": threads,
        }

    @staticmethod
    def _open_fds() -> int | None:
        try:
            # Listing the folder opens one more file, which is not ours to count.
            return len(os.listdir("/proc/self/fd")) - 1
        except OSError as exc:
            if exc.errno != errno.EMFILE:
                raise
            # No descriptor is left to list them with, so all are in use.
            return os.sysconf("SC_OPEN_MAX")

    def close(self) -> None:
        if self._stat is not None:
            os.close(self._stat)
            os.close(self._statm)
            self._stat = None


# --- Metrics ------------------------------------------------------------------


class Metrics:
    """All metrics of one server. Safe to use from threads and event loops."""

    def __init__(self) -> None:
        # Guards the counters and the latency histograms.
        self._lock = threading.Lock()
        self._counters = dict.fromkeys(COUNTERS, 0)
        self._latency = {kind: Histogram() for kind in REQUEST_TYPES}

        self._gauges: dict[str, Callable[[], float]] = {}
        self._started = time.monotonic()
        self._started_at = time.time_ns() // 1_000_000

        # Only snapshots use what follows. A lock of their own keeps them from
        # ever holding up a request.
        self._snapshot_lock = threading.Lock()
        self._process = ProcessStats()
        self._store: Any = None
        self._store_commits = 0
        self._commit_times = Histogram()

    # --- Recording ------------------------------------------------------------

    def increment(self, name: str, amount: int = 1) -> None:
        """Add amount to one of COUNTERS."""
        with self._lock:
            self._counters[name] += amount

    def observe(self, request_type: str, seconds: float) -> None:
        """Add one latency without counting a request."""
        with self._lock:
            self._latency[request_type].add(seconds)

    def connection_opened(self) -> None:
        self.increment("connections_accepted")

    def connection_closed(self, reason: str) -> None:
        """reason is one of CLOSE_REASONS."""
        self.increment(f"connections_closed.{reason}")

    def rejected(self, code: str, phase: str, reason: str) -> None:
        """limits.py refused a connection or request. See REJECTIONS."""
        with self._lock:
            self._counters[f"rejections.{phase}.{reason}"] += 1
            self._counters[f"rejected.{code}"] += 1

    def request_started(self, request_type: str) -> None:
        """A frame with this request is complete. Take the start time here."""
        self.increment(f"requests.{request_type}")

    def request_finished(
        self,
        request_type: str,
        code: str | None,
        seconds: float,
        late: bool = False,
    ) -> None:
        """The reply is written, or there is none.

        code is "ACK", "DUPLICATE_OK" or an error code, and None if the connection
        was taken over. seconds is the time since the frame was complete, measured
        with time.perf_counter(). late is true for a SAVE or SUBMIT that arrived in
        the grace window and was acknowledged.
        """
        bucket = bisect_left(BUCKET_LIMITS, seconds)
        # One lock for all of it: cheaper, and no sample sees half an update.
        # No function calls inside. CPython can switch threads at a call, and all
        # others then queue for the lock. With Histogram.add() here, a request cost
        # about 70 us instead of 1.5 us under 8 busy threads (bench_metrics.py).
        with self._lock:
            counters = self._counters
            if code is None:
                counters["requests_dropped"] += 1
            else:
                counters[f"replies.{code}"] += 1
                histogram = self._latency[request_type]
                histogram.counts[bucket] += 1
                histogram.total += 1
                histogram.sum += seconds
                if seconds > histogram.max:
                    histogram.max = seconds
                if code == p.DUPLICATE_OK:
                    counters["duplicates"] += 1
                if late:
                    counters["late_requests"] += 1
            # Last, so that a wrong name raises before in_flight has changed.
            counters["requests_finished"] += 1

    # --- Connecting other parts -----------------------------------------------

    def register_gauge(self, name: str, read: Callable[[], float]) -> None:
        """Set the function that returns one of REGISTERED_GAUGES.

        It is called about once a second in the sampler's thread, so it must be
        safe to call there, and quick.
        """
        if name not in REGISTERED_GAUGES:
            raise ValueError(f"unknown gauge: {name!r}")
        self._gauges[name] = read

    def attach_store(self, store: Any) -> None:
        """Include the figures of store.AnswerStore.stats()."""
        self._store = store

    # --- Reading --------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """Return all current values. Percentiles cover the whole run."""
        return self.snapshot_with_latency()[0]

    def snapshot_with_latency(self) -> tuple[dict[str, Any], dict[str, Histogram]]:
        """Like snapshot(), plus copies of the histograms behind it."""
        with self._snapshot_lock:
            with self._lock:
                # Only copy here. Percentiles are calculated after the release.
                counters = self._counters.copy()
                latency = {kind: h.copy() for kind, h in self._latency.items()}
            store, queue_length = self._read_store()
            gauges = {
                "connections_open": counters["connections_accepted"]
                - sum(counters[f"connections_closed.{r}"] for r in CLOSE_REASONS),
                "in_flight": sum(counters[f"requests.{k}"] for k in REQUEST_TYPES)
                - counters["requests_finished"],
                "store_queue": queue_length,
                **{name: self._read_gauge(name) for name in REGISTERED_GAUGES},
            }
            snapshot = {
                "time": time.time_ns() // 1_000_000,
                # Tells runs apart when a restarted server uses the same file.
                "started_at": self._started_at,
                "uptime_s": round(time.monotonic() - self._started, 3),
                "counters": counters,
                "gauges": gauges,
                "latency_ms": {kind: h.summary_ms() for kind, h in latency.items()},
                "store": store,
                "process": self._process.read(),
            }
        return snapshot, latency

    def _read_gauge(self, name: str) -> float | None:
        read = self._gauges.get(name)
        if read is None:
            return None
        try:
            return read()
        except Exception as exc:
            # Broad on purpose: a faulty gauge must not cost us all other values.
            log.error("gauge %s failed: %s", name, exc)
            return None

    def _read_store(self) -> tuple[dict[str, Any], int | None]:
        """Read the store and add its new commit times to our histogram."""
        stats = {"commits": 0, "failed_commits": 0, "batch_sizes": {}}
        queue_length = None
        if self._store is not None:
            stats = self._store.stats()
            queue_length = stats["queue_length"]
            # The store keeps its latest commit times. The newest ones, as many as
            # there were commits since the last call, are not in the histogram yet.
            new = stats["commits"] - self._store_commits
            self._store_commits = stats["commits"]
            times = stats["commit_seconds"]
            if new > len(times):
                log.warning("%d commit times were missed", new - len(times))
            if new:
                for seconds in times[-new:]:
                    self._commit_times.add(seconds)
        return {
            "commits": stats["commits"],
            "failed_commits": stats["failed_commits"],
            "commit_ms": self._commit_times.summary_ms(),
            "batch_size": _batch_summary(stats["batch_sizes"]),
        }, queue_length

    def close(self) -> None:
        """Close the files in /proc. Snapshots then have no process values."""
        with self._snapshot_lock:
            self._process.close()


# --- Sampler ------------------------------------------------------------------


class Sampler:
    """Appends one JSON line to a file every interval seconds.

    Besides the snapshot, each line has "interval": CPU use and latency since the
    previous line. Percentiles of a whole run would hide a short spike, such as the
    one at the deadline, behind an hour of normal requests.
    """

    def __init__(self, metrics: Metrics, path: str, interval: float = 1.0) -> None:
        if interval <= 0:
            raise ValueError("interval must be above 0")
        self._metrics = metrics
        self._interval = interval
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._file = open(path, "ab")
        # A server that was killed may have left half a line. End it, so that it
        # cannot damage our first one.
        if self._file.tell() > 0:
            with open(path, "rb") as file:
                file.seek(-1, os.SEEK_END)
                if file.read(1) != b"\n":
                    self._file.write(b"\n")

        self._previous, self._previous_latency = metrics.snapshot_with_latency()
        self._stop = threading.Event()
        # daemon: a server that ends without stop() must not hang.
        self._thread = threading.Thread(
            target=self._run, name="metrics-sampler", daemon=True
        )
        self._thread.start()

    def _run(self) -> None:
        # Planned times, not "sleep 1 s after the last sample": the time a sample
        # takes would otherwise add up, and the lines would drift apart.
        due = time.monotonic() + self._interval
        while not self._stop.wait(max(0, due - time.monotonic())):
            self._write("sample")
            due += self._interval
            behind = time.monotonic() - due
            if behind > 0:
                # The machine was too busy. Skip the missed times rather than write
                # several lines at once.
                due += math.ceil(behind / self._interval) * self._interval

    def _write(self, kind: str) -> dict[str, Any] | None:
        try:
            snapshot, latency = self._metrics.snapshot_with_latency()
            line = {"type": kind, **snapshot, "interval": self._changes(snapshot, latency)}
            self._previous, self._previous_latency = snapshot, latency
            self._file.write(json.dumps(line, allow_nan=False).encode() + b"\n")
            # To the operating system, so that a killed server loses nothing. No
            # fsync: it would compete with the store for the disk.
            self._file.flush()
            return line
        except Exception as exc:
            # Broad on purpose: a full disk or a closed store must stop neither the
            # exam nor the sampling. The gap is visible in the file.
            log.error("metrics sample failed: %s", exc)
            return None

    def _changes(
        self, snapshot: dict[str, Any], latency: dict[str, Histogram]
    ) -> dict[str, Any]:
        seconds = snapshot["uptime_s"] - self._previous["uptime_s"]
        cpu = snapshot["process"]["cpu_seconds"]
        cpu_before = self._previous["process"]["cpu_seconds"]
        known = cpu is not None and cpu_before is not None and seconds > 0
        result: dict[str, Any] = {
            "seconds": round(seconds, 3),
            # 100 is one full CPU.
            "cpu_percent": round(100 * (cpu - cpu_before) / seconds, 1) if known else None,
            "latency_ms": {},
        }
        for kind, histogram in latency.items():
            summary = histogram.since(self._previous_latency[kind]).summary_ms()
            del summary["max"]  # not known for an interval
            result["latency_ms"][kind] = summary
        return result

    def stop(self) -> dict[str, Any] | None:
        """Write the final line (type "final"), close the file, return the line.

        Returns None if the line could not be written. Call it once.
        """
        self._stop.set()
        self._thread.join()
        final = self._write("final")
        self._file.close()
        return final
