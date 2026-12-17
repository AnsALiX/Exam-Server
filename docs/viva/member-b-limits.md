# Viva notes: limits.py (Member B)

Code: [limits.py](../../limits.py). Tests: [test_limits.py](../../tests/test_limits.py).
Benchmark: [bench_limits.py](../../scripts/bench_limits.py). Rules:
[PROTOCOL.md](../PROTOCOL.md), sections 1, 5, 11, 12 and 14.

The code and these notes were generated with Claude Code, as recorded in
[AI_DECLARATION.md](../../AI_DECLARATION.md). Say so if asked. Read the code next to
these notes, and practise the answers in your own words.

## The idea in one minute

`limits.py` decides whether the server accepts a connection or a request. Before login, it limits
by IP address. After login, it limits by session token. Limits for the whole server protect it when
everyone comes at once. Each refusal carries a code, a waiting time, and whether the connection
closes. The module never touches a socket and never waits, so all three servers share it.

## The limits

| Limit | Default | Code | Connection |
|-------|---------|------|------------|
| Connections, whole server | 2,500 | `OVERLOADED` | Closes |
| Requests in progress, whole server | 2,000 | `OVERLOADED` | Stays open |
| New connections per address | 100 per second, burst 200 | `RATE_LIMITED` | Closes |
| Connections per address, not logged in | 200 | `RATE_LIMITED` | Closes |
| Requests per token | 5 per second, burst 20 | `RATE_LIMITED` | Stays open |
| Requests waiting on one connection | 8 | `RATE_LIMITED` | Before login: closes. After: stays open. |
| Connections waiting for the client to close first | 200 | none | Reset |

One connection per token is enforced by `session.py`: RESUME detaches the old connection.
`limits.py` only logs a critical error if it ever sees two.

## The NAT problem

Up to 1,000 lab students share one IP address. For the server they look like one very busy client.

- A strict limit per address would lock out the whole lab.
- No limit per address would let one attacker take all connections.

The address is therefore used only until login, with limits sized for a full lab. At login the
connection stops counting for its address, and the student is limited by token instead. It also
returns the new-connection token it used. Students who log in therefore cost their address nothing
in the end, while connections that fail or stay silent still use up the 100 per second.

## Walkthrough

### `connection_opened()`

1. Is the server full? Checked first, so a flood causes no further work.
2. Does this address already have 200 connections that are not logged in?
3. Does its bucket have a token? Checked last, so a refusal for another reason uses no token.

### `request_arrived()` and `admit()`

`session.py` handles the requests of one connection one after the other, so `admit()` alone would
never see a 9th waiting request. The server therefore calls `request_arrived()` for each complete
frame. It counts the request and remembers a verdict. `admit()` delivers the verdict when the
request's turn comes, so replies stay in order and the spec's order of checks is kept.

### `release()`

Frees the place of a finished request. After a LOGIN or RESUME, `session.py` has just set the token.
This is where the connection moves from its address to its token, before the reply is sent, and
where the address gets its new-connection token back.

### `TokenBucket`

Holds up to `burst` tokens and gains `rate` tokens per second. Each request takes one. There is no
timer: the gain is calculated from the time that has passed when the bucket is used next.

### `RetryQueue`

Each refused client is promised the next free place, for example 10 ms, 20 ms, 30 ms and so on.
The wait is at most 5 s, so an attacker cannot push others back for longer. In the last 60 s of the
exam and in the grace window it is at most 1 s, because a longer wait could miss the deadline.

### `TimeoutPolicy`

Holds the timeouts of the spec. `next_deadline()` tells the server when to give up receiving. The
read timeout counts from the first byte of a frame and does not restart, which stops slowloris.

## What a decision costs

Measured with `bench_limits.py` in the Docker container on the development laptop (Python 3.11,
4 CPUs), three runs. These are indicative values, not experiment results.

| Operation | 1 thread | 8 or 64 busy threads |
|-----------|----------|----------------------|
| Accepted request, all four calls | 2.2 to 2.5 µs | 2.2 to 4.0 µs |
| Refused request, including metrics | 4.2 to 4.4 µs | 4.6 to 6.5 µs |
| Connect, log in and close | 10 to 11 µs | 156 to 294 µs |
| Refused connection | 3.3 to 3.6 µs | 34 to 97 µs |

Connecting gets slower with many threads, because it calls functions while holding a lock. Our
servers are designed to accept connections in one thread, at about 100 to 200 per second, so we
kept the simpler code there.

## Rejected alternatives

| Alternative | Why we did not choose it |
|-------------|--------------------------|
| Limit per IP address only | Locks out the lab behind NAT |
| Limit per token only | There is no token before login, so a flood of connections would be unlimited |
| Fixed window (a counter that restarts every second) | Allows twice the limit around the restart: 100 at the end of one second and 100 at the start of the next |
| Sliding log of all request times | Exact, but stores up to one entry for each request |
| Leaky bucket queue that delays requests | Holds requests in memory during an overload, and the client may time out |
| The same waiting time for everyone | All refused clients return together and are refused again |
| A minimum number of bytes per second | Punishes students with a bad mobile link. The total time for a frame already stops slow clients. |
| Refuse unknown addresses when the table is full | An attacker with many addresses could lock out every student |
| Block an address after abuse | Blocks the whole lab because of one person |
| Keep the new-connection token after a successful login | Our first version. After a server restart, a full lab needed at least 8 s to come back. |
| Limits only in the firewall (iptables) | It sees addresses but not tokens, and cannot send an error with a waiting time |

## Likely questions

**1. 1,000 students share one address. How do you avoid blocking them?**
The limit per address applies only until login, and it is sized for the lab: 1,000 logins over 10
seconds are 100 per second. A test logs in 1,000 clients from one address in 10 s, and none is
refused.

**2. What if all 1,000 connect within one second?**
It depends on how fast the server handles a login. Each successful login returns its token, so the
limit that counts is 200 connections not logged in at the same time. With fast logins nobody is
refused. If each login takes a full second, 200 get in at first. The other 800 are told when to
return, and all got in within 30 s in our simulation. A related test lets 1,000 clients RESUME within
3 s after a restart, at 0.2 s each, and none is refused.

**3. Why a token bucket and not a fixed window?**
A fixed window allows double the rate around its edge. A token bucket has no edges. It also allows
a short burst, which we need: after RESUME, a client may resend 8 requests at once.

**4. Why does `OVERLOADED` sometimes close the connection and sometimes not?**
If the connection limit is reached, the connection itself is the problem, so we close it. If too
many requests are in progress, closing would make things worse: the client would reconnect and send
RESUME, which costs more than a simple retry.

**5. Can an attacker fill your memory with many addresses?**
No. An idle entry is removed once its bucket is full again, and at most 10,000 idle ones are kept.
Beyond that the oldest is dropped. After 100,000 addresses, the table used about 6 MB. Faked
addresses never reach it, because they cannot complete the TCP handshake.

**6. Does this stop a SYN flood?**
No. A SYN flood fills the kernel's queue of half-open connections before `accept()` returns, so our
code never runs. SYN cookies help there: the kernel keeps no state until the handshake is complete.
E7 tests this separately.

**7. How do you stop slowloris?**
A client has 10 s from connecting to a complete LOGIN, and 10 s from the first to the last byte of
each frame. Extra bytes do not restart the timer. Until login it also holds one of the 200 places
of its address.

**8. What can an attacker inside the lab still do?**
Use up the login allowance of the shared address, which delays new logins from the lab. Students who
are logged in are not affected, and neither are other addresses. This is the price of using the
address at all. Possible answers are network access control in the lab, or early logins before the
exam starts. E7 measures the effect.

## Known weaknesses

- If logins are slow, a reconnecting lab is still refused in part. At 333 connections per second,
  the 200 places are full once a login takes about 0.6 s.
- A client with a valid login gets its new-connection token back every time, so the limits here do
  not stop repeated logins. `session.py` does: 3 successful logins per student in 60 s. RESUME is not
  limited in that way. It writes nothing to the disk.
- Near the deadline, refused clients are all told at most 1 s. They return closer together, and only
  the random wait of the client spreads them.
- An attacker with many IPv6 addresses avoids the limit per address. Only the limits for the whole
  server apply then. Our lab uses IPv4.
- The waiting times are estimates. A client that returns on time can still be refused.
- The limits work only if a server makes all the calls listed in the header. So far `server_async.py` and `server_threaded.py` do.

## Practise before the viva

- Draw a token bucket with rate 5 and burst 20 for a client sending 10 requests per second. When is
  the first one refused? (After about 4 s: it loses 5 tokens per second.)
- Explain which limits a connection counts for before login, after login and after RESUME.
- Remove the `refund()` call, run the tests, and explain which fail. Then put it back.
