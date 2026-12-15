# Experiments

From section 4.1 of the [assignment brief](../docs/assignment_statement.pdf).

| ID | Directed by | Experiment | Key parameters | Main observations | Status |
|----|-------------|------------|----------------|-------------------|--------|
| E1 | B | Concurrency model comparison | Ramp 100 to 2,000 connections for V1 and V3 (and V2 if built) | Latency, throughput, CPU, memory, file descriptors, failure point | Not implemented |
| E2 | C | Start-of-exam burst | 2,000 logins over 10 s and 60 s; vary backlog and somaxconn | Setup-time distribution, SYN retransmissions, listen overflows and drops | Not implemented |
| E3 | A | Deadline spike | 2,000 submits within 5 s; with and without TCP_NODELAY; per-save and group-commit flush | Response time distribution, fairness, durability cost | Not implemented |
| E4 | B | TIME_WAIT and port exhaustion | Persistent versus per-request connections at a high connection rate; who closes first | TIME_WAIT counts, connect failures, latency | Not implemented |
| E5 | A | Failures and recovery | 5% of clients disconnect and reconnect; server crash and restart mid-exam; reconnection storm | Lost or duplicated answers (must be zero), recovery time | Not implemented |
| E6 | C | Heterogeneous clients | Campus, broadband and mobile groups running together | Per-group latency, fairness, keep-alive and heartbeat detection times, half-open connections | Not implemented |
| E7 | B | Security hardening (isolated lab only) | SYN flood with and without SYN cookies; slow clients that hold connections open; per-IP and per-session limits | Effect on legitimate clients, effect of each defense, side effects on NAT-ed users | Not implemented |
| E8 | A | TCP tuning | TCP_NODELAY, buffer sizes, optionally congestion control choice | Effect on latency, paper-download time and fairness | Not implemented |

V1 is `server_threaded.py`, V2 is `server_pool.py`, V3 is `server_async.py`.

## Method (brief, section 4.2)

- At least 5 repetitions per configuration, each with a different random seed.
- Report the mean and a 95% confidence interval.
- Record kernel parameters, hardware and Python version with each run.

## Paper size

The paper size is a setting (see [PROTOCOL.md](../docs/PROTOCOL.md), section 1).
Record the value used with each run.

| Experiment | Paper | Why |
|------------|-------|-----|
| E2 | Small, about 20 KB (the default) | E2 measures connection setup and the listen backlog. 2,000 downloads in 10 s need about 33 Mbps with this paper, but about 840 Mbps with the 512 KB one. That could fill the link and hide the backlog effects. |
| E8 | Large, about 512 KB | E8 measures buffer sizes and congestion control. They have little effect on a 20 KB download, because it finishes within a few round trips. |

The other experiments use the default unless their results say otherwise.

Raw output goes to `evidence/raw/`. An experiment that has not been run is
reported as **NOT VERIFIED**.
