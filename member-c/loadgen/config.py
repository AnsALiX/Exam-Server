"""Settings of the load generator, read from YAML (loadgen/config.example.yaml).

Owner: Member C

Design
------
Frozen dataclasses with defaults, one per section of the file, as in server_common.py.
An unknown key is an error and not ignored: a misspelt setting would otherwise leave
its default in place, and an experiment would silently measure something else.

Two kinds of time:
- Exam time is compressed by time_scale: the save and heartbeat intervals, and so the
  exam's steady state. With time_scale 60, a save every 30 s becomes one every 0.5 s.
- Real time is not: the arrival spread and the deadline window, because they define the
  peaks that E2 and E3 study, and the timeouts and backoff of the protocol, because they
  depend on the network and the server, which are not faster.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

import yaml


class ConfigError(Exception):
    """The settings are not usable."""


@dataclass(frozen=True)
class Target:
    host: str = "172.30.1.10"  # the server in labnet/
    port: int = 9000


@dataclass(frozen=True)
class Arrival:
    spread_s: float = 60.0  # real seconds over which the students log in


@dataclass(frozen=True)
class Behaviour:
    # Exam seconds, divided by time_scale.
    save_interval_s: float = 30.0
    save_jitter_s: float = 5.0  # the next save comes after interval +- jitter
    heartbeat_s: float = 15.0  # when nothing else was sent for this long
    answer_min_chars: int = 50
    answer_max_chars: int = 500


@dataclass(frozen=True)
class Connection:
    mode: str = "persistent"  # or per_request: one connection for each request (E4)
    connect_timeout_s: float = 10.0
    reply_timeout_s: float = 10.0  # without any byte of the reply (docs/PROTOCOL.md, 9)
    tcp_nodelay: bool = True  # E3 switches Nagle's algorithm back on
    source_ips: tuple = ()  # addresses to bind to, in turn; empty: the default one


@dataclass(frozen=True)
class Retry:
    # docs/PROTOCOL.md, section 13. Real seconds.
    base_s: float = 2.0
    cap_s: float = 30.0
    final_cap_s: float = 2.0
    final_phase_s: float = 60.0  # the last minute of the exam, and the grace window
    max_attempts: int = 10


@dataclass(frozen=True)
class Disconnect:
    share: float = 0.05  # of the students
    times: int = 1  # for each of them, at random moments of the exam
    mode: str = "reset"  # reset: RST, as a crashed app; abandon: silence, as a lost link


@dataclass(frozen=True)
class Slow:
    share: float = 0.0
    receive_buffer: int = 4096  # bytes, set before connecting
    read_bytes_per_s: int = 2000


@dataclass(frozen=True)
class Deadline:
    submit_share: float = 0.9  # the others leave it to the automatic submission
    window_s: float = 5.0  # real seconds before the end: last SAVE, then SUBMIT
    grace_s: float = 15.0  # how long unacknowledged requests are still resent


@dataclass(frozen=True)
class Guard:
    interval_s: float = 1.0
    busy_share: float = 0.85  # a sample is busy above this share of the CPU
    max_busy_samples: float = 0.10  # more busy samples than this: the run is INVALID


@dataclass(frozen=True)
class Config:
    target: Target = field(default_factory=Target)
    credentials: str = "data/credentials.csv"
    seed: int = 1
    time_scale: float = 1.0  # exam seconds per real second, for the steady state
    arrival: Arrival = field(default_factory=Arrival)
    behaviour: Behaviour = field(default_factory=Behaviour)
    connection: Connection = field(default_factory=Connection)
    retry: Retry = field(default_factory=Retry)
    disconnect: Disconnect = field(default_factory=Disconnect)
    slow: Slow = field(default_factory=Slow)
    deadline: Deadline = field(default_factory=Deadline)
    guard: Guard = field(default_factory=Guard)


def _build(cls: type, values: Any, where: str) -> Any:
    if not isinstance(values, dict):
        raise ConfigError(f"{where or 'the file'} must be a mapping")
    known = {f.name: f for f in fields(cls)}
    unknown = sorted(set(values) - set(known))
    if unknown:
        raise ConfigError(f"unknown setting(s) in {where or 'the file'}: {', '.join(unknown)}")
    built = {}
    for name, value in values.items():
        default = getattr(cls(), name)
        path = f"{where}.{name}" if where else name
        if is_dataclass(default):
            built[name] = _build(type(default), value, path)
        elif isinstance(default, tuple):
            if not isinstance(value, list):
                raise ConfigError(f"{path} must be a list")
            built[name] = tuple(value)
        elif isinstance(default, bool) or not isinstance(default, (int, float)):
            if type(value) is not type(default):
                raise ConfigError(f"{path} must be a {type(default).__name__}")
            built[name] = value
        else:
            # An int is fine where a float is expected, but not the other way round.
            allowed = (int, float) if isinstance(default, float) else (int,)
            if isinstance(value, bool) or not isinstance(value, allowed):
                raise ConfigError(f"{path} must be a {type(default).__name__}")
            built[name] = type(default)(value)
    return cls(**built)


def _check(config: Config) -> None:
    problems = []
    if config.time_scale <= 0:
        problems.append("time_scale must be above 0")
    if config.connection.mode not in ("persistent", "per_request"):
        problems.append("connection.mode must be persistent or per_request")
    if config.disconnect.mode not in ("reset", "abandon"):
        problems.append("disconnect.mode must be reset or abandon")
    for name in ("disconnect.share", "slow.share", "deadline.submit_share"):
        section, key = name.split(".")
        if not 0 <= getattr(getattr(config, section), key) <= 1:
            problems.append(f"{name} must be from 0 to 1")
    behaviour = config.behaviour
    if not 0 <= behaviour.answer_min_chars <= behaviour.answer_max_chars <= 10_000:
        problems.append("answer_min_chars <= answer_max_chars <= 10000 is required")
    if behaviour.save_jitter_s >= behaviour.save_interval_s:
        problems.append("save_jitter_s must be less than save_interval_s")
    if config.retry.max_attempts < 1:
        problems.append("retry.max_attempts must be at least 1")
    if config.slow.read_bytes_per_s < 10:
        problems.append("slow.read_bytes_per_s must be at least 10")
    if problems:
        raise ConfigError("; ".join(problems))


def load(path: Path | None, overrides: list[str] = ()) -> Config:
    """Read the file, then apply overrides such as "connection.mode=per_request"."""
    raw: dict = {}
    if path is not None:
        try:
            raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise ConfigError(f"cannot read {path}: {exc}") from exc
    for override in overrides:
        name, sep, text = override.partition("=")
        if not sep or not name:
            raise ConfigError(f"override {override!r} is not NAME=VALUE")
        *sections, key = name.split(".")
        target = raw
        for section in sections:
            target = target.setdefault(section, {})
            if not isinstance(target, dict):
                raise ConfigError(f"{section} in {override!r} is not a section")
        target[key] = yaml.safe_load(text)
    config = _build(Config, raw, "")
    _check(config)
    return config
