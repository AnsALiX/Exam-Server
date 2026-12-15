# Store micro-benchmark and flush trace

**Indicative only. These are not E3 results** and must not be used as such in the
report. They were run on Docker Desktop for Windows, where files sit on a virtual disk,
so the times do not match a physical Linux server. Each case ran for only 5 seconds,
without a network, a server, random seeds or confidence intervals.

| | |
|---|---|
| Date | 2026-12-15 |
| Run by | Claude Code, directed by Member A |
| Code | `store.py` as changed on that date, not yet committed; the last commit was `38a25e2` |
| Machine | Docker Desktop, WSL2 kernel 6.18, 4 CPUs, about 6 GB of memory |
| Software | Python 3.11.18, SQLite 3.46.1 |
| Database | In the container's own file system, not on the Windows mount |

## Files

| File | Content |
|------|---------|
| `bench_new_batching_1.txt` to `_3` | Current code: a lone call is committed at once |
| `bench_old_batching_1.txt` to `_3` | Previous code: the writer always waited up to 5 ms |
| `trace_FULL.txt` | System calls during 100 saves with `synchronous=FULL` |
| `trace_NORMAL.txt` | The same with `synchronous=NORMAL`, which `store.py` never uses |
| `trace_summary.txt` | Number of flushes in each trace |
| `trace_flushes.sh` | Script that made the traces |

The previous code was never committed, so the old results cannot be reproduced from the
git history. Old and new runs alternated (old 1, new 1, old 2, ...), so that slow changes
in disk speed affect both.

## What they show

- **Flushing:** 100 saves caused 100 `fdatasync` calls on the log with FULL, and none with
  NORMAL.
- **A lone `group_commit` caller:** p50 fell from between 10.9 and 16.2 ms to between 2.1
  and 4.8 ms, the same as `per_save`.
- **50 and 500 callers:** no clear change.
- **Disk speed varies:** the first pair of runs was about twice as fast as the others. Only
  compare runs with the same number.

## How to repeat

```bash
docker run --rm --network none -v "<repo>:/app:ro" exam-server \
    bash -c 'mkdir -p /data; TMPDIR=/data python scripts/bench_store.py 5'

# Needs internet access to install strace.
docker run --rm -v "<repo>:/app:ro" -v "<repo>/evidence/micro/store:/out" exam-server \
    bash /app/evidence/micro/store/trace_flushes.sh
```
