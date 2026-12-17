# labnet: isolated Docker lab

Owner: Member C. Status: **runs and is verified** (`verify.sh`, output in
[evidence/raw/labnet/](../evidence/raw/labnet/)). The clients wait until
[loadgen/lab_run.sh](../loadgen/lab_run.sh) starts load generators in them; their logs go to
`evidence/` (mounted as `/evidence`).

```bash
bash labnet/up.sh        # builds the image, creates test data, starts everything
bash labnet/up.sh --e8   # the same, but one student alone on a 2 Mbit/s mobile link
bash labnet/verify.sh    # measures the links and proves isolation, about 3 minutes
bash labnet/down.sh      # stops; the answers stay in the volume exam-lab_exam-data
```

Run them in Git Bash or on Linux. Commands inside the lab use `docker compose exec`, from this
folder:

```bash
docker compose exec mobile-client python tools/smoke_client.py --host 172.30.1.10
docker compose exec server ss -ti        # RTT, cwnd and retransmissions of each connection
```

## Plan

```
 lab-client x2 --+                                             +-- server 172.30.1.10
 172.30.10.128+  +-- nat-router  (2 x 100 Mbit/s, 2 ms, NAT) --+
                                                               |
 hostel-client --+-- hostel-router (10 Mbit/s, 15 ms, 0.1%) ---+   campus 172.30.1.0/24
 172.30.20.128+                                                |
                                                               |
 mobile-client --+-- mobile-router (2 Mbit/s, 60+-20 ms, 2%) --+
 172.30.30.128+                                                |
                                                               +-- attacker 172.30.1.66
```

Every client network has its own router. The routers shape both directions, so a value holds
for each direction: a round trip has twice the delay, and almost twice the loss (2% each way is
3.96% for a ping). This follows the brief's table, which gives one-way delays.

| Container | What it does |
|-----------|--------------|
| `server` | Runs `$SERVER` (default `server_async`) with `config/server.example.yaml`. The database is on the named volume `exam-data`. |
| `nat-router` | All lab clients leave with its address 172.30.1.2, as behind a campus NAT. Nobody outside can open a connection to them. |
| `hostel-router`, `mobile-router` | Forward without NAT: each client keeps its own address. |
| `*-client` | Sources of load. Several with `LAB_CLIENTS=3` and so on. |
| `attacker` | For E7. Connected to the campus directly, without a slow link. Only raw sockets (`NET_RAW`); it cannot change its routes. |

## Settings

Environment variables for `up.sh`, for example `TCP_SYNCOOKIES=0 bash labnet/up.sh`.

| Variable | Default | Meaning |
|----------|---------|---------|
| `SERVER` | `server_async` | Python module of the server |
| `SERVER_ARGS` | empty | Extra flags, such as `--server.backlog 128` |
| `SOMAXCONN`, `TCP_MAX_SYN_BACKLOG`, `TCP_SYNCOOKIES` | 4096, 4096, 1 | Kernel settings of the server (E2, E7) |
| `SERVER_CPUS`, `LAB_CPUS` | 0,1 and 2,3 | CPUs of the server, and of all other containers |
| `LAB_CLIENTS`, `HOSTEL_CLIENTS`, `MOBILE_CLIENTS` | 2, 1, 1 | Number of client containers |
| `LAB_STUDENTS`, `HOSTEL_STUDENTS`, `MOBILE_STUDENTS` | the number of client containers | Students of the group, to compute the rate |
| `LAB_STUDENT_RATE`, `HOSTEL_STUDENT_RATE`, `MOBILE_STUDENT_RATE` | 100, 10, 2 | Mbit/s for one student, from the brief |
| `LAB_RATE`, `HOSTEL_RATE`, `MOBILE_RATE` | computed | Rate of the group's link. Set it only to override the computation. |
| `LAB_DELAY`, `LAB_LOSS`, `LAB_LIMIT` | 2ms, 0%, 1000 | Lab link |
| `HOSTEL_DELAY`, ... | 15ms, 0.1%, 500 | Hostel link |
| `MOBILE_DELAY`, ... | "60ms 20ms", 2%, 300 | Mobile link; the second delay is the jitter |

`*_LIMIT` is the queue of the link in packets, including those that are only being delayed.
`up.sh` writes the effective values to `labnet/.env` (ignored by git). Compose reads that
file for every command, so later `docker compose exec` and `verify.sh` see the same lab. Keep a
copy of `.env` with the results of an experiment.

## Rates: one link per group

All students of a group share one link, whose rate is the rate of one student times the
number of students:

```bash
MOBILE_STUDENTS=400 bash labnet/up.sh    # mobile link: 400 x 2 Mbit/s = 800 Mbit/s
```

Delay, jitter and loss apply to every packet, so they are the same for each student whatever
the size of the group.

**Not modelled: a rate limit for each student.** On a shared link, one student may use more
than 2 Mbit/s while the others are quiet, and a busy student slows down the others. In real
life each phone has its own radio link. For latency and small requests this makes little
difference. For downloads it does: a paper can come faster than on a real phone. Experiments
that measure downloads must use the E8 mode.

**E8 mode:** `bash labnet/up.sh --e8` starts one mobile client and gives it a link of exactly
2 Mbit/s, as one real student has. The other groups stay as they are.

## CPUs

The server runs on its own CPUs (`SERVER_CPUS`, default 0 and 1). All other containers share the
rest (`LAB_CPUS`, default 2 and 3). Without this, load generators and routers would take CPU time
from the server, and its results would depend on the load of the clients. `verify.sh` logs the
CPUs that each container really may use, and fails if another container shares the server's.
On a machine with fewer than four CPUs, set both variables, for example `SERVER_CPUS=0
LAB_CPUS=1`.

## Docker Desktop: what did not work, and the workaround

1. **Routing across internal bridge networks.** Docker adds this rule to every internal bridge
   network: `DOCKER-INTERNAL ! -d <its subnet> -i <its bridge> -j DROP`. Linux applies it
   also to traffic inside the bridge, so the router never received a packet for the server.
   [verify_20261217T043306Z.txt](../evidence/raw/labnet/verify_20261217T043306Z.txt) shows this
   failure, and the counters of that rule rose. Changing Docker's rules would weaken the
   isolation, so we did not do that. **Workaround:** the networks use the `macvlan` driver.
   An internal macvlan network hangs on a dummy interface. It has no bridge, no way out, and
   no address of the Docker host.
2. **Offload.** macvlan interfaces refuse `ethtool -K eth0 gso off`. Without it, TCP passes
   pieces of 64 KB, and netem would lose whole pieces at once. **Workaround:**
   `ip link set eth0 gso_max_segs 1` in every container. A test showed TCP packets of 65,160
   bytes without it and 1,448 bytes with it.

## Safety

Attack tooling (SYN flood, slowloris) may only target containers on this network, never a real
host or IP (CLAUDE.md).

- Every network is `internal: true`, no port is published, nothing uses `network_mode: host`.
  [tests/test_labnet.py](../tests/test_labnet.py) checks the compose file.
- `verify.sh` proves that no container reaches the internet or the Docker host: by IP, by DNS
  and by ping. It also forces a default route into the attacker through each possible exit,
  and checks that nothing is reachable. A control container outside the lab must reach the
  internet, or the check counts as NOT VERIFIED.
- Before any attack: run `verify.sh` and keep its output. The attack tools in E7 must still
  refuse targets outside 172.30.0.0/16.

Note for E7: the server has routes only to the lab's networks. A SYN flood with random spoofed
source addresses would be dropped by its kernel before it fills the SYN queue. Use source
addresses inside the lab instead.
