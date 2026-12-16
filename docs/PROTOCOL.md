# Exam Server Application Protocol

Status: **design decided (section 16).** The message format (sections 2 to 5) is
implemented in `protocol.py`, durable storage (section 8) in `store.py`, the exam rules
(sections 5 to 7, 9 and 10) in `session.py`, and the limits (section 14) in `limits.py`.
`server_async.py` (V3) and `server_threaded.py` (V1) use all of them. The pool server
(V2) does not exist yet, and no experiment has been run. Every number is a default based on the brief's targets and
simple calculations. The experiments may change them.

References such as F5 or "brief 3.5" point to the
[assignment brief](assignment_statement.pdf).

**Must** marks a rule that correctness depends on.

## 1. Transport

- Each student uses **one persistent TCP connection** for the whole exam. A
  connection per request would add a handshake to every save and leave a
  TIME_WAIT socket each time. E4 measures that cost.
- The server processes the requests on one connection in order, and replies in
  the same order.
- A client may have at most **8 requests awaiting a reply**. This lets it resend
  quickly after a reconnect without flooding the server. Each request beyond that
  gets `RATE_LIMITED`, in its turn. As in section 5, the connection closes before
  login and stays open after it.
- The connection is **plain TCP, for use in the isolated lab only**. Credentials
  and tokens can be read on the network, so real use would require TLS.
- Both sides set `TCP_NODELAY`. Messages are small, and Nagle's algorithm
  combined with delayed ACKs can hold them back. E3 and E8 measure the effect.

| Setting | Default | Reason |
|---------|---------|--------|
| Listen address | `0.0.0.0` | Reachable from the other lab containers |
| Port | `9000` | Above 1023, so the server does not need root |
| Maximum connections | 2,500 | 2,000 students, plus 25% for old connections that have not timed out yet |
| Maximum requests in progress, whole server | 2,000 | Every student can have one SUBMIT in progress at the deadline |
| Paper size | about 20 KB | Synthetic paper, generated to the configured size. Small by default so that downloads do not fill the link; E8 sets it to about 512 KB (section 16). |

These, and every other default in this document, must be configurable, because
the experiments vary them.

## 2. Framing

TCP delivers a stream of bytes, not messages. Each message is therefore sent as
one frame:

```
+---------------------------+----------------------------+
| length N                  | body                       |
| 4 bytes, unsigned,        | N bytes, UTF-8 JSON object |
| big-endian                |                            |
+---------------------------+----------------------------+
```

`N` counts the body only, not the 4 length bytes. A receiver **must** handle a
frame that arrives in pieces, and several frames that arrive together (F2).

### Maximum body size

| Direction | Maximum | Reason |
|-----------|---------|--------|
| Client to server | 65,536 bytes (64 KiB) | The longest answer is 10,000 characters. At 4 bytes each in UTF-8 that is 40,000 bytes, which leaves room for the other fields. If all 2,000 clients sent a maximum frame at once, buffers would need 125 MiB, which a modest server can hold. |
| Server to client | 2,621,440 bytes (2.5 MiB) | Only the GET_PAPER reply is large. A 512 KiB paper plus 40 answers of 40,000 bytes is about 2.1 MB. The server checks at startup that its paper and the longest possible answers fit. |

Two encoding rules make the 40,000-byte figure hold:

- Non-ASCII text is sent as plain UTF-8, not as `\uXXXX` escapes. In Python this
  means `ensure_ascii=False`.
- Answers may not contain control characters other than tab, newline and
  carriage return.

### Bad frames

`BAD_FRAME` means that the byte stream itself cannot be trusted:

- `N` is 0 or above the maximum;
- the body is not valid UTF-8 or not valid JSON;
- the body is not a JSON object;
- `type` is missing or unknown.

The server replies `BAD_FRAME` and closes the connection. After a wrong length it
cannot tell where the next frame starts, so continuing would be unsafe. If `N` is
too large, the server rejects it after reading the 4 length bytes and never
allocates memory for the body.

Complete messages that arrived before the corrupted frame on the same connection
are still valid. The server **must** process and answer them first, in order, and
only then send `BAD_FRAME` and close.

### Bad requests

`BAD_REQUEST` means that the frame was read correctly but its content is not
acceptable:

- a field is missing, has the wrong type or breaks a limit in section 3, such as
  an answer that is too long;
- an answer contains a forbidden control character;
- a string contains a lone surrogate, such as `"\ud800"`. JSON allows this half of
  a character, but it cannot be stored or sent back as UTF-8;
- `question_id` is not in the paper;
- a `seq` is reused with different content (section 7);
- LOGIN or RESUME is sent on a connection that already has a session (section 3).

The connection stays open, because the server still knows where the next frame
starts. One bad answer should not disconnect the student.

After **20 `BAD_REQUEST` replies** on one connection, the next unacceptable request gets
`BAD_FRAME` and the server closes. A correct client never sends that many, and the
connection could otherwise be used for ever to keep the server busy. This `BAD_FRAME`
still carries the `request` and `seq` of the refused request.

In both cases the client **must not** automatically send the same request again,
because it would fail again.

## 3. Requests

Every request is a JSON object with a `type`. Receivers ignore unknown extra
fields, so fields can be added later.

| Field | Type | Limits |
|-------|------|--------|
| `student_id` | string | 1 to 32 characters |
| `credential` | string | 1 to 128 characters |
| `token` | string | 32 hexadecimal characters |
| `seq` | integer | 1 to 2^53 - 1 (the largest integer that is safe in all JSON parsers) |
| `last_seen_seq` | integer | 0 to 2^53 - 1 |
| `question_id` | string | 1 to 32 characters |
| `answer` | string | 0 to 10,000 characters; an empty string clears the answer |

### LOGIN

Starts a session.

```json
{"type": "LOGIN", "student_id": "S1001", "credential": "example-pass"}
```

### GET_PAPER

Downloads the exam paper.

```json
{"type": "GET_PAPER", "token": "9f2c4e6a8b0d1f3e5a7c9b2d4f6e8a0c"}
```

Only one copy of the paper may be on its way on each connection. A second GET_PAPER
before the first reply is completely sent gets `RATE_LIMITED`. Each copy can take
2.5 MiB of server memory until the client has read it.

### SAVE

Stores one answer. The clients auto-save about every 30 seconds.

```json
{"type": "SAVE", "token": "9f2c4e6a8b0d1f3e5a7c9b2d4f6e8a0c", "seq": 1, "question_id": "Q1", "answer": "TCP uses a three-way handshake."}
```

### HEARTBEAT

Shows that the client is alive. It **resets the server's idle timeout** (section
11), and its ACK returns the **current `remaining_ms`**, which corrects the
client's countdown. Any other complete request does the same, so a heartbeat is
needed only when nothing else is being sent.

```json
{"type": "HEARTBEAT", "token": "9f2c4e6a8b0d1f3e5a7c9b2d4f6e8a0c"}
```

### SUBMIT

Ends the exam early for this student. The answers already saved become final. A
student who never submits is covered in section 9.

```json
{"type": "SUBMIT", "token": "9f2c4e6a8b0d1f3e5a7c9b2d4f6e8a0c", "seq": 42}
```

### RESUME

Continues a session on a new connection.

```json
{"type": "RESUME", "token": "9f2c4e6a8b0d1f3e5a7c9b2d4f6e8a0c", "last_seen_seq": 17}
```

`last_seen_seq` is the highest number for which the client has an ACK for that
request and every earlier one. It is 0 if there is none.

LOGIN or RESUME **must** be the first request on a connection. After that, the
connection belongs to that session, and other requests must carry its token. A
second LOGIN or RESUME on the same connection gets `BAD_REQUEST`, and the existing
session continues. To change session, the client opens a new connection.

## 4. Replies

Every request gets exactly one reply: an `ACK` if it succeeded, or an `ERROR` if
it did not. All replies carry these fields:

| Field | Meaning |
|-------|---------|
| `type` | `ACK` or `ERROR` |
| `request` | Type of the request being answered; `null` if it could not be read |
| `seq` | The request's `seq`; `null` for requests without one |
| `remaining_ms` | Exam time left, never below 0 |
| `server_time` | Server clock, in milliseconds since 1970 (UTC) |

### ACK for SAVE, HEARTBEAT and SUBMIT

```json
{"type": "ACK", "request": "SAVE", "seq": 1, "remaining_ms": 3570000, "server_time": 1767258030000}
```

If the request was a repeat, the ACK also has `"code": "DUPLICATE_OK"`
(section 7).

### ACK for LOGIN

Adds the session token and the exam end time.

```json
{"type": "ACK", "request": "LOGIN", "seq": null, "remaining_ms": 3598000, "server_time": 1767258002000, "token": "9f2c4e6a8b0d1f3e5a7c9b2d4f6e8a0c", "exam_end": 1767261600000}
```

### ACK for GET_PAPER

Adds the paper, and the student's current answers so that a client that lost its
local data can restore them.

```json
{"type": "ACK", "request": "GET_PAPER", "seq": null, "remaining_ms": 3597000, "server_time": 1767258003000, "paper": {"title": "Computer Networks Mid-term", "questions": [{"question_id": "Q1", "text": "Explain how TCP opens a connection."}]}, "saved_answers": {}}
```

### ACK for RESUME

Adds every sequence number the server holds durably for this session, and
whether the exam was already submitted.

```json
{"type": "ACK", "request": "RESUME", "seq": null, "remaining_ms": 3000000, "server_time": 1767258600000, "exam_end": 1767261600000, "held_seqs": [1, 2, 3, 5], "submitted": false}
```

At one save every 30 seconds, a one-hour exam produces about 120 numbers, so the
full list stays small.

### ERROR

Adds an error `code`, a readable `message`, and `close`, which says whether the
connection is about to be closed. Some codes add further fields (section 5).

```json
{"type": "ERROR", "request": "SAVE", "seq": 9, "remaining_ms": 1800000, "server_time": 1767259800000, "code": "OVERLOADED", "message": "Server busy, retry later", "close": false, "retry_after_ms": 2000}
```

## 5. Codes

| Code | When it is sent | Extra fields | Connection |
|------|-----------------|--------------|------------|
| `BAD_FRAME` | The stream is corrupted: bad length, invalid UTF-8 or JSON, not an object, or unknown type (section 2). Also sent for an unacceptable request after 20 `BAD_REQUEST` replies. | | Closes |
| `BAD_REQUEST` | The frame is readable but a field or value is not acceptable (section 2). `message` names the problem. | | Stays open, for the first 20 |
| `AUTH_FAILED` | LOGIN has a wrong student ID or credential. The message does not say which, so valid IDs cannot be discovered. | | Stays open; closes on the 3rd failure |
| `INVALID_TOKEN` | The token is unknown, expired, replaced by a newer LOGIN, or not the one this connection belongs to | | Stays open so the client can LOGIN; counts as a failure towards the same limit of 3. Exception: a connection replaced by a newer LOGIN is closed. |
| `RATE_LIMITED` | This IP address (before login) or token (after login) exceeded its limit (section 14), one student logged in too often (section 14), or a second GET_PAPER arrived while the paper is still being sent (section 3) | `retry_after_ms` | Before login: closes. After login: stays open. |
| `OVERLOADED` | The server as a whole is full | `retry_after_ms` | Connection limit reached: closes. Too many requests in progress: stays open, because a reconnect would cost the server more than a retry. |
| `EXAM_CLOSED` | The exam is not accepting this request | `reason`: `NOT_STARTED` (with `retry_after_ms`), `ENDED` or `SUBMITTED` | Stays open; the client closes it |
| `DUPLICATE_OK` | A SAVE or SUBMIT was already stored. **This is a success**, sent in an `ACK`, not an `ERROR`. | | Stays open |

`EXAM_CLOSED` applies as follows:

- **`NOT_STARTED`**: GET_PAPER, SAVE or SUBMIT before the start time. LOGIN is
  allowed early, which spreads out the start burst.
- **`ENDED`**: LOGIN, GET_PAPER, or a new SAVE or SUBMIT after the grace window
  (section 9).
- **`SUBMITTED`**: LOGIN, GET_PAPER, or a new SAVE or SUBMIT after this student
  has submitted. A student whose client crashed during SUBMIT can therefore log
  in again and see that the submission was received.

## 6. Sequence numbers

- The client assigns them. They start at 1 in each session and increase by 1.
- SAVE and SUBMIT share **one** sequence. SUBMIT takes the next number after the
  last SAVE. LOGIN, GET_PAPER, HEARTBEAT and RESUME have no number because
  repeating them is harmless.
- The client assigns a number when it first sends a request, not when the student
  types. Edits made while offline are merged first, so only the latest text for
  each question is sent.
- A retry **must** use the same `seq` and the same content as the original.
- The client **must not** send SUBMIT until every earlier SAVE has been either
  acknowledged or rejected with `BAD_REQUEST`. Otherwise a SAVE that is still
  being retried could be left out of the final submission.
- A `seq` rejected with `BAD_REQUEST` is finished: the client does not resend or
  reuse it. If the student corrects the answer, it is sent with a new `seq`. The
  server therefore accepts gaps in the sequence.
- **The highest `seq` for a question wins.** If an older SAVE arrives late, for
  example because it was first rejected with `OVERLOADED`, the server stores and
  acknowledges it, but it does not replace the newer answer.

## 7. Idempotency

If an ACK is lost, the client cannot know whether its SAVE was stored, so it
sends it again (F4). The server identifies a repeat by **(token, seq)**.

| What arrives | What the server does |
|--------------|----------------------|
| New `seq` | Stores it, then sends an ACK |
| Same `seq`, same content, already stored | Writes nothing; sends an ACK with `DUPLICATE_OK` |
| Same `seq`, same content, first copy still being stored | Waits for the first write, then sends an ACK with `DUPLICATE_OK` |
| Same `seq`, different content | Keeps the first version; sends `BAD_REQUEST`. An ACK would wrongly tell the client that the new text was saved. |

- **`DUPLICATE_OK` means the same as a normal ACK:** the answer is durable and
  the client stops retrying. The outcome is the same every time, while
  `remaining_ms` and `server_time` are always current.
- Only stored requests are remembered. A `BAD_REQUEST` is not stored, and the same
  content would be rejected again in the same way. A request rejected with `RATE_LIMITED` or
  `OVERLOADED` was not stored, so a retry with the same `seq` can succeed.

The server **must** check SAVE and SUBMIT in this order:

1. Is the frame readable? If not, `BAD_FRAME`.
2. Are the fields present and within their limits? If not, `BAD_REQUEST`.
3. Is the token valid? If not, `INVALID_TOKEN`.
4. Is it within the rate and load limits? If not, `RATE_LIMITED` or `OVERLOADED`.
5. Is the `question_id` in the paper (SAVE only)? If not, `BAD_REQUEST`.
6. Is the `seq` already stored? If the content matches, `DUPLICATE_OK`. If not,
   `BAD_REQUEST`.
7. Is the exam open? If not, `EXAM_CLOSED`.
8. Store it, then send the ACK.

Step 6 comes before step 7 so that a retry arriving after the deadline, for an
answer stored before it, gets `DUPLICATE_OK` and not `EXAM_CLOSED`. Requests
rejected in step 2 still count towards the rate limit, so a faulty client cannot
send them without limit.

## 8. Durability contract

**The server sends an ACK for a SAVE or SUBMIT only after the data is on durable
storage** (F5). This means the disk flush has returned successfully, not just
that the data was written to memory or handed to the operating system.

- **Group commit is allowed:** one flush may cover several requests, as long as
  each ACK waits for the flush that includes its data. E3 compares this with one
  flush per save.
- **If SQLite in WAL mode is used**, it needs `synchronous=FULL`. With `NORMAL`,
  a power cut can lose the most recent commits.
- **The database must be on a Linux filesystem:** the container's own, or a named
  Docker volume. It **must never** be on a Windows bind mount. A flush there goes
  through Docker Desktop's file sharing to Windows, so its timing and guarantees
  do not reflect a Linux disk, and E3's results would be invalid. The test scripts
  bind-mount the repo at `/app`, so the database must not be stored under `/app`.
- **Known limitation: Docker Desktop volumes sit on a virtual disk.** On Windows, a
  named volume is stored inside Docker Desktop's Linux virtual machine, so a flush
  passes through a virtual disk before it reaches the real one. Flush times
  measured in E3 will not match a physical Linux server. Comparing per-save flush
  with group commit on the same machine is still useful, but the absolute times
  apply only to that setup. **The report must state this.**
- **If the flush fails**, the server sends no ACK. It replies `OVERLOADED`, and
  the client retries.
- **Sessions are durable too.** The token is stored before the LOGIN ACK is sent,
  so RESUME still works after a server restart.

| After an ACK, the client may assume | It may not assume |
|-------------------------------------|-------------------|
| The answer survives a server crash, restart or power cut | The answer survives the loss of the disk itself, as there is no replication |
| It can stop retrying that `seq` | The exam is submitted. That needs an ACK for SUBMIT, or the end of the grace window (section 9). |

Without an ACK, the client **must** assume nothing. It keeps the answer and
retries.

## 9. Exam timer

- **The server clock is authoritative.** The client never sends a time, and the
  server never uses one from the client.
- `remaining_ms` is `exam_end - server_time`, or 0 once the exam has ended.
- The client counts down from the latest `remaining_ms` using a monotonic clock,
  and corrects itself on every reply. Changing the computer's clock has no
  effect.
- The displayed time runs slightly late, by the time the reply took to arrive
  (about 60 to 80 ms on mobile, more after a retransmission). The grace window
  covers this.

### Grace window: 15 seconds

The client stops editing when its countdown reaches 0. The server continues to
accept SAVE and SUBMIT for 15 more seconds, judged by when the complete frame
arrived. The window is for data already on its way, not for extra writing time.

It is long enough for one failed attempt and a full recovery on the mobile
network:

| Step | Worst case allowed for |
|------|------------------------|
| SUBMIT sent at the deadline gets no reply, and the client times out | 10.0 s |
| Backoff before reconnecting (section 13) | 2.0 s |
| Handshake with one lost SYN (1 s retransmission, plus a 120 ms round trip) | 1.1 s |
| RESUME round trip | 0.1 s |
| Resent SUBMIT reaches the server | 0.1 s |
| **Total** | **13.3 s** |

It also covers the brief's target of acknowledging the deadline spike within
10 seconds. The cost is fairness: a modified client could gain up to 15 seconds.
The server therefore logs every request that arrives in the window, with its
arrival time, for the exam cell to review.

### Students who never submit

When the grace window ends, the answers the server holds become the student's
final submission **automatically**. A student whose connection fails at the end
therefore still hands in everything that was acknowledged.

The server **must** finish the requests that arrived in time before it does this:

1. A SAVE or SUBMIT that arrives after the grace window gets `EXAM_CLOSED` (`ENDED`),
   unless it is a duplicate (section 7).
2. The server waits until every request that arrived in time is finished, including
   its write to disk. It waits at most 30 s and logs a critical error if that is not
   enough.
3. It then marks the students who have answers but sent no SUBMIT.

A request that arrived in time **must never** get `EXAM_CLOSED` because the server was
slow. If one is processed only after step 3, it is still stored and acknowledged, and
step 3 is repeated.

### Limitation: changes to the server's clock

The exam times are compared with the server's wall clock. If somebody sets that clock
forward or back during the exam, the deadline moves by the same amount. The clock must
therefore be correct before the exam and must not be set by hand during it. Normal NTP
slewing is fine: it corrects small errors by running the clock slightly faster or
slower, without a jump.

### Limitation: server downtime

`exam_end` is fixed and is not extended if the server goes down. A long outage
therefore costs every student exam time. Extending the exam would be a decision
for the exam cell, and this version has no way to do it.

## 10. Sessions and RESUME

### Credentials

The lab uses **test credentials generated in advance**: random strings, stored as
salted SHA-256 hashes and loaded into memory at startup. Checking one takes
microseconds and needs no disk access.

A fast hash is acceptable here only because the credentials are random and not
chosen by people. Real passwords need a slow hash such as argon2 or bcrypt. At
50 ms each, 2,000 logins would need **100 s of CPU time**, or about 10 CPU cores
for the 10 s burst in E2. In production, that work belongs in a separate
authentication service, so that logins cannot slow down saves.

### Token

- 128 random bits from a cryptographic source, so it cannot be guessed.
- Valid until **10 minutes after the grace window ends**. Nothing new is accepted
  by then, but a client that was cut off can still confirm what was stored.

### When RESUME arrives on a new connection

The old connection often still looks open to the server, because a dropped mobile
link sends no FIN. Waiting for it to time out would lock the student out, so the
new connection takes over:

1. The server checks the token.
2. It detaches the old connection and accepts nothing more from it. Writes already
   in progress are allowed to finish.
3. It builds `held_seqs` from durable storage. Doing this after step 2 ensures
   the list is complete.
4. It closes the old connection with a reset (section 12).
5. It sends the ACK on the new connection.

### What the client resends

The client **must** resend every request that has no reply yet, or only a
retryable error, and is not in `held_seqs`, in ascending order and with the original `seq`, before it sends
anything new. A number listed in `held_seqs` counts as acknowledged.

Example: the client has ACKs for 1, 2 and 3, and none for 4, 5 and 6. It sends
`last_seen_seq: 3` and receives `held_seqs: [1, 2, 3, 5]`. It resends 4 and 6.
Number 5 was stored, but its ACK was lost.

### Detecting a lost answer

If any number from 1 to `last_seen_seq` is missing from `held_seqs`, the server
has lost an acknowledged answer. This must never happen. Both sides log it as a
critical error, which gives E5 a direct check of the zero-loss requirement.

The client also checks that `held_seqs` contains **every** `seq` it has an ACK for.
This covers numbers above `last_seen_seq`, which stops increasing at a SAVE
rejected with `BAD_REQUEST`.

### A second LOGIN

A LOGIN always creates a new session with a new token and its own sequence
starting at 1. It revokes the student's previous token. The old connection, if it
is still open, receives `INVALID_TOKEN` and is closed. The server logs each second
login for the invigilator, with the student ID, the time and both IP addresses.

- Saved answers belong to the student, not the session, so they are kept. Answers
  from a newer session replace those from an older one.
- Reusing the old session would be unsafe. Two devices could use the same `seq`
  for different answers, and one would be lost without anyone noticing.
- A client that receives `INVALID_TOKEN` **must** ask the student before logging in
  again. Automatic logins would let two open clients keep disconnecting each
  other.
- After that login, the client compares its unacknowledged answers with
  `saved_answers`. It sends those it still needs as new SAVEs in the new session.

## 11. Timeouts and liveness

The mobile group has a 60 ms one-way delay, 20 ms jitter and 2% loss. That gives
a round trip of about 120 ms and a TCP retransmission timeout (RTO) of roughly
0.4 s, which doubles on each further loss.

| Setting | Default | Justification |
|---------|---------|---------------|
| Heartbeat interval | 15 s without sending anything | Keeps NAT mappings active. With a save every 30 s, 2,000 clients send about 133 small requests per second in total. |
| Idle timeout (server) | 45 s without a complete frame, not counting the time a reply takes | Three heartbeat intervals. A mobile link can be down for about 25 s (six doubling retransmissions) and still recover in time. |
| First-frame timeout (server) | 10 s from accept to a complete LOGIN or RESUME | Limits how long a silent connection can hold a slot. The client connects only when the student presses Log in, so typing time does not count. |
| Read timeout (server) | 10 s from the first byte of a frame to its last | A 40 KB answer takes about 0.2 s at 2 Mbps, so this allows for several retransmissions. The timer **must not** restart on each byte, or a slow client could hold the connection forever. |
| Write timeout (server) | 30 s to send one reply | With 2% loss, TCP reaches only about 0.8 Mbps on the mobile path, so a 512 KiB paper takes about 5 s and the largest allowed reply (2.5 MiB) about 25 s. |
| Connect timeout (client) | 10 s | Allows for SYN retransmissions at about 1, 3 and 7 s. |
| Reply timeout (client) | 10 s; 30 s for GET_PAPER | Matches the 10 s deadline-spike target. The paper needs longer, as above. |
| TCP keep-alive (both) | idle 60 s, interval 10 s, 3 probes | A backup that finds a dead peer in about 90 s. The Linux default waits 2 hours before its first probe. |

**Heartbeat or keep-alive?** The heartbeat is the main mechanism. It finds a dead
peer within 45 s, shows that the application is working and not only the kernel,
and refreshes the exam timer. Keep-alive still helps if the application's own
timer fails. E6 compares the two.

**Keep-alive does not cover every dead connection.** It only probes a connection
that is idle. If the server has sent data that is not yet acknowledged, Linux
retransmits it instead, and gives up only after `tcp_retries2` attempts (15 by
default, about 15 minutes). The application timeouts limit that wait:

- **Large replies**, such as the paper: the **30 s write timeout**. The reply does
  not fit in the socket's send buffer, so the write blocks and the timeout applies.
- **Small replies**, such as an ACK: the **45 s idle timeout**. A small reply fits
  in the send buffer, so the write succeeds at once even if the peer is gone, and
  the write timeout never starts. The dead peer sends no more frames, so the idle
  timeout closes the connection.

`TCP_USER_TIMEOUT` is an optional Linux socket setting that limits how long sent
data may stay unacknowledged. It covers both cases in the kernel. It is not used by
default, but E6 may compare it.

## 12. Closing the connection

The side that closes first holds the TIME_WAIT state, which lasts 60 seconds on
Linux. **The client therefore closes first whenever possible**, so that the
sockets are spread over the clients and do not build up on the server.

| Situation | Who closes first | How |
|-----------|------------------|-----|
| Normal end | Client | Closes after the ACK for SUBMIT. If it has not closed within 5 s, the server does. |
| `EXAM_CLOSED` | Client | Closes after showing the result, or keeps the connection if the reason is `NOT_STARTED`. The idle timeout is the fallback. |
| Error with `close: true`, including overload | Client, if it cooperates | The server sends the error, then waits up to 1 s for the client to close, discarding anything it receives. After that, the server closes. |
| Idle timeout | Server | Reset (RST): the peer is probably gone. |
| First-frame, read or write timeout | Server | Reset (RST): the peer is silent, too slow or gone, and no reply is owed that it could read. |
| Old connection after RESUME | Server | Reset (RST), for the same reason. |
| Server shutdown | Server | Finishes writes in progress, sends their ACKs, then closes. |

**Why the server waits 1 second.** If it closed immediately with unread data in
its buffer, the kernel would send a reset, and the client could lose the error
message before reading it. Waiting also lets a well-behaved client close first.
At most 200 connections may wait this way. Beyond that the server resets them, so
that rejected clients cannot use up its resources.

**Why a reset is acceptable for idle and replaced connections.** It creates no
TIME_WAIT. Nothing is lost, because unacknowledged requests are resent after
RESUME.

**What TIME_WAIT costs each side:**

- On the **server** it uses memory, but not ports, since every connection shares
  port 9000. It can block a restart from binding the port, so the server sets
  `SO_REUSEADDR`.
- On the **client** each one occupies an ephemeral port. A student has one
  connection, so this does not matter. A load generator running thousands of
  clients from one address can run out, so it needs several source addresses.
- The expected number is the close rate multiplied by 60 s. For example, if the
  server closed 100 rejected connections per second itself, it would hold about
  6,000 TIME_WAIT sockets.

## 13. Client retry rules

Before attempt `n` (starting at 0), the client waits a random time:

```
wait = random(0, min(cap, base * 2^n))
```

| Parameter | Default | Reason |
|-----------|---------|--------|
| `base` | 2 s | Spreads the first retry of 2,000 clients to about 1,000 per second |
| `cap` | 30 s | A student never waits long once the server is back |
| `cap` in the last 60 s of the exam and the grace window | 2 s | A longer wait could miss the deadline |
| Maximum attempts | 10 | Covers 210 s at most, and 105 s on average. The client then shows a Retry button. |

| Situation | What the client does |
|-----------|----------------------|
| Connect fails or times out | Waits, then connects again |
| Connection drops, or a reply times out | Closes the connection, waits, reconnects and sends RESUME (or LOGIN, if it has no token yet) |
| `OVERLOADED` or `RATE_LIMITED` | Waits `retry_after_ms` **plus** the random wait, then retries with the same `seq`. It reconnects first if `close` was true. |
| `BAD_REQUEST` | Does not retry the same request. Logs it, alerts the student that this answer was **not saved**, keeps the text, and continues on the same connection. |
| `BAD_FRAME` | Does not resend that frame. Logs it, alerts the student, then reconnects and sends RESUME for the remaining requests. |
| `AUTH_FAILED`, `INVALID_TOKEN`, `EXAM_CLOSED` (`ENDED` or `SUBMITTED`) | Does not retry automatically |

- The attempt counter resets to 0 only after a successful LOGIN or RESUME, or
  after the retried request is acknowledged. A successful TCP connect is not
  enough, because an overloaded server may still accept connections and then
  reject them.
- The client **must** keep unacknowledged answers when its attempts run out.

### Avoiding a reconnection storm

If the server crashes, all 2,000 clients notice at the same moment. With fixed
delays they would all return together, overload the server and repeat. Four rules
prevent this:

1. The wait is random over the **whole** interval, so clients spread out.
2. The interval doubles, so the load falls while the server is down.
3. `retry_after_ms` lets a busy server push clients back further.
4. RESUME is cheap. It only reads data, and the client resends at most 8 requests
   at a time.

E5 tests this with a crash and restart.

## 14. Limits and NAT

The campus lab group is 50% of the students, so up to **1,000 students may share
one IP address**. A strict per-IP limit would lock out the whole lab.

| Phase | Limit by | Default | Reason |
|-------|----------|---------|--------|
| Before LOGIN or RESUME | IP address | 100 new connections per second (burst 200), and 200 connections not yet logged in | The address is all the server knows. 1,000 lab students logging in over 10 s make 100 connections per second. |
| Successful LOGINs | Student | 3 in 60 s | Each one writes to disk, and a client that can log in is not slowed down by the limit per IP address. |
| After LOGIN or RESUME | Token | 5 requests per second (burst 20), and 1 connection | The token identifies one student, so a misbehaving client affects only itself. Normal use is about 1 request every 15 s. |

Once a connection has logged in, it **no longer counts** towards its IP address's
limit. This is what allows 1,000 students behind one address to stay connected.

A successful LOGIN or RESUME also **returns the new-connection token** that the
connection used. Clients that log in are therefore limited only by the 200 connections
not yet logged in, so a whole lab can reconnect within seconds after a server restart.
Connections that fail to log in or stay silent return nothing, and still use up the
100 per second.

**How long refused clients wait.** `retry_after_ms` depends on the limit:

| Refused because of | `retry_after_ms` |
|--------------------|------------------|
| `OVERLOADED`: too many connections or requests in the whole server | 2,000 to 5,000, increasing with the number of clients refused recently |
| `RATE_LIMITED` before login | Up to 5,000, increasing in the same way |
| `RATE_LIMITED`: too many LOGINs of one student | Until the next LOGIN is allowed, at most 60,000 (5,000 near the deadline, see below) |
| `RATE_LIMITED` after login | Until the next request is allowed, at most 200 |
| Second GET_PAPER while the paper is being sent, or a storage failure | 1,000 |

In the **last 60 s of the exam and in the grace window** it is at most 1,000, or at most
5,000 after too many LOGINs. A longer wait could miss the deadline. The limit on LOGINs
itself stays the same, so a client that returns after 5 s may be refused again.

**Too many LOGINs.** The 4th successful LOGIN of a student within 60 s gets
`RATE_LIMITED`, and the connection closes. The existing session continues, and no token
is returned to the IP address. Wrong passwords do not count, so a stranger cannot lock a
student out. RESUME is not limited in this way: it is the normal way back after a lost
connection, and it writes nothing to disk.

**Remaining weakness:** an attacker inside the lab shares its IP address and can
use up its login allowance, which delays logins from that lab. Students who are
already logged in are not affected. E7 measures this. A client with valid credentials
gets its token back each time, so the limit per IP address does not slow it down. The limit
on LOGINs per student covers that case.

These limits act only on connections the kernel has accepted. A SYN flood must be
handled below the application, for example with SYN cookies.

## 15. Sequence diagrams

### Normal exam

```mermaid
sequenceDiagram
    participant C as Client
    participant S as Server
    participant D as Durable store
    C->>S: TCP handshake
    C->>S: LOGIN(student_id, credential)
    S->>D: Store session
    D-->>S: Flushed
    S-->>C: ACK(token, exam_end, remaining_ms)
    C->>S: GET_PAPER(token)
    S-->>C: ACK(paper, saved_answers)
    loop About every 30 s
        C->>S: SAVE(token, seq, question_id, answer)
        S->>D: Write answer
        D-->>S: Flushed
        S-->>C: ACK(seq, remaining_ms)
    end
    C->>S: HEARTBEAT(token) after 15 s of silence
    S-->>C: ACK(remaining_ms)
    Note over C: All SAVEs acknowledged
    C->>S: SUBMIT(token, next seq)
    S->>D: Mark as submitted
    D-->>S: Flushed
    S-->>C: ACK(seq)
    C->>S: FIN (client closes first and holds TIME_WAIT)
```

### Lost ACK and retry

TCP retransmits lost packets by itself. An ACK is lost for good only when the
connection breaks before it is delivered.

```mermaid
sequenceDiagram
    participant C as Client
    participant S as Server
    participant D as Durable store
    C->>S: SAVE(seq 7, Q3)
    S->>D: Write answer
    D-->>S: Flushed
    S--xC: ACK(seq 7) is lost, link is down
    Note over C: No reply within 10 s
    C->>C: Close, then wait a random time
    C->>S: New connection, RESUME(last_seen_seq 6)
    S-->>C: ACK(held_seqs 1 to 7)
    Note over C: 7 is held, so no resend is needed
    opt The client resends 7 anyway
        C->>S: SAVE(seq 7, Q3, same content)
        Note over S: Already stored, nothing is written
        S-->>C: ACK(seq 7, DUPLICATE_OK)
    end
```

### Disconnect and RESUME

```mermaid
sequenceDiagram
    participant C as Client
    participant S as Server
    participant D as Durable store
    Note over C,S: 1 to 3 acknowledged on connection A
    C->>S: A - SAVE(seq 4)
    S->>D: Write answer 4
    D-->>S: Flushed
    S--xC: A - ACK(seq 4) is lost
    C--xS: A - SAVE(seq 5) is lost
    Note over C: Link drops, the server still sees A as open
    C->>C: Wait a random time
    C->>S: B - New connection, RESUME(last_seen_seq 3)
    S->>S: Detach A, let its writes finish
    S->>D: Read held sequence numbers
    D-->>S: 1, 2, 3, 4
    S--xC: A - RST
    S-->>C: B - ACK(held_seqs 1, 2, 3, 4)
    C->>S: B - SAVE(seq 5), same content as before
    S->>D: Write answer 5
    D-->>S: Flushed
    S-->>C: B - ACK(seq 5)
```

### Overload and backoff

```mermaid
sequenceDiagram
    participant C as Client
    participant S as Server
    C->>S: TCP handshake
    Note over S: Connection limit reached
    S-->>C: ERROR(OVERLOADED, retry_after_ms 2000, close true)
    C->>S: FIN (client closes first)
    Note over C: Wait 2 s + random(0, 2 s)
    C->>S: TCP handshake
    S-->>C: ERROR(OVERLOADED, retry_after_ms 2000, close true)
    C->>S: FIN
    Note over C: Wait 2 s + random(0, 4 s)
    C->>S: TCP handshake
    C->>S: LOGIN(student_id, credential)
    S-->>C: ACK(token, exam_end, remaining_ms)
    Note over C: Attempt counter resets to 0
```

## 16. Decisions

| # | Topic | Decision | Section |
|---|-------|----------|---------|
| 1 | Encryption | Plain TCP in the isolated lab; TLS required for real use | 1 |
| 2 | Credentials | Pre-generated test credentials, salted SHA-256, loaded at startup; production would use argon2 or bcrypt in a separate service | 10 |
| 3 | Students who never submit | Answers held at the end of the grace window become final automatically | 9 |
| 4 | Server downtime | `exam_end` stays fixed; documented as a limitation | 9 |
| 5 | Second login | Allowed; replaces the first session and is logged for the invigilator | 10 |
| 6 | Grace window | 15 s; late arrivals are logged | 9 |
| 7 | Invalid content | `BAD_REQUEST`, and the connection stays open | 2, 5, 7, 13 |
| 8 | Limits | Defaults accepted; E1 and E7 validate them | 1, 14 |
| 9 | Paper size | Configurable synthetic paper: about 20 KB by default, about 512 KB (for example 40 questions) for E8 | 1, 2 |
| 10 | Many invalid requests | `BAD_FRAME` and close after 20 `BAD_REQUEST` replies on one connection | 2, 5 |
| 11 | Reconnecting labs | A successful LOGIN or RESUME returns the per-IP token; refused clients wait at most 1 s near the deadline | 14 |
| 12 | Repeated logins | At most 3 successful LOGINs per student in 60 s | 14 |

**Why two paper sizes:** if all 2,000 students download the paper within 10 s, the
512 KB paper needs about 840 Mbps on average, and the 20 KB paper about 33 Mbps.
With the large paper in E2, the link could become the bottleneck and hide the
backlog effects that E2 measures. E8 needs the large paper because buffer sizes
and congestion control have little effect on a short download. Each experiment
must record the paper size it used.
