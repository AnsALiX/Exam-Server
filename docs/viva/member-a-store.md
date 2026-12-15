# Viva notes: store.py (Member A)

Code: [store.py](../../store.py). Tests:
[test_store.py](../../tests/test_store.py). Rules: [PROTOCOL.md](../PROTOCOL.md),
sections 6 to 10.

The code and these notes were generated with Claude Code, as recorded in
[AI_DECLARATION.md](../../AI_DECLARATION.md). Say so if asked. Read the code next to
these notes, and practise the answers in your own words.

## The idea in one minute

A student who receives an ACK must never lose that answer. So `save()` returns only
after SQLite has flushed the data to disk, and the server sends the ACK only after
`save()` returns. If anything fails, `save()` raises `StoreError` and there is no ACK.
The client then retries, and a PRIMARY KEY makes sure that a retry is never stored
twice.

## How one SAVE passes through

1. A server thread calls `save()`. It computes a hash of the content, puts the call in
   a queue and waits.
2. The writer thread takes calls from the queue: one at a time for `per_save`, up to 64
   for `group_commit`.
3. It opens a transaction and runs the SQL for each call in the batch.
4. It sends `COMMIT`. SQLite writes to the log file and flushes it to disk.
5. Only now are the waiting callers released, each with its result.

If step 3 or 4 fails, the whole batch is rolled back and every caller gets
`StoreError`.

## The four tables

| Table | One row per | Key | What the key guarantees |
|-------|-------------|-----|-------------------------|
| `sessions` | LOGIN | `token` | A token belongs to one student |
| `requests` | SAVE or SUBMIT ever stored | `(token, seq)` | A retry cannot be stored twice |
| `answers` | Student and question | `(student_id, question_id)` | One current answer, kept across logins |
| `submissions` | Submitted student | `student_id` | One submission per student |

`requests` is the history and `answers` is the current state. A late, older SAVE is
added to `requests`, so it can be acknowledged, but does not change `answers`.

## Walkthrough

### Opening: `_check_path()`, `_connect()`, `_recover()`

- **`/app` is refused.** It is a folder shared from Windows, where a flush does not
  behave like one on a Linux disk. The path is resolved first, so `..` or a symbolic
  link cannot get around the check.
- **The WAL setting is checked.** SQLite does not raise an error if it cannot use WAL.
- **`synchronous` is set on every connection**, because it is not saved in the file.
- **Recovery:** SQLite replays committed transactions from its log by itself and ignores
  an unfinished one. We then run `integrity_check`, and refuse to start if it fails.

### `_write()`, `_writer_loop()`, `_run_transaction()`

- **One writer thread.** SQLite allows only one writer at a time anyway, and the queue
  serves callers in order of arrival.
- **A lone call is committed at once.** If the queue is empty, nothing suggests that
  others are coming, so waiting would only add delay.
- **If more calls are queued, the writer collects them.** The batch ends when it has 64
  calls, or 5 ms after its first call was queued.
- **Batches grow by themselves.** While one flush runs, new calls queue up and form the
  next batch. More load therefore gives larger batches. This is the classic group-commit
  design: no added waiting at low load, high throughput at high load.
- **An unknown token fails only its own call**, because it is detected before anything is
  written. A database error fails the whole batch, because the transaction is undone as
  a whole.
- **`except Exception` is deliberate.** Whatever happens, callers must get an error, and
  the writer thread must survive. Nothing is hidden: it is logged and raised again.

### `save()` and `submit()`

`_insert_request()` inserts with `ON CONFLICT DO NOTHING`:

| Outcome | Result | Server replies |
|---------|--------|----------------|
| Row inserted | `STORED` | ACK |
| Key exists, same hash | `DUPLICATE_OK` | ACK with `DUPLICATE_OK` |
| Key exists, different hash | `CONFLICT` | `BAD_REQUEST` |

`_is_newest()` then decides whether the answer becomes current. It compares
`(session age, seq)`, so a newer session wins first, and then the higher `seq`.

### `create_session()`, `revoke_sessions()`, `get_session()`

- `created_at` is always higher than in the student's previous session, even if the clock
  was set back. Otherwise an old session could look newer.
- `get_session()` finds a session by its token. RESUME needs it after a restart.

### `finalize_unsubmitted()`

Marks students who have answers but never sent SUBMIT, with `auto = 1`. A second call
finds nothing left to do.

### `held_seqs()`, `saved_answers()`, `is_submitted()`

These use 4 separate read connections. In WAL mode, readers do not block the writer, and
they see only committed data.

### `verify_no_loss()`

Compares what the client says was acknowledged with what is stored. A missing number
means that we broke our promise, so it is logged as CRITICAL. The list stops at 1,000
numbers, because a faulty client could claim 2^53 - 1 and make us build an endless list.

### `stats()`

Returns the number of commits, batch sizes, commit times and queue length for
`metrics.py`. Batches with only duplicates are not counted, because they do not flush.

## Rejected alternatives

| Alternative | Why we did not choose it |
|-------------|--------------------------|
| Append-only log file | Writing is simple, but we would have to build checksums, recovery after a half-written record, an index for duplicates and cleanup ourselves. SQLite's WAL is such a log, and well tested. |
| `synchronous=NORMAL` | Much faster, because commits are not flushed. A power cut could lose acknowledged answers. |
| "Does it exist?" check in the application | Two threads can both see "no" and both insert. The PRIMARY KEY makes it one step and still works after a restart. |
| A lock around each save | We tried it. Python locks are not first come, first served, so with 500 callers some waited 5 to 6 seconds while others took 2 ms. |
| PostgreSQL or MySQL | Handles many writers, but is another server to run. The brief asks for modest hardware. |
| Always wait 5 ms for a batch | Our first version. A lone save took 11 to 16 ms instead of 2 to 5 ms, and it gained nothing clear under load. |
| Keep answers in memory and write later | Fast, but an ACK would not mean that the answer is safe. |

## What we measured

A quick benchmark with [bench_store.py](../../scripts/bench_store.py): three runs of 5 s
per case, inside Docker Desktop on Windows with 4 CPUs. **Indicative only. This is not
E3.** Do not use these numbers as results in the report. The raw output is in
[evidence/micro/store/](../../evidence/micro/store/README.md).

| Policy | Callers | Saves per second | p50 | p99 |
|--------|---------|------------------|-----|-----|
| per_save | 1 | 145 to 333 | 2 to 5 ms | 7 to 13 ms |
| per_save | 50 | 180 to 404 | 115 to 226 ms | 267 to 510 ms |
| per_save | 500 | 218 to 423 | 1.2 to 2.3 s | 1.3 to 2.7 s |
| group_commit | 1 | 155 to 374 | 2 to 5 ms | 9 to 11 ms |
| group_commit | 50 | 2,271 to 4,340 | 11 to 20 ms | 19 to 39 ms |
| group_commit | 500 | 3,156 to 4,117 | 98 to 152 ms | 157 to 208 ms |

- For **one caller**, both policies are equally fast, because `group_commit` does not wait.
- For **500 callers**, `group_commit` is about 10 to 17 times faster, because up to 64 saves
  share one flush.
- The disk speed varies: one run was about twice as fast as the other two. This is why E3
  needs repeated runs.

## Likely questions

**1. How do you guarantee that no acknowledged answer is lost?**
The order of events: write, flush, and only then ACK. If the server crashes before the
flush, the client has no ACK and sends the answer again. If it crashes after, the answer
is on disk.

**2. Why `synchronous=FULL`? Is WAL not enough?**
WAL protects the database from damage, but does not decide when data reaches the disk.
With NORMAL, a commit stays in the operating system's memory and a power cut can lose it.
We traced the system calls: 100 saves caused 100 flushes with FULL and none with NORMAL.

**3. What is group commit, and what does it cost?**
Several saves share one flush, so throughput rises greatly. A lone save is committed at once
and pays nothing. When calls arrive together, the first one may wait up to 5 ms for the
others. If a flush fails, the whole batch fails and must be retried. The guarantee is the
same, because every caller waits for the flush that contains its data.

**4. The same SAVE arrives twice at the same moment. What happens?**
Both go into the queue. The writer inserts the first, and the second hits the PRIMARY KEY
and becomes `DUPLICATE_OK`. Both callers are released only after the commit. If it fails,
neither reports success.

**5. Why store a hash?**
To tell a retry from a mistake. Same number and same content is a retry. Same number with
different content is a client error, and an ACK would wrongly say that the new text was
saved.

**6. Does your crash test prove that the data survives a power cut?**
No. It kills the process with SIGKILL, but the operating system keeps running, so written
but unflushed data would survive too. For a power cut we rely on `synchronous=FULL`, the
flushes we saw in the trace, and a disk that really obeys a flush.

**7. How do you know that the crash test can find a bug?**
We changed a copy of the store so that it acknowledged before committing. The first version
of the test did not notice, because a commit is too short to hit by chance. We added runs
with a slow commit, and those fail with the bug.

**8. Can SQLite handle 2,000 students?**
In steady state, yes: one save every 30 seconds is about 67 per second. The deadline is
harder. In the quick benchmark `per_save` reached 218 to 423 per second, so 2,000 submits
would take about 5 to 9 seconds, close to the 10-second target. `group_commit` would need
under 1 second. E3 will measure it properly.

## Practise before the viva

- Draw the queue, the writer thread and the database, and follow two saves in one batch.
- Explain which tables change when an older SAVE arrives after a newer one.
- Run `python scripts/bench_store.py` in the container, and explain each row.
- Change `FULL` to `NORMAL`, run the tests, and find the one that fails. Then put it back.
