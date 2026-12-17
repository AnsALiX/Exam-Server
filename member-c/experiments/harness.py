"""Runs experiments through labnet/ and keeps everything they produce.

Owner: Member C

    python -m experiments.harness E2              # every configuration, 5 seeds
    python -m experiments.harness E2 --quick      # the demo plan: 1 seed, 30 students
    python -m experiments.harness E2 --config backlog128 --seeds 1

Design
------
Runs on the host and drives the lab with "docker compose". One run is one configuration
with one seed, and writes into evidence/<exp>/<config>/<seed>/:

| File | What |
|------|------|
| summary.json | the run in numbers, uncompressed: verdict, zero-loss, latencies, fairness, counters |
| <container>.nstat.json | kernel counters before and after, and the difference |
| <container>.ss_s_{before,after}.txt, <container>.sysctl.txt | ss -s, and the effective kernel settings |
| <container>.states.jsonl | socket states and /proc/net/sockstat every second (sampler.py) |
| server.ss_ti.txt.gz | ss -ti of the exam port every 5 s |
| server.pidstat.txt | CPU, memory and context switches of the server process, every second |
| server.metrics.jsonl.gz, server.log.gz | the server's own metrics and log (the server is stopped after the check) |
| server.pcapN.gz | headers-only capture of the exam port (E2, E3, E5, E8 only), a ring of files (pcap.py) |
| attack.json | E7 only: what the attacker container did, and the isolation check before and after |
| *.events.jsonl.gz, *.cpu.jsonl, *.summary.json, run_summary.json, check.json | the load generators (loadgen/) |

The server's continuous captures (sampler, pidstat, tcpdump) run in the server-probe sidecar,
which shares the server's network and PID namespaces but runs on the lab CPUs, so measuring the
server never spends its CPUs. Each client measures itself. Captures that add nothing over the
counters are off: pcaps run only for E2, E3, E5 and E8 (Experiment.pcap).

The order of a run: start the lab with this configuration (the server gets a new database
and this run's exam times), start the captures, take counters, start one load generator in
every client container, wait, take counters again, stop the captures, run the zero-loss
check, then compress and summarize.

Rules that keep the results honest:
- A run whose load generators were client-bound (loadgen/guard.py) is INVALID. Its folder is
  renamed to <seed>.invalid and the run is repeated once. If it is invalid again, it is kept
  but marked, and analysis/summarize.py leaves it out.
- A finished run (summary.json with status "complete") is never repeated, so a long series
  can be stopped and resumed. A folder without one is the remains of an interrupted run: it is
  removed and run again.
- After each experiment its evidence is measured; above 200 MB there is a warning, because
  the folder is committed.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path

from experiments.configs import EXPERIMENTS, Experiment, RunConfig, plan
from experiments.pcap import strip_payload

REPO = Path(__file__).resolve().parent.parent
LABNET = REPO / "labnet"
EVIDENCE = REPO / "evidence"
WARN_BYTES = 200 * 1024 * 1024
LEAD_S = 25  # from planning a run to its exam start: the lab restarts the server meanwhile
GROUPS = ("lab", "hostel", "mobile")
SERVER_IP = "172.30.1.10"  # the server's campus address (labnet/compose.yaml); E7's only target
# Counters of interest; the full lists are kept in the nstat files.
COUNTERS = (
    "TcpExtListenOverflows",
    "TcpExtListenDrops",
    "TcpExtTCPSynRetrans",
    "TcpExtTCPTimeouts",
    "TcpExtSyncookiesSent",
    "TcpExtSyncookiesRecv",
    "TcpExtSyncookiesFailed",
    "TcpRetransSegs",
    "TcpActiveOpens",
    "TcpPassiveOpens",
    "TcpEstabResets",
)
PCAP_RING = ("-C", "20", "-W", "5")  # 5 files of 20 MB: the last 100 MB of headers


class RunError(Exception):
    pass


# --- Docker -------------------------------------------------------------------------


def compose(*args: str, check: bool = True, **kwargs) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["docker", "compose", *args], cwd=LABNET, capture_output=True, text=True, **kwargs
    )
    if check and result.returncode != 0:
        raise RunError(f"docker compose {' '.join(args[:3])}: {result.stderr.strip()[-500:]}")
    return result


def wait_for_server(timeout_s: float = 30.0) -> None:
    """Block until the restarted server is listening again (its healthcheck in Python)."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        ready = compose("exec", "-T", "server", "sh", "-c",
                        "ss -Hltn 'sport = :9000' | grep -q .", check=False)
        if ready.returncode == 0:
            return
        time.sleep(0.5)
    raise RunError("the server did not start listening again within the timeout")


def in_container(container: tuple[str, int], *command: str, check: bool = True) -> str:
    service, index = container
    return compose("exec", "-T", "--index", str(index), service, *command, check=check).stdout


def containers() -> list[tuple[str, int]]:
    """(service, index) of the server and every client container."""
    found = [("server", 1)]
    for group in GROUPS:
        count = len(compose("ps", "-q", f"{group}-client").stdout.split())
        found += [(f"{group}-client", i) for i in range(1, count + 1)]
    return found


def label(container: tuple[str, int]) -> str:
    service, index = container
    return "server" if service == "server" else f"{service.removesuffix('-client')}-{index}"


def docker_clock_ms() -> int:
    # The clock of the Docker machine, which all containers share; Windows' may differ.
    out = subprocess.run(
        ["docker", "run", "--rm", "--network", "none", "exam-server", "date", "+%s%3N"],
        capture_output=True, text=True, check=True,
    ).stdout
    return int(out.strip())


# --- Captures -----------------------------------------------------------------------


def parse_nstat(text: str) -> dict[str, int]:
    counters = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and not line.startswith("#") and parts[1].isdigit():
            counters[parts[0]] = int(parts[1])
    return counters


def snapshot(where: list, out: Path, when: str) -> dict:
    """Counters and socket summary of every container."""
    taken = {}
    for container in where:
        name = label(container)
        taken[name] = parse_nstat(in_container(container, "nstat", "-saz"))
        (out / f"{name}.ss_s_{when}.txt").write_text(in_container(container, "ss", "-s"))
    return taken


def capture_target(container: tuple[str, int]) -> tuple[str, int]:
    """Where to run the continuous captures for a container. The server's run in the probe
    sidecar (same network and PID namespace, but the lab CPUs), so measuring the server never
    spends its CPUs; every client measures itself."""
    return ("server-probe", 1) if container[0] == "server" else container


def start_captures(where: list, inside: str, part: int, pcap: bool) -> None:
    """Background samplers; part numbers the server's lives when it is restarted.
    pcap: keep a headers-only capture of the server's traffic (only some experiments)."""
    suffix = "" if part == 1 else f".{part}"
    for container in where:
        name = label(container)
        prefix = f"{inside}/{name}{suffix}"
        commands = [f"python -m experiments.sampler {prefix}"]
        if name == "server":
            # In the probe sidecar PID 1 is the shared server process (labnet/net/host.sh
            # execs it); eth0 is the server's interface, shared through network_mode.
            commands.append(f"pidstat -h -u -r -w -p 1 1 > {prefix}.pidstat.txt")
            if pcap:
                commands.append(
                    f"tcpdump -i eth0 -s 128 -U -w {prefix}.pcap {' '.join(PCAP_RING)} tcp port 9000"
                    " 2> /dev/null"
                )
        service, index = capture_target(container)
        for command in commands:
            compose("exec", "-d", "--index", str(index), service, "sh", "-c", command)


def stop_captures(where: list) -> None:
    for container in where:
        for program, signal_name in (("experiments.sampler", "TERM"), ("pidstat", "INT"), ("tcpdump", "INT")):
            in_container(capture_target(container), "pkill", f"-{signal_name}", "-f", program, check=False)
    time.sleep(2)  # tcpdump writes its last packets


# --- One run ------------------------------------------------------------------------


def split(config: RunConfig) -> dict[str, int]:
    lab = config.students * config.shares[0] // 100
    hostel = config.students * config.shares[1] // 100
    return {"lab": lab, "hostel": hostel, "mobile": config.students - lab - hostel}


def lab_environment(config: RunConfig, counts: dict, server_args: list[str]) -> dict:
    env = dict(os.environ)
    for group, count in counts.items():
        # A group without students still has a router, and a link of rate 0 is refused.
        env[f"{group.upper()}_STUDENTS"] = str(max(count, 1))
    env.update({"SERVER": config.server, "SERVER_ARGS": " ".join(server_args)})
    env.update(dict(config.lab_env))
    env["MSYS_NO_PATHCONV"] = "1"
    return env


def launch_loadgens(config, counts, seed, inside, start_ms) -> list[subprocess.Popen]:
    processes, first = [], 1
    sets = [f"time_scale={config.time_scale}", f"seed={seed}", *config.loadgen]
    for group in GROUPS:
        count = counts[group]
        if not count:
            continue
        boxes = len(compose("ps", "-q", f"{group}-client").stdout.split())
        for index in range(1, boxes + 1):
            # The first containers take one more student if they do not divide evenly.
            n = count // boxes + (index <= count % boxes)
            if not n:
                continue
            command = [
                "docker", "compose", "exec", "-T", "--index", str(index), f"{group}-client",
                "python", "-m", "loadgen", "--config", "loadgen/config.example.yaml",
                "--name", f"{group}-{index}", "--group", group,
                "--students", f"{first}-{first + n - 1}",
                "--start-at", f"{start_ms / 1000:.3f}", "--out", inside,
            ]
            for setting in sets:
                command += ["--set", setting]
            processes.append(subprocess.Popen(command, cwd=LABNET, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True))
            first += n
    return processes


def crash_server(at: float, where: list, inside: str, log: list, pcap: bool) -> None:
    """E5: kill the server at a moment of the exam, start it again, capture again."""
    time.sleep(max(0.0, at - time.time()))
    server = [c for c in where if c[0] == "server"]
    try:
        # The restarted container gets a new network namespace, whose counters start at
        # 0, so the counters up to the crash are kept here.
        counters = parse_nstat(in_container(server[0], "nstat", "-saz"))
        log.append({"t": time.time(), "event": "SIGKILL", "server_nstat": counters})
        compose("kill", "-s", "KILL", "server")
        # start, not up: up would recreate the container (new namespace and no exam SERVER_ARGS,
        # which the harness passes only as process env), so the restarted server would exit. start
        # reuses the same container with its original command, so it reopens the same database and
        # keeps serving until the exam end.
        compose("start", "server")
        wait_for_server()
        # The probe shared the dead namespace, so re-bind it to the restarted server before
        # measuring again; otherwise part-2 captures would read nothing. restart keeps the same
        # container, so network_mode=service:server still resolves to it.
        compose("restart", "server-probe")
        log.append({"t": time.time(), "event": "restarted"})
        start_captures(server, inside, part=2, pcap=pcap)
    except RunError as exc:
        log.append({"t": time.time(), "event": "crash action failed", "error": str(exc)})


def isolation_ok() -> bool:
    """True if the attacker still cannot reach outside the lab (probe.py exits 0 when blocked)."""
    result = compose("exec", "-T", "attacker", "python", "labnet/net/probe.py", "internet", check=False)
    return result.returncode == 0


def attack_server(attack, start_at: float, out: Path, log: list) -> None:
    """E7: from the attacker container, run the configured attack against the lab server, and
    check isolation just before and just after. The attacker targets only SERVER_IP, and
    experiments/attack.py refuses any non-lab target; CLAUDE.md allows attacks on the lab only."""
    time.sleep(max(0.0, start_at - time.time()))
    try:
        before_ok = isolation_ok()
        log.append({"t": time.time(), "event": "isolation before attack", "isolated": before_ok})
        if not before_ok:
            # If the attacker can reach outside, something is wrong with the lab: do not attack.
            log.append({"t": time.time(), "event": "attack skipped", "error": "attacker not isolated"})
            return
        command = ["exec", "-T", "attacker", "python", "-m", "experiments.attack",
                   "--target", SERVER_IP, "--mode", attack.mode, "--duration", str(attack.duration_s)]
        if attack.mode == "synflood":
            command += ["--rate-pps", str(attack.rate_pps)]
        else:
            command += ["--connections", str(attack.connections)]
        result = compose(*command, check=False)
        if result.stdout.strip():
            (out / "attack.json").write_text(result.stdout)  # the driver prints its report
        log.append({"t": time.time(), "event": "attack done", "mode": attack.mode,
                    "returncode": result.returncode, "stderr": result.stderr.strip()[-300:]})
        log.append({"t": time.time(), "event": "isolation after attack", "isolated": isolation_ok()})
    except RunError as exc:
        log.append({"t": time.time(), "event": "attack action failed", "error": str(exc)})


def run_once(experiment: str, owner: str, config: RunConfig, seed: int, out: Path, pcap: bool) -> dict:
    out.mkdir(parents=True)
    inside = f"/evidence/{out.relative_to(EVIDENCE).as_posix()}"
    database = f"/data/{experiment}-{config.name}-{seed}-{int(time.time())}.db"
    counts = split(config)
    start_ms = docker_clock_ms() + LEAD_S * 1000
    end_ms = start_ms + int(config.duration_s / config.time_scale * 1000)
    server_args = [
        "--exam.exam-start", str(start_ms), "--exam.exam-end", str(end_ms),
        "--store.path", database, "--metrics.path", f"{inside}/server.metrics.jsonl",
        *config.server_args,
    ]
    up = subprocess.run(
        ["bash", "up.sh", *(["--e8"] if config.e8 else [])],
        cwd=LABNET, env=lab_environment(config, counts, server_args),
        capture_output=True, text=True,
    )
    if up.returncode != 0:
        raise RunError(f"labnet/up.sh failed: {up.stdout[-500:]}{up.stderr[-500:]}")
    shutil.copy(LABNET / ".env", out / "lab.env")
    where = containers()
    if docker_clock_ms() > start_ms - 3000:
        raise RunError("the lab took too long to start; raise LEAD_S")

    for container in where:
        (out / f"{label(container)}.sysctl.txt").write_text(
            in_container(container, "sh", "-c", "sysctl -a 2>/dev/null | grep -E '^net\\.(core|ipv4\\.tcp)'")
        )
    before = snapshot(where, out, "before")
    start_captures(where, inside, part=1, pcap=pcap)
    actions: list = []
    crash = None
    if config.crash_at is not None:
        at = (start_ms + config.crash_at * (end_ms - start_ms)) / 1000
        crash = threading.Thread(target=crash_server, args=(at, where, inside, actions, pcap))
        crash.start()
    attack = None
    if config.attack is not None:
        at = (start_ms + config.attack.start_share * (end_ms - start_ms)) / 1000
        attack = threading.Thread(target=attack_server, args=(config.attack, at, out, actions))
        attack.start()
    loadgens = launch_loadgens(config, counts, seed, inside, start_ms)
    outputs = [process.communicate()[0] for process in loadgens]
    if crash is not None:
        crash.join()
        if any(a["event"] == "crash action failed" for a in actions):
            raise RunError(f"the crash action failed: {actions[-1]['error']}")
    if attack is not None:
        attack.join()
        if any(a["event"] == "attack action failed" for a in actions):
            raise RunError(f"the attack action failed: {actions[-1]['error']}")
    after = snapshot(where, out, "after")
    stop_captures(where)

    killed = next((a["server_nstat"] for a in actions if "server_nstat" in a), None)
    for name in before:
        if name == "server" and killed is not None:
            # Up to the crash, plus everything after the restart.
            diff = {k: killed.get(k, 0) - before[name].get(k, 0) + after[name].get(k, 0)
                    for k in after[name].keys() | killed.keys()}
        else:
            diff = {k: after[name].get(k, 0) - before[name].get(k, 0) for k in after[name]}
        (out / f"{name}.nstat.json").write_text(
            json.dumps({"before": before[name], "after": after[name], "diff": diff}, indent=1)
        )
    (out / "server.log").write_text(compose("logs", "--no-log-prefix", "server").stdout)
    check = compose("exec", "-T", "server", "python", "-m", "loadgen.check", "--db", database, inside, check=False)
    compose("exec", "-T", "server", "python", "-m", "loadgen.report", inside)
    # The proof is check.json; the database itself would fill the volume run after run.
    compose("exec", "-T", "server", "sh", "-c", f"rm -f {database} {database}-wal {database}-shm")
    # Otherwise the server keeps appending metrics to this run's folder until the next run.
    compose("stop", "server")
    failed = [o for p, o in zip(loadgens, outputs) if p.returncode != 0]
    if failed:
        raise RunError(f"{len(failed)} load generator(s) failed: {failed[0][-500:]}")
    (out / "loadgen.txt").write_text("".join(outputs) + check.stdout)
    return summarize_run(experiment, owner, config, seed, out, counts, actions)


# --- Summary of one run --------------------------------------------------------------


def jain(values: list[float]) -> float | None:
    """Jain's fairness index: 1 if all values are equal, 1/n if one gets everything."""
    values = [v for v in values if v is not None]
    if not values or not any(values):
        return None
    return sum(values) ** 2 / (len(values) * sum(v * v for v in values))


def client_numbers(out: Path) -> dict:
    """Per student: requests, errors, timeouts and the mean SAVE latency."""
    from loadgen.report import spread

    students = defaultdict(lambda: {"saves": [], "replies": 0, "errors": 0, "timeouts": 0, "group": None})
    connects, saves, by_group = [], [], defaultdict(list)
    for path in sorted(out.glob("*.events.jsonl")):
        with open(path, encoding="utf-8") as file:
            for line in file:
                event = json.loads(line)
                if "s" not in event:
                    continue
                student = students[event["s"]]
                student["group"] = event["g"]
                if event["e"] == "reply":
                    student["replies"] += 1
                    if event["code"] not in ("ACK", "DUPLICATE_OK"):
                        student["errors"] += 1
                    elif event["request"] == "SAVE":
                        student["saves"].append(event["ms"])
                        saves.append(event["ms"])
                        by_group[event["g"]].append(event["ms"])
                elif event["e"] in ("timeout", "net_error"):
                    student["timeouts"] += 1
                elif event["e"] == "connect" and event["ok"]:
                    connects.append(event["ms"])
    means = {s: sum(v["saves"]) / len(v["saves"]) for s, v in students.items() if v["saves"]}
    groups = defaultdict(list)
    for s, mean in means.items():
        groups[students[s]["group"]].append(mean)
    replies = sum(v["replies"] for v in students.values())
    return {
        "save_ms": spread(saves),
        "save_ms_by_group": {g: spread(v) for g, v in sorted(by_group.items())},
        "setup_ms": spread(connects),
        # Equal waiting is fair. Across groups the round trips differ by design, so the
        # index within each group is the one that shows unfair treatment by the server.
        "jain_save_latency": jain(list(means.values())),
        "jain_save_latency_by_group": {g: jain(v) for g, v in sorted(groups.items())},
        "jain_saves_acked": jain([len(v["saves"]) for v in students.values()]),
        "error_rate": sum(v["errors"] for v in students.values()) / replies if replies else None,
        "timeout_rate": sum(v["timeouts"] for v in students.values()) / replies if replies else None,
    }


def socket_maxima(out: Path) -> dict:
    """Highest count of each TCP state, on the server and on all clients together."""
    result = {}
    for side, pattern in (("server", "server*.states.jsonl"), ("clients", "[lhm]*-*.states.jsonl")):
        peak = defaultdict(int)
        series = defaultdict(lambda: defaultdict(int))  # time -> state -> sum over files
        for path in out.glob(pattern):
            for line in path.read_text().splitlines():
                sample = json.loads(line)
                second = int(sample["t"])
                for state, count in sample["states"].items():
                    series[second][state] += count
        for states in series.values():
            for state, count in states.items():
                peak[state] = max(peak[state], count)
        result[side] = dict(sorted(peak.items()))
    return result


def summarize_run(experiment, owner, config, seed, out, counts, actions) -> dict:
    run = json.loads((out / "run_summary.json").read_text())
    check = json.loads((out / "check.json").read_text())
    counters = {}
    for path in out.glob("*.nstat.json"):
        diff = json.loads(path.read_text())["diff"]
        counters[path.name.removesuffix(".nstat.json")] = {k: diff.get(k, 0) for k in COUNTERS}
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "status", "--porcelain"], cwd=REPO, capture_output=True, text=True).stdout)
    return {
        "experiment": experiment,
        "directed_by": owner,
        "config": config.name,
        "seed": seed,
        "status": "complete",
        "verdict": run["verdict"],
        "zero_loss": check["verdict"],
        "date": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "commit": commit + (" (with uncommitted changes)" if dirty else ""),
        "command": " ".join(sys.argv),
        "settings": {
            "server": config.server,
            "students": counts,
            "time_scale": config.time_scale,
            "compressed": config.time_scale != 1,
            "exam_s": config.duration_s,
            "loadgen": list(config.loadgen),
            "server_args": list(config.server_args),
            "lab_env": dict(config.lab_env),
            "e8": config.e8,
            "crash_at": config.crash_at,
        },
        "actions": [{k: v for k, v in a.items() if k != "server_nstat"} for a in actions],
        "clients": client_numbers(out),
        "latency_ms": run["latency_ms"],
        "totals": run["totals"],
        "cpu_guard": [{"name": p["name"], **p["cpu"]} for p in run["processes"]],
        "counters": counters,
        "socket_states_max": socket_maxima(out),
        "acknowledged": check["acknowledged"],
    }


def compress(out: Path) -> int:
    """Gzip the large raw files; pcaps lose their payload first. Returns bytes after."""
    for path in sorted(out.glob("server*.pcap*")):
        if path.suffix == ".gz":
            continue
        stripped = path.with_name(path.name + ".headers")
        strip_payload(path, stripped)
        path.unlink()
        stripped.rename(path)
    for pattern in ("*.events.jsonl", "*.pcap*", "*.ss_ti.txt", "server.log", "server.metrics.jsonl"):
        for path in sorted(out.glob(pattern)):
            if path.suffix == ".gz":
                continue
            with open(path, "rb") as source, gzip.open(f"{path}.gz", "wb") as target:
                shutil.copyfileobj(source, target)
            path.unlink()
    return sum(p.stat().st_size for p in out.rglob("*") if p.is_file())


def finished(out: Path) -> bool:
    summary = out / "summary.json"
    return summary.exists() and json.loads(summary.read_text()).get("status") == "complete"


def run(experiment: str, owner: str, config: RunConfig, seed: int, pcap: bool) -> dict:
    out = EVIDENCE / experiment / config.name / str(seed)
    if finished(out):
        print(f"  {config.name} seed {seed}: done before, skipped")
        return json.loads((out / "summary.json").read_text())
    for attempt in (1, 2):
        if out.exists():
            shutil.rmtree(out)  # an interrupted run: start it again
        print(f"  {config.name} seed {seed}: running" + (" again" if attempt == 2 else ""), flush=True)
        summary = run_once(experiment, owner, config, seed, out, pcap)
        summary["attempt"] = attempt
        summary["bytes"] = compress(out)
        (out / "summary.json").write_text(json.dumps(summary, indent=2))
        print(f"  {config.name} seed {seed}: {summary['verdict']}, zero-loss {summary['zero_loss']}, "
              f"{summary['bytes'] / 1e6:.1f} MB", flush=True)
        if summary["verdict"] == "VALID" or attempt == 2:
            return summary
        invalid = out.with_name(f"{seed}.invalid")
        if invalid.exists():
            shutil.rmtree(invalid)
        out.rename(invalid)  # kept for the record, but left out of the analysis
    raise AssertionError("unreachable")


def run_experiment(name: str, quick: bool, only: str | None = None, seeds: int | None = None) -> None:
    experiment: Experiment = EXPERIMENTS[name]
    print(f"== {name}: {experiment.title} (directed by Member {experiment.directed_by})", flush=True)
    if experiment.skipped:
        print(f"  SKIPPED: {experiment.skipped}")
        return
    configs, count = plan(experiment, quick)
    for config in configs:
        if only and config.name != only:
            continue
        for seed in range(1, (seeds or count) + 1):
            run(name, experiment.directed_by, config, seed, experiment.pcap)
    folder = EVIDENCE / name
    size = sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())
    print(f"  evidence of {name}: {size / 1e6:.1f} MB")
    if size > WARN_BYTES:
        print(f"  WARNING: {name} has {size / 1e6:.0f} MB of evidence, more than "
              f"{WARN_BYTES / 1e6:.0f} MB; the folder is committed (evidence/README.md)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run experiments through labnet/")
    parser.add_argument("experiments", nargs="+", choices=sorted(EXPERIMENTS))
    parser.add_argument("--quick", action="store_true", help="1 seed, 30 students, compressed")
    parser.add_argument("--config", help="only this configuration")
    parser.add_argument("--seeds", type=int, help="instead of the plan's number")
    args = parser.parse_args(argv)
    try:
        for name in args.experiments:
            run_experiment(name, args.quick, args.config, args.seeds)
    except RunError as exc:
        print(f"run failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
