# Experiments

From section 4.1 of the [assignment brief](../docs/assignment_statement.pdf).

| ID | Directed by | Experiment | Key parameters | Main observations | Status |
|----|-------------|------------|----------------|-------------------|--------|
| E1 | B | Concurrency model comparison | Ramp 100 to 2,000 connections for V1 and V3 (and V2 if built) | Latency, throughput, CPU, memory, file descriptors, failure point | Harness ready; not run |
| E2 | C | Start-of-exam burst | 2,000 logins over 10 s and 60 s; vary backlog and somaxconn | Setup-time distribution, SYN retransmissions, listen overflows and drops | Harness ready; two quick runs (backlog 128 and 4096, 1 seed) |
| E3 | A | Deadline spike | Simultaneous submitters swept {2,5,10,50,200,2000} x flush policy {per_save, group_commit} x TCP_NODELAY {on, off}; 5 s deadline window, uncompressed | Response-time distribution, fairness, durability cost; the per_save/group_commit crossover vs concurrency | Harness ready; not run |
| E4 | B | TIME_WAIT and port exhaustion | Persistent versus per-request connections at a high connection rate; who closes first | TIME_WAIT counts, connect failures, latency | Harness ready; not run |
| E5 | A | Failures and recovery | 5% of clients disconnect and reconnect; server crash and restart mid-exam; reconnection storm | Lost or duplicated answers (must be zero), recovery time | Crash path validated: one quick run, zero-loss PASS, probe rebinds after restart |
| E6 | C | Heterogeneous clients | Campus, broadband and mobile groups running together | Per-group latency, fairness, keep-alive and heartbeat detection times, half-open connections | Harness ready; not run |
| E7 | B | Security hardening (isolated lab only) | SYN flood with and without SYN cookies; slow clients that hold connections open; per-IP and per-session limits | Effect on legitimate clients, effect of each defense, side effects on NAT-ed users | Harness ready; one quick run (slowloris-perip, 1 seed). Attack runs only against the lab (experiments/attack.py) |
| E8 | A | TCP tuning | TCP_NODELAY, buffer sizes, optionally congestion control choice | Effect on latency, paper-download time and fairness | Harness ready; not run |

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

## Running

```bash
python -m experiments.harness E2                       # every configuration, 5 seeds
python -m experiments.harness E2 --quick               # demo plan: 1 seed, 30 students
python -m experiments.harness E2 --config backlog128 --seeds 1
python -m analysis.summarize E2 && python -m analysis.plots E2
```

The configurations are in [configs.py](configs.py); how a run works is in the header of
[harness.py](harness.py) and in [the viva notes](../docs/viva/member-c-harness.md). Each run
writes to `evidence/<exp>/<config>/<seed>/`; the CSV and figures go to `evidence/<exp>/`. An
experiment that has not been run is reported as **NOT VERIFIED**.

## Measurement and attacks

The server's continuous captures (socket sampler, `pidstat`, `tcpdump`) run in the
`server-probe` sidecar, which shares the server's network and PID namespaces but is pinned to
the lab CPUs, so measuring the server never spends its CPUs (`labnet/verify.sh` proves no other
container touches the server's CPUs). Headers-only pcaps are kept only where a trace adds
something: E2, E3, E5 and E8; E1, E4, E6 and E7 rely on `nstat`/`ss` counters.

E7 is the only experiment that attacks the server. It runs [attack.py](attack.py) from the
attacker container against the lab server (172.30.1.10) and nowhere else: the driver refuses any
target outside the lab subnet and refuses to run if the attacker has a route out of the lab. The
harness checks isolation just before and just after each attack (`attack.json`). This follows the
CLAUDE.md security rule: attack tooling targets only the isolated lab.
