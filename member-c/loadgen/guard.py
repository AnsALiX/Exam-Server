"""CPU guard: proves that a run measured the server and not the load generator.

Owner: Member C

Design
------
Every second the guard records two shares of CPU time:

- process: how much of one core this process used. A process runs one event loop, so one
  core is all it can use, whatever the number of CPUs.
- cpuset: how busy the CPUs that this process may run on were, counted for all programs.
  In labnet/ the routers and the other load generators share them.

A sample is busy if either share is above busy_share (85%). Then requests wait for the
load generator, and the latencies it records include that wait. If more than
max_busy_samples (10%) of the samples are busy, the run is INVALID (client-bound), so a
client limit is never reported as a limit of the server.

Only samples taken while students are active count (extra()["open"] > 0). Idle seconds,
before the first arrival and after the last student, would otherwise dilute the 10%.

It also records how late the event loop wakes up (lag): the waiting time that every
measurement of this process includes.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Callable


def allowed_cpus() -> list[int]:
    try:
        return sorted(os.sched_getaffinity(0))
    except AttributeError:  # not Linux
        return list(range(os.cpu_count() or 1))


def read_cpu_times(cpus: list[int], stat: Path = Path("/proc/stat")) -> tuple[int, int] | None:
    """(busy, total) clock ticks of the given CPUs since boot; None without /proc."""
    try:
        lines = stat.read_text().splitlines()
    except OSError:
        return None
    wanted = {f"cpu{cpu}" for cpu in cpus}
    busy = total = 0
    for line in lines:
        name, *values = line.split()
        if name in wanted:
            ticks = [int(value) for value in values[:8]]  # up to steal; guest is inside user
            idle = ticks[3] + ticks[4]  # idle and iowait
            busy += sum(ticks) - idle
            total += sum(ticks)
    return busy, total


class CpuGuard:
    def __init__(
        self,
        path: Path,
        interval_s: float,
        busy_share: float,
        extra: Callable[[], dict] = dict,
    ) -> None:
        self.cpus = allowed_cpus()
        self._path = path
        self._interval = interval_s
        self._busy_share = busy_share
        self._extra = extra
        self.samples = 0
        self.busy = 0
        self.highest = {"process": 0.0, "cpuset": 0.0, "lag_ms": 0.0}

    async def run(self) -> None:
        """Sample until cancelled."""
        with open(self._path, "w", encoding="utf-8") as file:
            wall, process, cpu = time.monotonic(), time.process_time(), read_cpu_times(self.cpus)
            while True:
                planned = time.monotonic() + self._interval
                await asyncio.sleep(self._interval)
                now, process_now = time.monotonic(), time.process_time()
                cpu_now = read_cpu_times(self.cpus)
                extra = self._extra()
                sample = self._sample(
                    now - wall, process_now - process, cpu, cpu_now, extra.get("open", 1) > 0
                )
                sample["lag_ms"] = round((now - planned) * 1000, 1)
                self.highest["lag_ms"] = max(self.highest["lag_ms"], sample["lag_ms"])
                file.write(json.dumps({**sample, **extra}) + "\n")
                file.flush()
                wall, process, cpu = now, process_now, cpu_now

    def _sample(
        self,
        seconds: float,
        used: float,
        cpu: tuple | None,
        cpu_now: tuple | None,
        counted: bool = True,
    ) -> dict:
        process_share = used / seconds
        cpuset_share = None
        if cpu is not None and cpu_now is not None and cpu_now[1] > cpu[1]:
            cpuset_share = (cpu_now[0] - cpu[0]) / (cpu_now[1] - cpu[1])
        busy = process_share > self._busy_share or (
            cpuset_share is not None and cpuset_share > self._busy_share
        )
        if counted:
            self.samples += 1
            self.busy += busy
        self.highest["process"] = max(self.highest["process"], process_share)
        if cpuset_share is not None:
            self.highest["cpuset"] = max(self.highest["cpuset"], cpuset_share)
        return {
            "t": round(time.time(), 3),
            "process": round(process_share, 3),
            "cpuset": None if cpuset_share is None else round(cpuset_share, 3),
            "busy": busy,
            "counted": counted,
        }

    def result(self, max_busy_samples: float) -> dict:
        share = self.busy / self.samples if self.samples else 0.0
        return {
            "cpus": self.cpus,
            "samples": self.samples,
            "busy_samples": self.busy,
            "busy_share": round(share, 3),
            "highest": {key: round(value, 3) for key, value in self.highest.items()},
            # Without samples there is no evidence that the client had CPU to spare.
            "valid": self.samples > 0 and share <= max_busy_samples,
        }
