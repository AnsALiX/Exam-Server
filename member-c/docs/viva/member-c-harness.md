# Viva notes: experiments/ and analysis/ (Member C)

Code: [experiments/harness.py](../../experiments/harness.py) (one run, and a series of runs),
[configs.py](../../experiments/configs.py) (the plan of E1 to E8),
[sampler.py](../../experiments/sampler.py) (socket states inside each container),
[pcap.py](../../experiments/pcap.py) (removes the payload from captures),
[analysis/summarize.py](../../analysis/summarize.py) (one CSV per experiment),
[analysis/plots.py](../../analysis/plots.py) (one PNG per figure), [run_all.sh](../../run_all.sh).
Tests: [test_experiments.py](../../tests/test_experiments.py). Results:
[evidence/E2/](../../evidence/E2/).

The code and these notes were generated with Claude Code, as recorded in
[AI_DECLARATION.md](../../AI_DECLARATION.md). Say so if asked. Run it yourself before the viva,
and practise the answers in your own words.

## The idea in one minute

An experiment is a set of configurations (for E2: backlog 128 or 4096, burst over 10 or 60 s).
The harness runs each configuration several times with different random seeds, through the lab and
with the load generator. Around each run it records what the kernel saw: counters, socket states,
settings, and a capture of the packet headers. It keeps everything in one folder per run with a
`summary.json`. `summarize.py` then takes the mean and a 95% confidence interval across seeds, and
`plots.py` draws the figures from that CSV.

## How a run works

```bash
python -m experiments.harness E2 --quick --config backlog128
```

1. Start the lab with this configuration's group sizes and kernel settings (`labnet/up.sh`). The
   server gets a new database and exam times that start 25 s from now.
2. Save the effective settings of every container (`sysctl net.core.*`, `net.ipv4.tcp*`).
3. Take the counters: `nstat -saz` and `ss -s` in every container.
4. Start the captures: `sampler.py` in every container (`ss -tan` state counts and
   `/proc/net/sockstat` every second, `ss -ti` every 5 s). The server's captures — the sampler,
   `pidstat`, and (for E2/E3/E5/E8) `tcpdump -s 128` as a ring of 5 files of 20 MB — run in the
   `server-probe` sidecar, on the lab CPUs. E7 also starts its attack here.
5. Start one load generator per client container and wait for all of them.
6. Take the counters again, stop the captures, save the server log.
7. Zero-loss check against the database, then delete the database and stop the server.
8. Strip the payload from the pcaps, gzip the raw logs, write `summary.json`.

A folder is `evidence/<exp>/<config>/<seed>/`.

## Rules that keep the results honest

- **INVALID runs.** If the load generator was busy for more than 10% of the run (its CPU guard),
  the run measured the client, not the server. The folder is renamed `<seed>.invalid` and the run
  is repeated once. If it is invalid again it is kept, marked, and left out by `summarize.py`
  (the CSV lists it in `left_out`).
- **Resumable.** A run with a `summary.json` of status `complete` is never repeated. A folder
  without one is what an interrupted run left behind: it is deleted and run again.
- **Counters as differences.** `nstat` counts from the start of the network namespace, so the run's
  number is after minus before. In E5 the server container restarts and its counters start again
  at zero, so the harness also reads them just before the kill and adds the two parts.
- **No payload in git.** `-s 128` still keeps some bytes of the message. `pcap.py` cuts each packet
  after its TCP header and keeps the original length, so tcpdump and Wireshark still show sizes,
  sequence numbers, flags and options. No tokens or answers end up in the evidence.
- **Size check.** After each experiment the evidence is measured; above 200 MB there is a warning,
  because the folder is committed.

## Statistics

- **Mean and 95% CI across seeds**: mean ± t(0.975, n−1) · s / √n. With 5 seeds t = 2.776. With
  one seed there is no interval, and the figures say so.
- **Percentiles** p50, p95 and p99 of SAVE latency, nearest rank, over all requests of a run. The
  CSV averages each percentile across seeds.
- **Jain's index** J = (Σx)² / (n · Σx²) over each student's mean SAVE latency. 1 means everyone got
  the same; 1/n means one student got everything. It is computed over all students and within each
  group (lab, hostel, mobile).
- **Error and timeout rates**: error replies and timed-out requests per request sent.
- **Kernel counters**: ListenOverflows, ListenDrops, TCPSynRetrans, TCPTimeouts, SyncookiesSent and
  SyncookiesRecv, for the server and summed over the clients; and the highest TIME_WAIT count.

## Measured in the tiny run (E2 quick, backlog128, 1 seed)

30 students, time scale 60, run on 2026-12-17. VALID, zero-loss PASS (1,397 acknowledged requests:
1,370 SAVEs and 27 SUBMITs, 0 unacknowledged at the end). SAVE p50 13.3 ms, p95 143 ms, p99 158 ms.
Jain within groups: lab 0.998, hostel 1.000, mobile 0.997; over all students 0.411. No listen
overflows or SYN retransmissions; 30 TIME_WAIT sockets on the clients, 0 on the server. The
evidence of the run is 0.7 MB, and 0.8 MB with the CSV and the figures.

## Likely questions

**1. Why several seeds, and why a t-interval instead of ±2 standard deviations?**
One run can be lucky. Seeds change who arrives when and who disconnects. With 5 values the
standard deviation itself is uncertain, so the t-distribution (2.776 instead of 1.96) widens the
interval to account for that.

**2. Jain's index over all students is 0.41. Is the server unfair?**
No. Mobile students have 60 ms delay and 2% loss, the lab has 2 ms, so their latencies differ by
design. Within each group, where the network is the same, J is above 0.99. That is the number that
says whether the server treats equal students equally.

**3. Why measure the counters in the containers and not on the host?**
Each container has its own network namespace with its own counters and sockets. The host (Docker
Desktop's VM) also carries other traffic. The server's namespace shows exactly what the server's
listen queue saw.

**4. What if the load generator is the bottleneck?**
Then the run is INVALID and repeated once. Client CPUs (2, 3) are separate from the server's
(0, 1), so a client limit is not reported as a server limit.

**5. Why strip the payload when you already capture only 128 bytes?**
128 bytes is about 66 bytes of headers (Ethernet, IP, TCP with timestamps) plus about 60 bytes of JSON, which can contain a token
or an answer. Stripping keeps the analysis (sizes, flags, retransmissions) and removes the data.

**6. How do you resume after a crash of the harness?**
Run the same command again. Finished runs are skipped; a half-written folder is deleted and that
run starts again with a fresh lab and database.

**7. Why is the time scale on the figures?**
A compressed run sends 60 times more requests per student per second than a real exam. Its
latencies are for a heavier load than the real one, so a reader must know.

**8. Why stop the server after each run?**
Its metrics file is in the run folder. A server that keeps running keeps appending to it until the
next run, and the evidence would contain time outside the run. (This happened in the first test
run and was fixed.)

## Measurement sidecar and attacks

The server's continuous captures (sampler, `pidstat`, `tcpdump`) run in the `server-probe`
container, which shares the server's network and PID namespaces (so it sees the server's packets
and the server process, PID 1) but is pinned to the lab CPUs. So measuring the server never spends
the server's CPUs. Pcaps are kept only for E2, E3, E5 and E8; the other experiments use counters.

E7 attacks the server from the attacker container, and only the lab server. `experiments/attack.py`
refuses any target outside 172.30.0.0/16 and refuses to run if the attacker has a route out of the
lab; the harness checks isolation just before and after each attack. SYN flood (spoofed lab
sources, hping3) tests SYN cookies off vs on; slowloris (connections held without finishing a
frame) tests the read/idle timeouts and the per-IP limit, which also hits the shared-IP NAT group.

## Known weaknesses

- The full plan (5 seeds, up to 2,000 students) takes a few hours; only quick runs have been done.
- E7's effect on the server depends on the lab host: a SYN flood on Docker Desktop's VM is limited
  by that VM, not a bare-metal NIC, so absolute rates are indicative.
- Quick runs are compressed: 60 times the request rate per student.
- The database is deleted after the check; only `check.json` stays as proof.
- With one seed the CSV has no interval (`ci95` empty).

## Practise before the viva

- Run `python -m experiments.harness E2 --quick --config backlog128` and explain each file in the
  folder.
- Open `server.pcap0.gz` in Wireshark: find the SYN, SYN-ACK and ACK of one student, and show
  that there is no payload.
- Interrupt a series with Ctrl+C, start it again, and explain what is skipped.
- Compute Jain's index by hand for latencies 10, 10, 40 ms (answer: 3600 / (3 · 1800) = 0.67).
