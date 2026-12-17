"""Runs one load generator process: a range of students against one server.

Owner: Member C

    python -m loadgen --config loadgen/config.example.yaml --name lab-1 --group lab \\
        --students 1-25 --start-at 1767258000.0 --out /results/run1

Design
------
One process, one event loop, one coroutine per student. To spread the load, start
several processes, each with its own range of students; loadgen/lab_run.sh does this
in every client container of labnet/. Each process writes three files into --out:

- NAME.events.jsonl: what every student did and measured (see student.py)
- NAME.cpu.jsonl: one sample per second from the CPU guard (see guard.py)
- NAME.summary.json: counters, the guard's result and the verdict VALID or INVALID

--students counts lines of the credentials file, from 1, so processes never share a
student. A student who logged in twice would revoke its own first session.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import random
import sys
import time
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from loadgen.config import Config, ConfigError, load
from loadgen.guard import CpuGuard
from loadgen.student import EventLog, Roles, Student


def read_students(path: Path, spec: str) -> list[tuple[str, str]]:
    first, _, last = spec.partition("-")
    first, last = int(first), int(last or first)
    with open(path, newline="", encoding="utf-8") as file:
        rows = list(csv.DictReader(file))
    if not 1 <= first <= last <= len(rows):
        raise ConfigError(f"--students {spec}: the file has {len(rows)} students")
    return [(row["student_id"], row["password"]) for row in rows[first - 1 : last]]


def draw_roles(config: Config, student_id: str, index: int, source_ips: tuple) -> Roles:
    # Seeded by the student, so the roles do not depend on how students are split.
    rng = random.Random(f"{config.seed}:{student_id}:roles")
    return Roles(
        slow=rng.random() < config.slow.share,
        disconnects=config.disconnect.times if rng.random() < config.disconnect.share else 0,
        submits=rng.random() < config.deadline.submit_share,
        source_ip=source_ips[index % len(source_ips)] if source_ips else None,
    )


async def run(config: Config, args: argparse.Namespace, out: Path) -> dict:
    stats: Counter = Counter()
    source_ips = tuple(args.source_ips.split(",")) if args.source_ips else config.connection.source_ips
    students = []
    spread = random.Random(f"{config.seed}:{args.name}:arrival")
    for index, (student_id, password) in enumerate(
        read_students(Path(config.credentials), args.students)
    ):
        start = args.start_at + spread.uniform(0, config.arrival.spread_s)
        roles = draw_roles(config, student_id, index, source_ips)
        students.append((student_id, password, roles, start))

    active = Counter()

    def extra() -> dict:
        return {"open": active["open"], "done": active["done"]}

    with open(out / f"{args.name}.events.jsonl", "w", encoding="utf-8", buffering=1 << 20) as file:
        log = EventLog(file)
        guard = CpuGuard(
            out / f"{args.name}.cpu.jsonl", config.guard.interval_s, config.guard.busy_share, extra
        )
        guard_task = asyncio.create_task(guard.run())

        async def one(student: Student) -> None:
            await asyncio.sleep(max(0.0, student.start_at - time.time()))
            active["open"] += 1
            await student.run()
            active["open"] -= 1
            active["done"] += 1

        started = time.time()
        await asyncio.gather(
            *(
                one(Student(sid, pw, args.group, config, roles, start, log, stats))
                for sid, pw, roles, start in students
            )
        )
        guard_task.cancel()
        # Waits until it has stopped; its CancelledError is the expected result.
        await asyncio.gather(guard_task, return_exceptions=True)

    result = guard.result(config.guard.max_busy_samples)
    return {
        "name": args.name,
        "group": args.group,
        "students": len(students),
        "roles": {
            "slow": sum(r.slow for *_, r, _ in students),
            "disconnecting": sum(bool(r.disconnects) for *_, r, _ in students),
            "submitting": sum(r.submits for *_, r, _ in students),
        },
        "started": started,
        "ended": time.time(),
        "stats": dict(sorted(stats.items())),
        "guard": result,
        "verdict": (
            "VALID" if result["valid"]
            else "INVALID (client-bound)" if result["samples"] else "INVALID (no CPU samples)"
        ),
        "config": asdict(config),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Simulated exam students")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--set", action="append", default=[], metavar="NAME=VALUE",
                        help="override a setting, e.g. connection.mode=per_request")
    parser.add_argument("--name", default="loadgen")
    parser.add_argument("--group", default="lab")
    parser.add_argument("--students", required=True, help="lines of the credentials file, e.g. 1-25")
    parser.add_argument("--start-at", type=float, default=None,
                        help="wall clock time of the first arrival (default: now)")
    parser.add_argument("--source-ips", help="comma-separated addresses to bind to")
    parser.add_argument("--out", type=Path, default=Path("results"))
    args = parser.parse_args(argv)
    try:
        config = load(args.config, args.set)
        if args.start_at is None:
            args.start_at = time.time()
        args.out.mkdir(parents=True, exist_ok=True)
        import resource  # only on Linux and macOS, where the load generator runs

        # Each student needs a file descriptor; raise the soft limit as far as allowed.
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
        summary = asyncio.run(run(config, args, args.out))
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    (args.out / f"{args.name}.summary.json").write_text(json.dumps(summary, indent=2))
    stats = summary["stats"]
    print(
        f"{args.name}: {summary['students']} students, {stats.get('saves_acked', 0)} saves and "
        f"{stats.get('submits_acked', 0)} submits acknowledged, "
        f"{stats.get('reconnects', 0)} reconnects, {stats.get('lost', 0)} lost; "
        f"CPU busy in {summary['guard']['busy_samples']} of {summary['guard']['samples']} "
        f"samples: {summary['verdict']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
