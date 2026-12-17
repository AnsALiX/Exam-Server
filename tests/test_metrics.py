"""Tests for metrics.py and analysis/metrics_to_csv.py."""

import asyncio
import csv
import errno
import json
import math
import os
import random
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import metrics as m
import protocol as p
from analysis.metrics_to_csv import convert, flatten
from metrics import Histogram, Metrics, Sampler
from store import AnswerStore

REPO = Path(__file__).parent.parent
linux_only = pytest.mark.skipif(not os.path.exists("/proc/self/stat"), reason="needs /proc")


@pytest.fixture
def metrics():
    metrics = Metrics()
    yield metrics
    metrics.close()


def read_lines(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines()]


def histogram(values):
    result = Histogram()
    for value in values:
        result.add(value)
    return result


# --- Counters and gauges ------------------------------------------------------


def test_updates_from_many_threads_and_tasks_are_exact(metrics):
    threads, tasks, each = 16, 50, 2000

    def one_request():
        metrics.request_started("SAVE")
        metrics.increment("bytes_in", 3)
        metrics.request_finished("SAVE", "DUPLICATE_OK", 0.001, late=True)

    def thread():
        for _ in range(each):
            one_request()

    async def task():
        for i in range(each // 10):
            one_request()
            if i % 10 == 0:
                await asyncio.sleep(0)

    async def event_loop():
        await asyncio.gather(*(task() for _ in range(tasks)))

    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # switch threads as often as possible
    try:
        with ThreadPoolExecutor(threads + 2) as pool:
            calls = [pool.submit(thread) for _ in range(threads)]
            calls.append(pool.submit(asyncio.run, event_loop()))
            # Reading at the same time must not disturb the totals.
            calls.append(pool.submit(lambda: [metrics.snapshot() for _ in range(50)]))
            for call in calls:
                call.result(120)
    finally:
        sys.setswitchinterval(old)

    total = threads * each + tasks * (each // 10)
    snapshot = metrics.snapshot()
    counters = snapshot["counters"]
    for name in (
        "requests.SAVE", "requests_finished", "replies.DUPLICATE_OK", "duplicates", "late_requests",
    ):
        assert counters[name] == total
    assert counters["bytes_in"] == 3 * total
    assert snapshot["latency_ms"]["SAVE"]["count"] == total
    assert snapshot["gauges"]["in_flight"] == 0


class SlowInt(int):
    """Lets other threads run in the middle of "count += amount"."""

    def __radd__(self, other):
        time.sleep(0.001)
        return int(other) + int(self)


class SlowFloat(float):
    def __radd__(self, other):
        time.sleep(0.001)
        return float(other) + float(self)


def test_no_update_is_lost_when_threads_switch_inside_it(metrics):
    """CPython 3.11 does not switch there by itself, so the test above cannot
    show that the lock is needed. This one forces the switch."""

    def work():
        for _ in range(20):
            metrics.increment("bytes_in", SlowInt(1))
            metrics.request_finished("SAVE", "ACK", SlowFloat(0.5))

    with ThreadPoolExecutor(8) as pool:
        for call in [pool.submit(work) for _ in range(8)]:
            call.result(60)
    snapshot, latency = metrics.snapshot_with_latency()
    assert snapshot["counters"]["bytes_in"] == 160
    assert latency["SAVE"].total == 160
    assert latency["SAVE"].sum == 80.0


def test_both_ways_to_record_a_latency_agree(metrics):
    for seconds in (0.0, 0.0001, 0.003, 1.5, 100.0):
        metrics.observe("SAVE", seconds)
        metrics.request_finished("SUBMIT", "ACK", seconds)
    latency = metrics.snapshot_with_latency()[1]
    assert vars(latency["SAVE"]) == vars(latency["SUBMIT"])


def test_connection_gauge_and_close_reasons(metrics):
    for _ in range(7):
        metrics.connection_opened()
    for reason in m.CLOSE_REASONS:
        metrics.connection_closed(reason)
    snapshot = metrics.snapshot()
    assert snapshot["counters"]["connections_accepted"] == 7
    assert all(snapshot["counters"][f"connections_closed.{r}"] == 1 for r in m.CLOSE_REASONS)
    assert snapshot["gauges"]["connections_open"] == 2


def test_in_flight_and_dropped_requests(metrics):
    for _ in range(3):
        metrics.request_started("SAVE")
    metrics.request_finished("SAVE", "ACK", 0.01)
    assert metrics.snapshot()["gauges"]["in_flight"] == 2
    metrics.request_finished("SAVE", None, 0.01)  # taken over, no reply
    snapshot = metrics.snapshot()
    assert snapshot["gauges"]["in_flight"] == 1
    assert snapshot["counters"]["requests_dropped"] == 1
    assert snapshot["latency_ms"]["SAVE"]["count"] == 1
    assert snapshot["counters"]["duplicates"] == snapshot["counters"]["late_requests"] == 0


def test_every_protocol_name_has_a_counter(metrics):
    for kind in p.REQUEST_TYPES:
        metrics.request_started(kind)
        metrics.request_finished(kind, "ACK", 0.001)
    for code in p.ERROR_CODES | {p.DUPLICATE_OK, p.ACK}:
        metrics.increment(f"replies.{code}")
    for code in (p.RATE_LIMITED, p.OVERLOADED):
        metrics.increment(f"rejected.{code}")
    for kind in ("first_frame", "read", "write", "idle"):
        metrics.increment(f"timeouts.{kind}")


def test_misspelled_names_are_errors(metrics):
    with pytest.raises(KeyError):
        metrics.increment("conections_accepted")
    with pytest.raises(KeyError):
        metrics.connection_closed("bored")
    with pytest.raises(KeyError):
        metrics.request_finished("SAVE", "OKAY", 0.1)
    with pytest.raises(ValueError):
        metrics.register_gauge("nope", lambda: 1)
    counters = metrics.snapshot()["counters"]
    assert set(counters) == set(m.COUNTERS) and not any(counters.values())


def test_registered_gauges(metrics):
    assert metrics.snapshot()["gauges"]["sessions"] is None
    metrics.register_gauge("sessions", lambda: 12)
    metrics.register_gauge("pending_write_bytes", lambda: 1 / 0)
    gauges = metrics.snapshot()["gauges"]
    assert gauges["sessions"] == 12
    assert gauges["pending_write_bytes"] is None  # a faulty one spoils nothing else


# --- Histograms ---------------------------------------------------------------


def test_bucket_limits_cover_the_range_with_constant_steps():
    limits = m.BUCKET_LIMITS
    assert limits[0] == 0.0001
    assert limits[-2] < 60 <= limits[-1]
    for lower, upper in zip(limits, limits[1:]):
        assert upper / lower == pytest.approx(10 ** (1 / 20))


@pytest.mark.parametrize(
    "values",
    [
        [i / 1000 for i in range(1, 1001)],  # 1 ms to 1 s, evenly
        [0.002] * 990 + [5.0] * 10,
        [random.Random(1).lognormvariate(-4, 1.5) for _ in range(20_000)],
        [0.5],
    ],
    ids=["even", "slow tail", "lognormal", "single"],
)
def test_percentiles_against_exact_values(values):
    result = histogram(values)
    ordered = sorted(values)
    for share in (0.5, 0.95, 0.99):
        exact = ordered[math.ceil(share * len(ordered)) - 1]
        # Never too low, and at most one bucket (12.2%) too high.
        assert exact <= result.percentile(share) * 1.000001
        assert result.percentile(share) <= exact * 1.1221
    assert result.max == max(values)
    assert result.summary_ms()["mean"] == pytest.approx(1000 * sum(values) / len(values), abs=0.001)


def test_slow_tail_is_visible_in_p99_but_not_in_the_mean():
    summary = histogram([0.002] * 980 + [5.0] * 20).summary_ms()
    assert summary["p50"] < 3 and summary["p99"] == 5000
    assert summary["mean"] < 110


def test_values_outside_the_range():
    result = histogram([0.0, 0.00001, 100.0])
    assert result.total == 3
    assert result.percentile(0.5) == 0.0001
    assert result.percentile(0.99) == 100.0


def test_empty_histogram():
    assert Histogram().summary_ms() == {
        "count": 0, "mean": None, "p50": None, "p95": None, "p99": None, "max": None,
    }


# --- Store --------------------------------------------------------------------


def test_store_figures(metrics, tmp_path):
    store = AnswerStore(str(tmp_path / "exam.db"))
    metrics.attach_store(store)
    store.create_session("t1", "alice")
    first = metrics.snapshot()
    assert first["store"]["commits"] == first["store"]["commit_ms"]["count"] == 1
    for seq in range(1, 6):
        store.save("t1", seq, "Q1", str(seq), False)
    # Each commit time must be taken over once, however often we look.
    for _ in range(3):
        figures = metrics.snapshot()["store"]
        assert figures["commits"] == figures["commit_ms"]["count"] == 6
    assert figures["commit_ms"]["max"] > 0
    assert figures["batch_size"] == {"mean": 1.0, "p50": 1, "max": 1}
    assert metrics.snapshot()["gauges"]["store_queue"] == 0
    store.close()


def test_missed_commit_times_are_reported(metrics, caplog):
    class BusyStore:
        def stats(self):
            return {
                "commits": 5, "failed_commits": 1, "batch_sizes": {1: 2, 10: 3},
                "commit_seconds": [0.001, 0.002], "queue_length": 4,
            }

    metrics.attach_store(BusyStore())
    snapshot = metrics.snapshot()
    assert snapshot["store"]["commit_ms"]["count"] == 2
    assert snapshot["store"]["batch_size"] == {"mean": 6.4, "p50": 10, "max": 10}
    assert snapshot["gauges"]["store_queue"] == 4
    assert "3 commit times were missed" in caplog.text


# --- /proc --------------------------------------------------------------------


@linux_only
def test_process_stats_are_sane(metrics, tmp_path):
    before = metrics.snapshot()["process"]
    assert 5_000_000 < before["rss_bytes"] < 4_000_000_000
    in_use = 0
    for number in range(1000):
        try:
            os.fstat(number)
            in_use += 1
        except OSError as exc:
            assert exc.errno == errno.EBADF
    assert before["open_fds"] == in_use

    files = [open(tmp_path / str(i), "w") for i in range(10)]
    stop = threading.Event()
    threads = [threading.Thread(target=stop.wait) for _ in range(5)]
    for thread in threads:
        thread.start()
    block = bytearray(os.urandom(1) * 50_000_000)
    started = time.process_time()
    while time.process_time() - started < 0.3:
        pass
    after = metrics.snapshot()["process"]
    stop.set()
    for thread in threads:
        thread.join()
    for file in files:
        file.close()

    assert after["open_fds"] - before["open_fds"] == 10
    assert after["threads"] - before["threads"] == 5
    assert after["rss_bytes"] - before["rss_bytes"] > 40_000_000
    assert 0.25 < after["cpu_seconds"] - before["cpu_seconds"] < 3
    assert after["cpu_seconds"] == pytest.approx(time.process_time(), abs=0.5)
    del block


@linux_only
def test_process_stats_work_without_free_file_descriptors():
    """E1 may push the server to this limit. That is when we need the values."""
    code = """
import json, os, resource
import metrics
m = metrics.Metrics()
resource.setrlimit(resource.RLIMIT_NOFILE, (50, 50))
files = []
try:
    while True:
        files.append(os.open("/dev/null", os.O_RDONLY))
except OSError:
    print(json.dumps(m.snapshot()["process"]))
"""
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, cwd=REPO
    )
    assert result.returncode == 0, result.stderr
    values = json.loads(result.stdout)
    assert values["open_fds"] == 50
    assert values["rss_bytes"] > 0 and values["threads"] == 1


# --- Sampler ------------------------------------------------------------------


def test_sampler_writes_valid_lines_at_the_expected_rate(metrics, tmp_path):
    path = tmp_path / "logs" / "server.jsonl"
    sampler = Sampler(metrics, str(path), interval=0.1)
    time.sleep(2.05)
    final = sampler.stop()
    lines = read_lines(path)
    samples, last = lines[:-1], lines[-1]
    assert 17 <= len(samples) <= 20
    assert all(line["type"] == "sample" for line in samples)
    assert last["type"] == "final" and last == final
    gaps = [b["time"] - a["time"] for a, b in zip(samples, samples[1:])]
    assert 80 < sum(gaps) / len(gaps) < 125
    for line in lines:
        assert set(line["counters"]) == set(m.COUNTERS)
        assert {"gauges", "latency_ms", "store", "process", "interval"} <= set(line)


def test_each_sample_reaches_the_file_at_once(metrics, tmp_path):
    path = tmp_path / "a.jsonl"
    sampler = Sampler(metrics, str(path), interval=1)
    deadline = time.monotonic() + 10
    while not (content := path.read_bytes()):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    seen_at = time.time() * 1000
    sampler.stop()
    # Without a flush, it would stay in the buffer until the next sample.
    assert seen_at - json.loads(content)["time"] < 700


def test_default_interval_is_one_second(metrics, tmp_path):
    sampler = Sampler(metrics, str(tmp_path / "a.jsonl"))
    time.sleep(2.5)
    sampler.stop()
    assert len(read_lines(tmp_path / "a.jsonl")) == 3  # two samples and the final line


def test_sampler_does_not_drift_when_samples_are_slow(metrics, tmp_path):
    metrics.register_gauge("sessions", lambda: time.sleep(0.05) or 1)
    sampler = Sampler(metrics, str(tmp_path / "a.jsonl"), interval=0.1)
    time.sleep(2.05)
    sampler.stop()
    # Waiting 0.1 s after each sample would give only 13.
    assert len(read_lines(tmp_path / "a.jsonl")) - 1 >= 17


def test_interval_shows_a_spike_that_the_whole_run_hides(metrics, tmp_path):
    path = tmp_path / "a.jsonl"
    for _ in range(10_000):
        metrics.observe("SUBMIT", 0.002)
    sampler = Sampler(metrics, str(path), interval=60)
    for _ in range(50):
        metrics.observe("SUBMIT", 3.0)
    final = sampler.stop()
    assert final["latency_ms"]["SUBMIT"]["p99"] < 3
    assert final["interval"]["latency_ms"]["SUBMIT"]["count"] == 50
    assert final["interval"]["latency_ms"]["SUBMIT"]["p50"] >= 3000


def test_restart_after_a_cut_line(metrics, tmp_path):
    path = tmp_path / "a.jsonl"
    Sampler(metrics, str(path), interval=60).stop()
    whole = path.read_bytes()
    path.write_bytes(whole + whole[:100])  # killed while writing
    Sampler(metrics, str(path), interval=60).stop()
    lines = path.read_bytes().splitlines()
    assert len(lines) == 3
    json.loads(lines[0]), json.loads(lines[2])


def test_sampling_survives_a_failure(metrics, tmp_path, caplog):
    class BrokenOnce:
        calls = 0

        def stats(self):
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("store is closed")
            return {
                "commits": 0, "failed_commits": 0, "batch_sizes": {},
                "commit_seconds": [], "queue_length": 0,
            }

    metrics.attach_store(BrokenOnce())
    sampler = Sampler(metrics, str(tmp_path / "a.jsonl"), interval=0.05)
    time.sleep(0.5)
    assert sampler.stop() is not None
    assert "store is closed" in caplog.text
    assert len(read_lines(tmp_path / "a.jsonl")) > 3


@linux_only
def test_samples_survive_sigkill(tmp_path):
    path = tmp_path / "a.jsonl"
    code = (
        "import sys, time, metrics\n"
        "metrics.Sampler(metrics.Metrics(), sys.argv[1], 0.05)\n"
        "time.sleep(60)\n"
    )
    child = subprocess.Popen([sys.executable, "-c", code, str(path)], cwd=REPO)
    deadline = time.monotonic() + 10
    while not path.exists() or path.read_bytes().count(b"\n") < 5:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    child.send_signal(signal.SIGKILL)
    child.wait()
    complete = path.read_bytes().split(b"\n")[:-1]
    assert len(complete) >= 5
    for line in complete:
        json.loads(line)


# --- CSV ----------------------------------------------------------------------


def test_csv_round_trip(metrics, tmp_path):
    source, target = tmp_path / "a.jsonl", tmp_path / "a.csv"
    sampler = Sampler(metrics, str(source), interval=0.05)
    for i in range(30):
        metrics.request_started("SAVE")
        metrics.request_finished("SAVE", "ACK", i / 1000)
        time.sleep(0.01)
    sampler.stop()

    count, skipped = convert(str(source), str(target))
    expected = [flatten(line) for line in read_lines(source)]
    with open(target, newline="", encoding="utf-8") as file:
        rows = list(csv.DictReader(file))
    assert count == len(rows) == len(expected) and skipped == []
    for row, values in zip(rows, expected):
        assert set(row) == set(values)
        for name, value in values.items():
            if value is None:
                assert row[name] == ""  # not measured is not the same as 0
            elif isinstance(value, str):
                assert row[name] == value
            else:
                assert float(row[name]) == value
    assert rows[-1]["counters.requests.SAVE"] == "30"
    assert rows[-1]["counters.duplicates"] == "0"
    assert float(rows[-1]["latency_ms.SAVE.max"]) == 29


def test_csv_script_reports_cut_lines(tmp_path):
    source, target = tmp_path / "a.jsonl", tmp_path / "a.csv"
    source.write_text('{"a": {"b": 1}}\n{"a": {"b": \n{"a": {"b": 2}, "c": null}\n')
    before = source.read_bytes()
    result = subprocess.run(
        [sys.executable, str(REPO / "analysis" / "metrics_to_csv.py"), str(source), str(target)],
        capture_output=True, text=True,
    )
    assert result.returncode == 0
    assert "skipped unreadable lines: [2]" in result.stderr
    assert target.read_text().split() == ["a.b,c", "1,", "2,"]
    assert source.read_bytes() == before


def test_csv_refuses_a_file_without_samples(tmp_path):
    (tmp_path / "a.jsonl").write_text("")
    with pytest.raises(ValueError):
        convert(str(tmp_path / "a.jsonl"), str(tmp_path / "a.csv"))
