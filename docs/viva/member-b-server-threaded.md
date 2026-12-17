# Viva notes: server_threaded.py (Member B)

Code: [server_threaded.py](../../server_threaded.py). It shares
[server_common.py](../../server_common.py) (Member A) with the asyncio server. Tests:
[test_server_threaded.py](../../tests/test_server_threaded.py) for the threads, and
[test_server_async.py](../../tests/test_server_async.py), which runs every test against both
servers. Rules: [PROTOCOL.md](../PROTOCOL.md), sections 1, 2, 11 and 12.

The code and these notes were generated with Claude Code, as recorded in
[AI_DECLARATION.md](../../AI_DECLARATION.md). Say so if asked. Read the code next to
these notes, and practise the answers in your own words.

## The idea in one minute

Every client gets its own thread. The thread waits for a request, handles it, sends the reply and
waits again. While it waits, the operating system runs other threads. The code of one client reads
from top to bottom, and a slow client holds up only its own thread. The price is paid per client:
a stack, a thread to start, and switches between threads. E1 measures that price against
`server_async.py`, where one thread serves everyone.

## The main parts

| Part | Purpose |
|------|---------|
| `ThreadedServer._accept_loop()` | The acceptor thread: takes new connections and starts a thread for each |
| `Connection._serve()` | The loop of one client: receive, decode, handle, send |
| `Connection._wait()` | Blocks in `poll()` until something happens or a deadline passes |
| `Connection._give_order()` | Lets another thread ask this one to close |
| `_finalize_at_grace_end()` | One thread that submits open exams when the grace window ends |
| `_shut_down()` | Runs after SIGTERM: stop accepting, finish requests, close the store |

## The path of one SAVE

1. The client's thread is blocked in `poll()`. Data arrives, and the kernel wakes it.
2. `FrameDecoder` returns the complete messages, and we note the arrival time.
3. `ExamService.handle()` checks the request and gives the answer to the store. The thread blocks
   until the answer is on the disk. The store flushes the answers of many threads together.
4. `_send()` writes the ACK. If the send buffer is full, the thread waits in `poll()` again.
5. The metrics record the latency, and the thread waits for the next request.

## The GIL

Python's global interpreter lock (GIL) lets only one thread run Python code at a time. 2,000 threads
therefore do not use more CPU cores for Python code than one thread does. Threads still help,
because a thread gives up the GIL while it waits in `poll()`, for the disk or for a lock.

The GIL costs something too. A busy thread may keep it for 5 ms before it must let another one run.
If many clients send at the same moment, their threads queue for it.

The GIL does not make our code safe. Python can switch threads between any two steps, so shared data
needs locks. They are in `limits.py`, `metrics.py`, `session.py`, `store.py` and here.

## How one thread closes another thread's connection

When a student resumes on a new connection, the old one must be reset. The new connection's thread
must not simply close the old socket. The kernel reuses the numbers of closed sockets at once, so the
old thread could then read from a stranger's connection. Instead:

1. The new thread writes an order into the old connection, under a lock.
2. It calls `shutdown(SHUT_RD)` on the old socket. On Linux this wakes the old thread and sends
   nothing to the client.
3. The old thread finds the order and closes its own socket.

This also works while the old thread is stuck sending to a client that does not read.

## Why it degrades

| Cost | V1 | V3 | Check in E1 |
|------|----|----|-------------|
| Memory per idle client (measured) | about 30 KB | about 9 KB | RSS at 2,000 clients |
| Threads | One per client | A few | `threads` in the metrics |
| Address space | 512 KB of stack per thread, and more for `malloc` | Little | VSZ |
| Context switches per request, one at a time (measured) | about 1 | about 1 | `pidstat -w` under load |
| Waiting for the GIL | Many threads | Event loop and a few workers | p99 latency |
| Starting a thread | 50 to 100 us per client (estimate) | None | Login burst |
| System limits | Open files and number of threads | Open files | Log: `can't start new thread` |

The measured values come from one run with 1,000 clients on a laptop. With so little load the
servers look alike: CPU time per request was about 75 us in both. We expect the difference when many
clients are active at the same time. If E1 shows something else, report what E1 shows.

## Rejected alternatives

| Alternative | Why we did not choose it |
|-------------|--------------------------|
| A reader and a writer thread per client | Twice the threads, and no gain: requests of one client are handled in order anyway. One thread also keeps the replies in order without a reply queue. |
| `settimeout()` | It starts again with every call. A client that sends one byte every 9 s would never reach a limit of 10 s. |
| Closing another thread's socket directly | Its number could already belong to a new client |
| The default stack of 8 MB | 2,000 threads would reserve 16 GB of address space |
| A stack of 128 KB | One frame with deeply nested JSON crashed the whole process in our experiment |
| A fixed number of threads | That is V2 (`server_pool.py`) |

## Likely questions

**1. If the GIL allows only one thread at a time, why use threads?**
Because the threads mostly wait, for the client or for the disk. They give up the GIL while they
wait. Threads would not help with heavy computing in Python.

**2. What happens if one client stops reading its reply?**
Its send buffer fills, and only its own thread blocks. After 30 s the connection is reset. A test
blocks 20 threads this way and checks that another client still gets its ACKs quickly.

**3. How do you stop slowloris?**
A frame must be complete 10 s after its first byte, and more bytes do not move that deadline. An
attacker still holds one thread per connection until then, which costs more than in V3. The
connection limits bound the number of threads.

**4. The client may send 8 requests without waiting. How do replies stay in order?**
One thread reads, handles and answers them one after the other. Requests that it has not read yet
wait in the kernel. If the kernel's buffer is full, TCP stops the client.

**5. A request waits behind a slow one until the grace window is over. Is it refused?**
No, if it had arrived in time. The thread reads it late, but it knows how long it was busy, and
subtracts that from the arrival time. This can favour the client by at most the time that we were
busy ourselves. A test blocks the database across the deadline and checks that all ACKs come.

**6. Why 512 KB of stack?**
Python's JSON parser uses the stack for nested brackets. At 128 KB, one hostile frame ended the
process and with it everybody's connection. 256 KB was enough, so the server refuses less than that.
512 KB leaves a margin. Only the part that is used takes real memory.

**7. What if the system cannot start another thread?**
Python raises `RuntimeError`. We log it, reset that one client and go on. The others notice nothing. A
test limits the address space to force this.

**8. Why is the comparison with the asyncio server fair?**
Both use the same protocol, rules, store, limits, metrics and socket settings, and pass the same
tests. Only the way of waiting differs. One difference remains: V3 reads ahead while it handles a
request, and V1 leaves up to about 64 KB in the kernel. Normal clients do not send that much ahead.

## Known weaknesses

- A student may wait longer than in V3 when many clients are active at once. Our test with 500
  clients hints at that: logins took longer than in V3 in most runs, but connecting did not. The load generator ran
  on the same machine, so this is indicative only.
- A connection that is already waiting for its client to close does not react to a reset order. It
  closes after at most 1 s anyway.
- Waking a thread with `shutdown(SHUT_RD)` depends on Linux. The server runs only there.
- If the disk hangs for ever, all threads that store something hang too, and so does the shutdown.
  The process must then be killed, which is safe: no ACK was sent.

## Practise before the viva

- Start the server, connect three clients, and look at the threads with `ps -L -p <pid>`.
- Draw the two threads and the order between them when a student resumes.
- Set `thread_stack_bytes` to 131072 and explain the message.
- Remove the line that subtracts the waiting time in `_receive()`, run the tests, and explain which
  one fails. Then put it back.
