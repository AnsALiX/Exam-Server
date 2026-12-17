# Viva notes: loadgen/ (Member C)

Code: [loadgen/](../../loadgen/): [student.py](../../loadgen/student.py) (one student),
[guard.py](../../loadgen/guard.py) (CPU guard), [check.py](../../loadgen/check.py) (zero-loss
check), [report.py](../../loadgen/report.py), [\_\_main\_\_.py](../../loadgen/__main__.py) (one
process), [lab_run.sh](../../loadgen/lab_run.sh) (a run through the lab),
[config.example.yaml](../../loadgen/config.example.yaml). Tests:
[test_loadgen.py](../../tests/test_loadgen.py). Rules: [PROTOCOL.md](../PROTOCOL.md), sections
6, 10 and 13. Results: [evidence/raw/loadgen/](../../evidence/raw/loadgen/).

The code and these notes were generated with Claude Code, as recorded in
[AI_DECLARATION.md](../../AI_DECLARATION.md). Say so if asked. Run it yourself before the viva,
and practise the answers in your own words.

## The idea in one minute

Each simulated student is a coroutine that behaves like the real exam client: it logs in, downloads
the paper, saves every 30 seconds, sends heartbeats, loses its connection now and then, resumes,
and submits near the deadline. It uses `protocol.py`, so it speaks exactly what the servers speak.
It writes down every reply and every answer the server acknowledged. After the run, `check.py`
compares those acknowledgements with the database: if one is missing, an acknowledged answer was
lost. A CPU guard makes sure that the load generator itself was not the bottleneck.

## How a run works

```bash
STUDENTS=50 TIME_SCALE=60 bash loadgen/lab_run.sh --set arrival.spread_s=10
```

1. It sets the exam to start in 20 s and to last 3600 / 60 = 60 real seconds.
2. It starts the lab with the group sizes (50% lab, 30% hostel, 20% mobile), so each group's link
   has the rate of its students together. The server gets a new database for this run.
3. It starts one load generator in every client container, each with its own range of students.
   The containers run on the client CPUs, away from the server.
4. After the exam: the zero-loss check, then the summary over all processes.

## Time scale

`time_scale` compresses the steady state: with 60, a save every 30 s becomes one every 0.5 s, and
the hour lasts a minute. It does **not** compress the peaks (arrival spread, deadline window) or the
protocol's timers (10 s reply timeout, backoff from 2 s), because the network and the server do not
become faster. Consequence: 50 students at scale 60 send as many requests per second as 3,000
students would at normal speed. Report this with every compressed run.

## Measured in the run through the lab (50 students, scale 60)

From [run_summary.json](../../evidence/raw/loadgen/) of the final run. All four processes VALID,
zero-loss PASS. Typical latencies (p50): SAVE 8 ms on the lab link, 35 ms on the hostel link,
139 ms on the mobile link; that is roughly the round trip plus a few milliseconds for the server.
The mobile p99 of about 500 ms comes from retransmissions after 2% loss: the first retransmission
waits at least 200 ms.

## Design decisions

| Decision | Why |
|----------|-----|
| One request at a time per student | Enough at 2 requests per minute, and SUBMIT can then never overtake an unacknowledged SAVE (section 6) |
| Retries exactly as section 13 | Random wait over the whole interval, doubled each time, 2 s cap near the end. Otherwise the load generator would itself cause a reconnection storm. |
| Log the content hash of every acknowledged request | The check compares content too, not only numbers |
| Log a fingerprint, not the token | The logs are evidence and may be shared; a token is a secret |
| Roles drawn from the student's ID and the seed | The same students are slow or disconnect, however they are split over processes |
| Several processes, one per client container | One event loop uses one core. More students need more processes. |
| The CPU guard | Without it, a slow load generator would look like a slow server |

## The CPU guard

Every second it records how much of one core this process used, and how busy the CPUs it may
run on were (they are shared with the routers and other load generators). A sample is busy above
85%. If more than 10% of the samples taken while students were active are busy, the run is
`INVALID (client-bound)`, and its latencies must not be reported as the server's. A run without any
sample is invalid too: there is no evidence.

## Likely questions

**1. How do you prove that no acknowledged answer was lost?**
The clients write down every ACK, with the hash of what they sent. `check.py` opens the database
read-only and checks that each one is there with the same content, that every acknowledged SUBMIT is
recorded, and that the current answer to each question is the latest acknowledged one. The logs come
from the clients, so a server that forgets an answer cannot hide it.

**2. What happens when the connection drops?**
The student closes it, waits random(0, min(30 s, 2 s x 2^n)), reconnects and sends RESUME. Numbers in
`held_seqs` count as acknowledged, even if their ACK was lost. The rest are sent again with their old
number. A test with a scripted server loses an ACK and a request on purpose and checks both cases.

**3. Why is the wait random?**
If 2,000 clients wait the same time, they all come back together and overload the server again.

**4. What does the time scale change about the load?**
It multiplies each student's request rate. 50 students at 60x is like 3,000 students. The
server's limit of 5 requests per second per token allows up to about 75x with our intervals.

**5. How do you know the load generator was not the bottleneck?**
The CPU guard (above). In our run, the process never used more than 8% of a core and the client CPUs
at most about a third.

**6. What does the slow-client mode do?**
A small receive buffer, and reading at a fixed rate. The server's send buffer fills, and it must
cope without blocking others. Its reply timeout counts from the last byte received, so a slow
download is not counted as a failure.

**7. What is the difference between the two disconnect modes?**
`reset` closes with RST, like an app that crashed. `abandon` leaves the socket open and silent,
like a phone that lost signal: the server notices only when RESUME arrives on a new connection.

**8. What is per-request mode for?**
E4: every request opens a new connection and starts with RESUME. That shows the cost of handshakes
and TIME_WAIT compared with one persistent connection.

## Known weaknesses

- One request at a time: the server's limit of 8 requests in flight per connection is not tested
  by the load generator.
- A second LOGIN (two devices) is not simulated.
- Students behind the NAT all come from one container per process; per-student rate limits are not
  modelled by the lab (see the labnet notes).
- Everything runs on one machine, so results are indicative of this hardware only.

## Practise before the viva

- Run `lab_run.sh` with 50 students and explain each line of the summary.
- Delete a row from `requests` in a copy of the database, run `check.py`, and explain the result.
- Run with `--set connection.mode=per_request` and compare the number of connections.
- Set `--set guard.busy_share=0` and explain why the run becomes INVALID.
