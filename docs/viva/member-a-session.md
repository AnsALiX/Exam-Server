# Viva notes: session.py (Member A)

Code: [session.py](../../session.py). Tests:
[test_session.py](../../tests/test_session.py). Rules: [PROTOCOL.md](../PROTOCOL.md),
sections 4 to 10.

The code and these notes were generated with Claude Code, as recorded in
[AI_DECLARATION.md](../../AI_DECLARATION.md). Say so if asked. Read the code next to
these notes, and practise the answers in your own words.

## The idea in one minute

`session.py` holds the exam rules. A server gives it one request, and gets back one reply
and a list of actions, such as "reset that other connection". It never touches a socket.
All three servers use the same rules, so E1 compares only how they handle connections.

## The main parts

| Part | Purpose |
|------|---------|
| `ExamConfig` | Start, end, grace window and file paths |
| `Credentials` | Salted hashes in memory; checks a password |
| `load_paper()` | Loads the paper and checks that the largest reply fits in a frame |
| `ConnState` | What we know about one connection: IP, token, failures, invalid requests, "detached" flag |
| `HandlerResult`, `Action` | The reply, and what the server must do to connections |
| `Limits` | Interface for Member B's `limits.py`; accepts everything for now |
| `ExamService` | Applies the rules |

## How one SAVE passes through `handle()`

| Step | Check | If it fails |
|------|-------|-------------|
| 1 | Are the fields valid? | `BAD_REQUEST` |
| 2 | Does the token belong to this connection? | `INVALID_TOKEN` |
| 3 | Do the limits allow it? | `RATE_LIMITED` or `OVERLOADED` |
| 4 | Is the question in the paper? | `BAD_REQUEST` |
| 5 | Is it a duplicate? | `DUPLICATE_OK`, or `BAD_REQUEST` if the content differs |
| 6 | Is the exam open? | `EXAM_CLOSED` |
| 7 | Store it | `OVERLOADED` if the disk fails |

While the exam is open, `store.save()` does steps 5 and 7 together, so nothing can happen
between them. When it is closed, `store.find_duplicate()` only looks and never writes.

## Walkthrough

### `_login()`

1. Check the password. An unknown ID goes through the same steps as a known one.
2. Take the student's lock.
3. Refuse if the student has submitted or the exam has ended. The old connection is not
   touched in this case.
4. Detach the old connection and wait for its last write. Then check "submitted" again,
   because that write may have been a SUBMIT.
5. Create the new session, then revoke the older ones.
6. Tell the server to send `INVALID_TOKEN` to the old connection and close it.

A student can log in at most 3 times in 60 s. Each LOGIN writes to the disk, and a client with valid
credentials is not slowed down by the limits per address. Only successful logins count, so a stranger
who guesses passwords cannot lock a student out. RESUME is not limited, because it is the normal way
back after a lost connection. The refused client is told how long to wait: up to 60 s, but at most
5 s near the deadline, so that it does not stay away until the exam is over.

### `_resume()`

1. Look the token up in the database, so it also works after a restart.
2. Take the student's lock, and check again that the token was not revoked meanwhile.
3. Detach the old connection and wait for its last write.
4. Read `held_seqs`, and run `verify_no_loss()`.
5. Reply, and tell the server to reset the old connection.

### `_take_over()`

Sets the `detached` flag, then takes the old connection's `write_lock`. Getting that lock
means that the write in progress has finished. A request that starts later sees the flag
and does nothing.

### `_save_or_submit()`

Checks the `detached` flag a second time while holding `write_lock`. Without this, a takeover
between the first check and the write could let a save through that the new connection was
never told about.

### `_bad_request()`

Every `BAD_REQUEST` goes through here and is counted for its connection. After 20 of them, the next
one becomes `BAD_FRAME` and the connection closes. Without this, a faulty or hostile client could
keep the server busy with invalid requests for ever. The limits cannot do it: they only count such
requests, because the fields are checked before the limits.

### `_get_paper()`

The paper is the same for everyone, so it is turned into JSON once, at startup. For each
student only the saved answers are encoded, and the ready-made paper bytes are inserted. The
result is byte for byte the same. In a quick measurement the 512 KB paper took 4.2 ms to encode
each time, and 0.06 ms with the cache.

### `finalize()`

Runs once when the grace window has ended:

1. Requests that arrive now are refused because of their arrival time.
2. It waits until every request that arrived in time is finished. `_request_arrived()` and
   `_request_finished()` count them. A request finishes only after its commit, so the store's
   queue holds none of their writes either.
3. It marks every student who has answers but did not submit.

The wait is at most 30 s, followed by a CRITICAL log entry. A request that still comes through
afterwards is stored, acknowledged, and followed by `_finalize_again()`. A student who was in
time is never refused.

### `handle_async()`

Runs `handle()` in a worker thread, so the disk never blocks the event loop. HEARTBEAT runs
directly, because it needs no disk and should not wait behind saves.

## The locks

| Lock | Held during | Prevents |
|------|-------------|----------|
| One per student | LOGIN and RESUME | Two logins revoking each other |
| One per connection (`write_lock`) | One SAVE or SUBMIT | A write after a takeover |
| Short internal locks | Changing a dictionary or counter | Damaged shared data |

**Why there is no deadlock:** locks are always taken in this order, from top to bottom. SAVE
holds a write lock but never waits for a student lock.

## Rejected alternatives

| Alternative | Why we did not choose it |
|-------------|--------------------------|
| Rules inside each server | Three copies that slowly become different, and an unfair comparison in E1 |
| One lock for all students | One disk flush would hold up every login in the start burst |
| No lock, only the database | Creating and revoking are two steps, so two logins could still revoke each other |
| Read `held_seqs` first, then detach | A save still in progress would be missing from the list |
| Refuse the second LOGIN | A student whose laptop crashed could not continue |
| Signed tokens such as JWT | No database lookup, but revoking one needs a list of revoked tokens anyway |
| Counter or timestamp as token | Easy to guess, so one student could act as another |
| argon2 for test credentials | 2,000 logins would need about 100 s of CPU time. Right for real passwords, in a separate service. |
| Close the exam at once and refuse what is still in progress | Our first version. A student who was in time could get `EXAM_CLOSED` because the server was slow. |
| Judge lateness when a request is processed | A slow server would cost students their answers |

## Likely questions

**1. Two devices log in for the same student at the same moment. What happens?**
The student's lock makes them go one after the other. The second one replaces the first, so
exactly one session stays valid. A test does this with six logins at once, fifteen times.

**2. Why does RESUME detach the old connection before it reads the list?**
A save may still be on its way to the disk. If we read first, it could be stored afterwards,
and the list we sent would already be wrong.

**3. A student's save was stored, but the ACK was lost and the deadline has passed. What does
the retry get?**
`DUPLICATE_OK`. We check for duplicates before we check the time. `EXAM_CLOSED` would make the
student believe that a stored answer was lost.

**4. How does the server survive a crash?**
Sessions and answers are in the database. After a restart, RESUME finds the token there and
returns every stored number. Only the list of open connections is lost, and those are gone
anyway.

**5. Why 128-bit tokens?**
The token replaces the password. With 2^128 possible values, guessing is hopeless. They come
from `secrets`, because the output of Python's `random` can be predicted.

**6. How do you avoid showing which student IDs exist?**
A wrong ID and a wrong password give the same message. An unknown ID is also checked against a
dummy hash, so it takes about the same time. `compare_digest` does not stop at the first
difference.

**7. Why is SHA-256 acceptable here, when passwords need a slow hash?**
Slow hashes protect passwords that people choose and others can guess. Ours are random with 96
bits, so guessing fails even with a fast hash. Checking all 2,000 took about 2 ms of CPU time in
our test. For real passwords we would use argon2 or bcrypt.

**8. Who decides what time it is?**
Only the server. The client's clock is never used. We judge a request by when its complete frame
arrived, and accept it up to 15 seconds after the end, marked as late.

## Known weaknesses

- If someone sets the server's clock during the exam, the deadline moves with it. Slow NTP
  corrections are harmless.
- `exam_end` cannot be extended after a server failure (a decision in the spec).
- Only the paper is cached. Saved answers are encoded for each request, so students with many
  long answers cost more.

## Practise before the viva

- Draw RESUME as a sequence: old connection, new connection, service and store.
- Explain what would go wrong without the student lock, and without `write_lock`.
- Swap the two lines for the takeover and `held_seqs` in `_resume()`, run the tests, and explain
  the failure. Then put them back.
