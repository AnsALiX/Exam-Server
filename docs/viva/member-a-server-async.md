# Viva notes: server_async.py (Member A)

Code: [server_async.py](../../server_async.py), [server_common.py](../../server_common.py)
(settings, sockets, logs), [smoke_client.py](../../tools/smoke_client.py). Tests:
[test_server_async.py](../../tests/test_server_async.py) and
[test_server_common.py](../../tests/test_server_common.py). Rules:
[PROTOCOL.md](../PROTOCOL.md), sections 1, 2, 11 and 12.

The code and these notes were generated with Claude Code, as recorded in
[AI_DECLARATION.md](../../AI_DECLARATION.md). Say so if asked. Read the code next to
these notes, and practise the answers in your own words.

## The idea in one minute

One thread serves all clients. It asks the kernel which sockets have news, and runs a short
function for each of them. Students are silent most of the time, and a silent client costs only
some memory. The danger is that one slow function delays everyone. Anything that waits for the disk
therefore runs in worker threads. The server only moves bytes; the rules are in `session.py`.

## The main parts

| Part | Purpose |
|------|---------|
| `Connection` | One client: decodes frames, keeps the order, watches timeouts, closes |
| `Connection._work()` | One coroutine per client that handles its requests one by one |
| `AsyncServer` | Creates the shared parts, finalizes the exam, shuts down |
| `load_config()` | Reads the YAML file and the flags; refuses unknown or wrong settings |
| `create_listener()` | Creates the listening socket and logs the values that Linux really uses |

## The path of one SAVE

1. epoll reports data. asyncio calls `data_received()`.
2. `FrameDecoder` returns the complete messages. We note the arrival time.
3. The limits count the request, and it goes into this client's queue.
4. `_work()` takes it out and waits for `handle_async()`. The event loop serves others meanwhile.
5. A worker thread stores the answer. The store flushes it to disk.
6. Back on the loop, `_send()` writes the ACK and waits until the kernel has taken it.
7. The metrics record the latency, and `_work()` takes the next request.

## Backpressure

A client that does not read must not fill our memory. This happens step by step:

1. The client stops reading, so its receive buffer fills and its TCP window closes.
2. Our send buffer in the kernel fills. `_send()` waits, so no further reply is produced. At most
   one reply per client waits in our memory.
3. If more than 64 KB or more than 8 requests are waiting, we stop reading from this client.
4. Our receive buffer fills, our TCP window closes, and the client can no longer send.
5. After 30 s without progress to the end of the reply, we reset the connection.

Other clients notice nothing.

## Timeouts

| Timeout | Default | Starts | Why |
|---------|---------|--------|-----|
| First frame | 10 s | At accept | A silent connection must not hold a place |
| Read | 10 s | At the first byte of a frame | Stops slowloris, because more bytes do not restart it |
| Idle | 45 s | At the last complete frame or its reply | Finds dead clients: three missed heartbeats |
| Write | 30 s | When a reply does not fit into the send buffer | Finds clients that do not read |

There is one timer per connection, set to the earliest deadline. When a deadline moves further
away, the old timer is left alone. It fires too early, looks again and sets a new one. This is
cheaper than a new timer for every frame.

## Closing

| Situation | How | TIME_WAIT |
|-----------|-----|-----------|
| Normal end | The client closes first | On the client |
| Error with `close: true` | Send the error, wait up to 1 s for the client, then close | On the client, if it cooperates |
| More than 200 waiting like this | Reset | None |
| Timeout, or session resumed elsewhere | Reset | None |
| Shutdown | Finish the requests, then close | On the server |

A reset is made with `SO_LINGER` and a time of 0.

## Socket options

On Linux, an accepted socket starts with a copy of the listening socket's options, such as
`TCP_NODELAY`, the keep-alive times and the buffer sizes. We set them on the listening socket, so
every client has them from the start. For the receive buffer this is the only right place: the
window scale is agreed in the handshake, before `accept()` returns.

`connection_made()` sets them again on each accepted socket. On Linux this changes nothing: our
tests pass without it. We still do it for portability. POSIX does not say which options are
copied, so another system may behave differently. asyncio also switches `TCP_NODELAY` on by itself
for sockets that were created with an explicit TCP protocol number. Ours are not, but that is a
detail that could change, and E3 and E8 need the option off in some runs. The log line
`first accepted socket` shows the values that the kernel really uses.

## Crash recovery

The server keeps no answers of its own, so there is nothing to rescue after a crash:

- An ACK is sent only after the disk flush. SQLite replays its log at the next start.
- Tokens are in the database too, so RESUME works after a restart.
- The client sends everything without an ACK again. The store recognises what it already has.

In the crash test, 50 clients save without a pause. The server is killed with SIGKILL and started
again on the same database. Every acknowledged answer must be there, and it was in all runs. This
shows that nothing is lost when the **process** dies. It does not simulate a power cut, because
the operating system keeps running. For that we rely on the flush (see the notes on `store.py`).

## Rejected alternatives

| Alternative | Why we did not choose it |
|-------------|--------------------------|
| asyncio streams (`StreamReader`) | Shorter, but hides when bytes arrived and reads ahead by itself. We need the arrival time for the grace window, and control over reading. |
| Store answers directly on the event loop | One disk flush would stop all clients. A test blocks the database and checks that other clients still get replies. |
| `aiosqlite` | Also uses a thread inside, and would give V3 a different store from V1 and V2 |
| One coroutine per request | Replies could overtake each other |
| Several processes | Would use more CPU cores, but the limits and the list of active sessions would have to be shared between them |
| uvloop | Faster, but E1 would then also compare event loops |
| Close at once after an error | The client could lose the error message, and TIME_WAIT would pile up on the server |

## Likely questions

**1. How can one thread serve 2,000 clients?**
Because they are almost always silent. epoll returns only the sockets with news, so silent clients
cost no CPU time. 2,000 students produce about 133 small requests per second in normal use.

**2. Where is the limit of this design?**
One CPU core. JSON, system calls and `accept()` all run on one thread. The worker threads do not
help, because of Python's global interpreter lock. We expect `cpu_percent` near 100 and rising
latency for everyone at the same time. E1 has to confirm this.

**3. Why are worker threads needed at all?**
SQLite blocks while it flushes. On the event loop, a flush of a few milliseconds would stop all
clients. The threads only wait for the disk, so they hardly compete for the CPU.

**4. What is backpressure, and how do you do it?**
A slow receiver must slow down its sender. We stop reading from a client whose replies pile up. TCP
does the rest: our receive window closes and the client cannot send more.

**5. Why must the client close first?**
Whoever closes first holds the connection in TIME_WAIT for 60 s. With 2,000 clients it is better
to have one on each client than 2,000 on the server. A test reads `/proc/net/tcp` and checks that
the client's side has it.

**6. Why do you wait a second before closing after an error?**
If we close while unread data is in our socket, Linux sends a reset, and the client may lose the
error message. While waiting, we read and throw away whatever arrives.

**7. A client resumes while its old connection still looks open. What happens?**
`session.py` detaches the old connection, waits for its last write, and builds the list of stored
numbers. The server then resets the old connection before it answers the new one.

**8. What happens on SIGTERM?**
The server stops accepting. It finishes the requests that have arrived and sends their ACKs, for at
most 10 s. Then it closes the connections, writes the last metrics line, closes the store and ends
with exit code 0. A test checks that a SAVE waiting for the disk still gets its ACK.

## Known weaknesses

- Only one CPU core is used, as explained above.
- Every opened and closed connection writes a log line. In a connection flood this becomes many
  lines, although writing them does not stop the event loop.
- If the disk hangs for ever, the shutdown hangs too, because it waits for the store. The process
  must then be killed, which is safe.
- If the database is slow to open, clients wait in the backlog, because the port is opened first.
- The tests ran on one machine over loopback. Latencies from them are indicative only.

## Practise before the viva

- Start the server and use `tools/smoke_client.py`: login, save, drop, resume, resend. Explain
  every reply.
- Watch the same with `tcpdump -i lo port 9000`. Find the handshake, the FIN and the RST.
- Change `handle_async` to a direct call of `handle`, run the tests, and explain which one fails.
  Then put it back.
- Draw the five steps of backpressure with both kernels and their buffers.
