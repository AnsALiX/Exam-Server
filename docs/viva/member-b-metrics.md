# Viva notes: metrics.py (Member B)

Code: [metrics.py](../../metrics.py), and
[metrics_to_csv.py](../../analysis/metrics_to_csv.py) in Member C's folder. Tests:
[test_metrics.py](../../tests/test_metrics.py). Benchmark:
[bench_metrics.py](../../scripts/bench_metrics.py).

The code and these notes were generated with Claude Code, as recorded in
[AI_DECLARATION.md](../../AI_DECLARATION.md). Say so if asked. Read the code next to
these notes, and practise the answers in your own words.

## The idea in one minute

Each server reports what happens to one `Metrics` object: a connection opened, a request
finished, a timeout. Recording only adds to numbers in memory. Once a second, a `Sampler`
thread writes all numbers to a file as one JSON line. All three servers use the same code, so
their numbers mean the same thing and can be compared in E1. This serves requirement F9 and
section 4.3 of the brief.

## The main parts

| Part | Purpose |
|------|---------|
| `COUNTERS` | The fixed list of counter names |
| `Histogram` | Counts durations in fixed buckets and calculates percentiles |
| `ProcessStats` | CPU, memory, open files and threads, from `/proc/self` |
| `Metrics` | Holds everything; the servers call it |
| `Sampler` | Writes one JSON line per second, and a final line at shutdown |
| `convert()` in `metrics_to_csv.py` | Turns the JSON lines into a CSV table |

## Walkthrough

### Counters and gauges

A counter only goes up. A gauge is a value right now. Two gauges are calculated from counters,
so they always agree with them:

- open connections = accepted − closed
- requests in flight = started − finished

The store's queue length comes from `store.stats()`. The servers must register functions for
`sessions` and `pending_write_bytes`. Until they do, these are empty (`None`), not 0.

### `request_finished()`

Counts the reply, the latency, and whether it was a duplicate or late, all under one lock. The
histogram update is written out here instead of calling `Histogram.add()`. Question 3 explains
why.

### `Histogram`

There are 20 buckets for every factor of 10, from 0.1 ms to 60 s, so each limit is 12.2% above
the previous one. `percentile()` counts through the buckets until it has passed, for example, 99%
of the values, and returns the upper limit of that bucket. Within this range the result can be up
to 12.2% too high, but never too low.

### `snapshot()`

Copies the numbers under the lock, releases it, and only then calculates percentiles. Requests
wait only for the copy.

### `ProcessStats`

Keeps its files in `/proc` open. In E1 the server may run out of file descriptors, and opening
them would fail exactly when we need the values.

### `Sampler`

- Uses planned times (1 s, 2 s, 3 s, ...), so the time a sample takes does not add up.
- Adds an `interval` part: CPU use and latency since the previous line.
- Hands each line to the operating system at once, so a killed server process loses no written
  samples. It does not force them to the disk, because that would compete with the store.
- If a sample fails, it logs the error and continues.

## What recording costs

Measured with `bench_metrics.py` in the Docker container on the development laptop (Python 3.11,
4 CPUs), three runs. These are indicative values, not experiment results.

| Operation | Cost |
|-----------|------|
| One counter update | about 0.4 µs (0.35 to 0.73) |
| One whole request (started and finished) | about 1.5 µs (1.36 to 1.79) with 1, 8 or 64 threads |
| One snapshot | 0.04 to 0.07 ms, once a second |
| One line in the file | 2.4 KB, about 9 MB per hour |

At 2,000 requests per second, recording them takes about 3 ms of CPU time per second, or 0.3% of
one CPU. A server also records bytes and connections, at about 0.4 µs each.

## Rejected alternatives

| Alternative | Why we did not choose it |
|-------------|--------------------------|
| Prometheus client | Needs another library, an HTTP port and a separate server to collect the data. We need a file per run that we can commit and plot. It would be right for a permanent service. |
| One log line per request | Writing for every request costs time and disk, and so changes what we measure |
| Keep every latency value | Exact, but memory grows with the load, and sorting takes longer and longer |
| Only the average | Hides the few students who had a very slow reply |
| Buckets of equal width | Too coarse at 1 ms, or far too many up to 60 s |
| Buckets chosen from the data | Differ between runs, so the runs could not be compared |
| No lock | Works by luck in CPython 3.11, but Python does not promise it |
| One lock per counter | One request would need several locks, and a sample could see half of it |
| psutil for process values | Another library for four numbers that Linux already offers in `/proc` |

## Likely questions

**1. Why histograms instead of an average?**
With 98 replies of 2 ms and 2 of 5 seconds, the average is about 100 ms and looks fine. The p99 is
5 seconds and shows the problem. A test uses this example.

**2. Your percentiles are not exact. Is that a problem?**
The error is at most 12.2% within our range, and always upwards. So we never claim that a target
was met when it was not. A difference between two servers that is smaller than this error must
not be called a difference.

**3. Does measuring slow the server down?**
About 1.5 µs per request. Our first version cost about 70 µs with 8 busy threads. It called a
function while holding the lock. CPython can switch threads at a call, so a thread could be
paused while holding the lock, and all the others queued for it. Without calls inside the lock
this disappeared.

**4. Is the lock needed at all, with Python's global interpreter lock (GIL)?**
The GIL lets one thread run at a time, but a thread can be switched in the middle of an operation.
CPython 3.11 happens not to switch inside `count += 1`, so our normal stress test passes even
without the lock. But that is not guaranteed. A second test forces a switch there, and fails
without the lock.

**5. Is a `threading.Lock` not forbidden in asyncio code?**
It is a problem if it can be held for long, because the event loop would stand still. Ours is held
for a few additions, or for copying the numbers once a second, and never during input or output.

**6. Why do your latencies differ from those of the load generator?**
Ours start when the complete request has arrived and end when the reply is written. The load
generator also sees the network and the time data waits in the kernel's buffers. If its values
grow and ours do not, the time is being lost outside our request handling.

**7. How do you use this for Little's Law?**
Little's Law says L = λ × W: requests in the system = arrival rate × time in the system. We measure
all three: the in-flight gauge, the change of the request counters, and the mean latency. If they
do not agree, there is a mistake in the measurement or the load is not steady.

**8. What happens to the metrics if the server crashes?**
If the process is killed, all lines already written are kept; about the last second is missing.
A half-written line is skipped and reported by the CSV script. A power failure may cost more,
because we do not force the file to the disk. Answers are different: the store forces every
commit to the disk before the ACK.

## Known weaknesses

- The numbers are only right if the servers call every function at the right moment. The rules are
  in the header of `metrics.py`. So far `server_async.py` and `server_threaded.py` do.
- The exact maximum of a single interval is not known, so it is left out.
- The process values need Linux. On Windows they are empty.
- `cpu_seconds` has steps of 10 ms, so the CPU percentage of a 1-second interval is accurate to
  about 1 point.
- Sampling once a second can miss short peaks in the gauges.

## Practise before the viva

- Open a JSON line and explain each part of it.
- Work out the p95 by hand for a small histogram with five buckets.
- Remove the lock in `Metrics`, run the tests, and explain which one fails and why. Then put it
  back.
- Explain why `request_finished()` does not call `Histogram.add()`.
