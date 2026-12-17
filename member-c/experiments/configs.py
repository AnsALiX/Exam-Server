"""The experiments E1 to E8: which configurations each one runs.

Owner: Member C maintains this file; each experiment is directed by the member in
OWNERSHIP.md, who decides its configurations.

Design
------
A configuration is everything that varies between runs: the server, its flags and kernel
settings, the lab, and the load generator's settings. Each experiment has a full plan
(experiments/README.md, 5 seeds) and a quick one for the demo (1 seed, few students, a
compressed exam). Both are data, so a reviewer can see what was run without reading the
harness.

E2 and E3 keep time_scale 1 so the burst and the deadline window are real seconds. E1 and E6
would run for minutes per seed at scale 1; they use a small compression (<= 10x) to fit the
time budget, and every figure is labeled with the scale. Quick runs use time_scale 60.

E7 (security hardening) runs only against the lab containers, from the attacker container, with
the hard guard in experiments/attack.py (target must be a 172.30.x address and the attacker must
have no route out). CLAUDE.md: attack tooling may target only the isolated lab network.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Attack:
    """An attack E7 runs from the attacker container during the exam (experiments/attack.py).

    mode: "synflood" (spoofed SYNs to the listen port, tests SYN cookies) or "slowloris"
    (many connections opened and held without finishing a frame, tests the read/idle timeouts
    and the per-IP connection limit)."""

    mode: str
    connections: int = 0  # slowloris: how many to hold open
    rate_pps: int = 0  # synflood: packets per second (0 = hping3's flood mode)
    start_share: float = 0.3  # begin at this share of the exam
    duration_s: float = 30.0  # attack for this long (real seconds)


@dataclass(frozen=True)
class RunConfig:
    name: str
    students: int
    server: str = "server_async"
    shares: tuple = (50, 30, 20)  # percent in the lab, hostel and mobile groups
    duration_s: float = 180.0  # exam seconds
    time_scale: float = 1.0
    loadgen: tuple = ()  # --set NAME=VALUE for the load generator
    server_args: tuple = ()  # extra flags for the server
    lab_env: tuple = ()  # (NAME, VALUE) for labnet/up.sh, e.g. kernel settings
    e8: bool = False  # labnet/up.sh --e8: one student alone on a 2 Mbit/s link
    crash_at: float | None = None  # kill and restart the server at this share of the exam
    attack: Attack | None = None  # E7 only: an attack from the attacker container


@dataclass(frozen=True)
class Experiment:
    title: str
    directed_by: str
    full: tuple = ()
    quick: tuple = ()
    seeds: int = 5
    skipped: str | None = None
    # A headers-only capture is kept only where a packet trace adds something the counters do
    # not: the burst (E2), the deadline spike (E3), the crash and recovery (E5) and the tuning
    # (E8). E1, E4, E6 and E7 rely on nstat and ss counters, so they skip it and stay small.
    pcap: bool = False


# Quick runs: a one-hour exam in 30 s, students arriving within 5 s.
_QUICK = {"students": 30, "duration_s": 1800.0, "time_scale": 60.0}
_QUICK_ARRIVAL = ("arrival.spread_s=5",)


def _quick(name: str, **changes) -> RunConfig:
    values = {**_QUICK, **changes}
    values["loadgen"] = _QUICK_ARRIVAL + tuple(values.get("loadgen", ()))
    return RunConfig(name, **values)


def _no_nagle(on: bool) -> dict:
    flag = "true" if on else "false"
    return {
        "server_args": ("--socket.tcp-nodelay", flag),
        "loadgen": (f"connection.tcp_nodelay={flag}",),
    }


# E3 isolates the flush-policy/concurrency crossover, which is a server-side effect. Admission
# control is not the variable here, and every submitter shares the campus NAT address, so raise
# the per-IP limits out of the way; E7 is where the limits themselves are the experiment.
_E3_OPEN_LIMITS = ("--limits.ip-connections-per-second", "100000", "--limits.ip-max-not-logged-in", "100000")

# The number of students submitting at the same instant. The sweep shows per_save winning at low
# concurrency (one fsync per submit, no wait) and group_commit winning at high concurrency (one
# fsync serves a whole batch), the crossover the store micro-benchmark predicts.
_E3_CONCURRENCY = (2, 5, 10, 50, 200, 2000)


EXPERIMENTS: dict[str, Experiment] = {
    "E1": Experiment(
        "Concurrency model comparison",
        "B",
        full=tuple(
            # Real connection counts from 100 to 2,000. time_scale 10 (<= 10x): the exam runs
            # in a tenth of the time, so the ramp of eight configs fits the budget, while the
            # load per student stays close to real. The figures carry the scale.
            RunConfig(f"{short}-{n}", n, server=server, time_scale=10.0)
            for server, short in (("server_threaded", "v1"), ("server_async", "v3"))
            for n in (100, 500, 1000, 2000)
        ),
        quick=(_quick("v1", server="server_threaded"), _quick("v3")),
    ),
    "E2": Experiment(
        "Start-of-exam burst",
        "C",
        pcap=True,
        full=tuple(
            RunConfig(
                f"spread{spread}-backlog{backlog}",
                2000,
                duration_s=120.0,
                loadgen=(f"arrival.spread_s={spread}",),
                server_args=("--server.backlog", str(backlog)),
                lab_env=(("SOMAXCONN", str(backlog)), ("TCP_MAX_SYN_BACKLOG", str(backlog))),
            )
            for spread in (10, 60)
            for backlog in (128, 4096)
        ),
        quick=tuple(
            _quick(
                f"backlog{backlog}",
                server_args=("--server.backlog", str(backlog)),
                lab_env=(("SOMAXCONN", str(backlog)), ("TCP_MAX_SYN_BACKLOG", str(backlog))),
            )
            for backlog in (128, 4096)
        ),
    ),
    "E3": Experiment(
        "Deadline spike",
        "A",
        pcap=True,
        full=tuple(
            # concurrency x flush policy x TCP_NODELAY. All submitters are in the one low-latency
            # campus group (shares 100/0/0), so the crossover is the server's flush cost, not the
            # network. deadline.window_s = 5 real seconds: the spike stays uncompressed.
            RunConfig(
                f"{'nodelay' if nodelay else 'nagle'}-{policy}-c{conc}",
                conc,
                shares=(100, 0, 0),
                duration_s=45.0,
                loadgen=("arrival.spread_s=15", "deadline.submit_share=1", "deadline.window_s=5")
                + _no_nagle(nodelay)["loadgen"],
                server_args=("--store.policy", policy) + _no_nagle(nodelay)["server_args"] + _E3_OPEN_LIMITS,
            )
            for conc in _E3_CONCURRENCY
            for policy in ("per_save", "group_commit")
            for nodelay in (True, False)
        ),
        quick=tuple(
            # The demo shows the crossover with two concurrencies instead of the full six.
            _quick(
                f"{policy}-c{conc}",
                students=conc,
                shares=(100, 0, 0),
                loadgen=("deadline.submit_share=1",),
                server_args=("--store.policy", policy, *_E3_OPEN_LIMITS),
            )
            for conc in (2, 30)
            for policy in ("per_save", "group_commit")
        ),
    ),
    "E4": Experiment(
        "TIME_WAIT and port exhaustion",
        "B",
        full=tuple(
            RunConfig(mode, 500, loadgen=(f"connection.mode={mode}",))
            for mode in ("persistent", "per_request")
        ),
        quick=tuple(
            _quick(mode, loadgen=(f"connection.mode={mode}",)) for mode in ("persistent", "per_request")
        ),
    ),
    "E5": Experiment(
        "Failures and recovery",
        "A",
        pcap=True,
        full=(
            RunConfig("disconnects", 2000, loadgen=("disconnect.share=0.05", "disconnect.times=3")),
            RunConfig("crash", 2000, loadgen=("disconnect.share=0.05",), crash_at=0.5),
        ),
        quick=(
            _quick("disconnects", loadgen=("disconnect.share=0.2", "disconnect.times=2")),
            _quick("crash", crash_at=0.5),
        ),
    ),
    "E6": Experiment(
        "Heterogeneous clients",
        "C",
        full=(
            RunConfig(
                "mixed",
                2000,
                loadgen=("disconnect.share=0.05", "disconnect.mode=abandon", "slow.share=0.05"),
            ),
        ),
        quick=(_quick("mixed", loadgen=("disconnect.share=0.1", "disconnect.mode=abandon")),),
    ),
    "E7": Experiment(
        # CLAUDE.md security rule: the attack runs only from the attacker container against the
        # lab server (172.30.x). experiments/attack.py refuses any other target. Legitimate
        # students run in all three groups, so the effect on them — the NAT group (lab) included
        # — is measured while the attack is on.
        "Security hardening (isolated lab only)",
        "B",
        full=(
            # SYN flood of spoofed sources: the app never sees the connections, so the kernel's
            # SYN cookies are the defence. Off vs on, same flood.
            RunConfig(
                "synflood-cookies-off", 300, duration_s=120.0,
                lab_env=(("TCP_SYNCOOKIES", "0"),),
                attack=Attack("synflood", start_share=0.3, duration_s=30.0),
            ),
            RunConfig(
                "synflood-cookies-on", 300, duration_s=120.0,
                lab_env=(("TCP_SYNCOOKIES", "1"),),
                attack=Attack("synflood", start_share=0.3, duration_s=30.0),
            ),
            # Slow clients that open connections and never finish a frame. A strict per-IP limit
            # stops them but also hits the NAT group, which shares one address; the per-session
            # limits leave per-IP generous and lean on the read/idle timeouts instead.
            RunConfig(
                "slowloris-perip", 300, duration_s=120.0,
                server_args=("--limits.ip-max-not-logged-in", "50",
                             "--limits.ip-connections-per-second", "20"),
                attack=Attack("slowloris", connections=400, start_share=0.3, duration_s=40.0),
            ),
            RunConfig(
                "slowloris-persession", 300, duration_s=120.0,
                server_args=("--limits.ip-max-not-logged-in", "1000",
                             "--limits.token-requests-per-second", "5",
                             "--limits.token-burst", "20"),
                attack=Attack("slowloris", connections=400, start_share=0.3, duration_s=40.0),
            ),
        ),
        quick=(
            _quick(
                "synflood-cookies-on", students=30, duration_s=1800.0,
                lab_env=(("TCP_SYNCOOKIES", "1"),),
                attack=Attack("synflood", start_share=0.3, duration_s=8.0),
            ),
            _quick(
                "slowloris-perip", students=30, duration_s=1800.0,
                server_args=("--limits.ip-max-not-logged-in", "20"),
                attack=Attack("slowloris", connections=100, start_share=0.3, duration_s=8.0),
            ),
        ),
    ),
    "E8": Experiment(
        "TCP tuning",
        "A",
        pcap=True,
        full=tuple(
            RunConfig(
                f"sndbuf-{buffer or 'default'}",
                1,
                shares=(0, 0, 100),
                e8=True,
                duration_s=300.0,
                server_args=("--exam.paper-path", "data/paper_large.json")
                + (("--socket.send-buffer", str(buffer)) if buffer else ()),
            )
            for buffer in (None, 16384, 262144)
        ),
        quick=tuple(
            _quick(
                f"sndbuf-{buffer or 'default'}",
                students=1,
                shares=(0, 0, 100),
                e8=True,
                server_args=("--exam.paper-path", "data/paper_large.json")
                + (("--socket.send-buffer", str(buffer)) if buffer else ()),
            )
            for buffer in (None, 16384)
        ),
    ),
}


def plan(experiment: Experiment, quick: bool) -> tuple[tuple[RunConfig, ...], int]:
    """The configurations and the number of seeds to run."""
    return (experiment.quick, 1) if quick else (experiment.full, experiment.seeds)
