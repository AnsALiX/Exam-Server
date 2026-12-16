"""What all servers need besides the exam rules: settings, sockets and logs.

Owner: Member A (shared: server_threaded.py and server_pool.py should use it too)
Specification: docs/PROTOCOL.md, sections 1, 11 and 12.

Design
------
E1 compares the servers, so nothing but their concurrency model may differ. They
therefore read the same config file, set the same socket options with the same code,
and write the same log format.

Settings: each section of the YAML file is one dataclass below. Every setting also
gets a command line flag (--limits.max-connections 100), made from the same dataclass,
so file and flags cannot drift apart. Unknown names and wrong types stop the server at
startup: a misspelled setting that is silently ignored would spoil an experiment.

Why we set up the listening socket ourselves: experiments vary the backlog, the buffer
sizes and the keep-alive times. Linux may change a value we ask for (it doubles buffer
sizes and cuts off large ones), so the real values are read back and logged.

Logs: one JSON object per line. Formatting happens in the caller, but writing happens in
a thread of its own: a slow terminal or a full pipe must never stop an event loop.
"""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import queue
import socket
import sys
import time
import types
import typing
from dataclasses import MISSING, dataclass, field, fields
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

import protocol as p
from limits import LimitsConfig, TimeoutPolicy
from session import ExamConfig
from store import DEFAULT_MAX_BATCH, DEFAULT_MAX_WAIT_MS, DEFAULT_PATH, GROUP_COMMIT

log = logging.getLogger(__name__)


# --- Settings -----------------------------------------------------------------


@dataclass(frozen=True)
class ServerSection:
    """The server process."""

    host: str = "0.0.0.0"
    port: int = 9000  # 0 picks a free port, which is logged
    # Connections that completed the handshake and wait for accept(). The kernel
    # silently cuts this off at net.core.somaxconn.
    backlog: int = 1024
    # Reading from a client stops while more than this is waiting to be sent to it.
    read_pause_bytes: int = 65_536
    # The client should close after the ACK for SUBMIT. If not, the server does.
    after_submit_s: float = 5
    # How long a shutdown waits for requests in progress.
    shutdown_s: float = 10
    # Only for server_threaded.py: the stack of each connection's thread.
    thread_stack_bytes: int = 524_288
    log_level: str = "INFO"


@dataclass(frozen=True)
class SocketSection:
    """TCP options of every connection. None leaves the kernel's default."""

    tcp_nodelay: bool = True
    keepalive: bool = True
    keepalive_idle_s: int = 60
    keepalive_interval_s: int = 10
    keepalive_probes: int = 3
    # Setting a size switches off the kernel's automatic tuning for that buffer.
    send_buffer: int | None = None
    receive_buffer: int | None = None
    tcp_user_timeout_ms: int | None = None


@dataclass(frozen=True)
class StoreSection:
    """The arguments of store.AnswerStore."""

    path: str = DEFAULT_PATH
    policy: str = GROUP_COMMIT
    max_batch: int = DEFAULT_MAX_BATCH
    max_wait_ms: float = DEFAULT_MAX_WAIT_MS


@dataclass(frozen=True)
class MetricsSection:
    """The arguments of metrics.Sampler."""

    path: str = "/data/metrics.jsonl"
    interval_s: float = 1.0


@dataclass(frozen=True)
class ServerConfig:
    """All settings. The names of the fields are the sections of the file."""

    exam: ExamConfig  # first, because exam_start and exam_end have no default
    server: ServerSection = field(default_factory=ServerSection)
    socket: SocketSection = field(default_factory=SocketSection)
    store: StoreSection = field(default_factory=StoreSection)
    limits: LimitsConfig = field(default_factory=LimitsConfig)
    timeouts: TimeoutPolicy = field(default_factory=TimeoutPolicy)
    metrics: MetricsSection = field(default_factory=MetricsSection)


_SECTIONS: dict[str, type] = typing.get_type_hints(ServerConfig)
_TIMES = ("exam_start", "exam_end")


class ConfigError(Exception):
    """The settings are not usable. The server must not start."""


def _to_milliseconds(name: str, value: Any) -> int:
    """Accept milliseconds since 1970, or a date and time with a time zone."""
    if type(value) is int:
        return value
    try:
        # YAML has already turned an unquoted time into a datetime.
        moment = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name}: not a time: {value!r}") from exc
    if moment.tzinfo is None:
        # Guessing the zone could end the exam hours too early.
        raise ConfigError(f"{name}: needs a time zone, for example +05:00")
    return round(moment.timestamp() * 1000)


def _check_type(name: str, value: Any, hint: Any) -> Any:
    allowed = typing.get_args(hint) if isinstance(hint, types.UnionType) else (hint,)
    if float in allowed and type(value) is int:
        return float(value)
    # type() and not isinstance(): true would otherwise pass as the number 1.
    if type(value) not in allowed:
        names = ["null" if kind is types.NoneType else kind.__name__ for kind in allowed]
        raise ConfigError(f"{name}: expected {' or '.join(names)}, got {value!r}")
    return value


def build_config(data: dict[str, Any]) -> ServerConfig:
    """Turn {"section": {"name": value}} into a checked ServerConfig."""
    if unknown := data.keys() - _SECTIONS.keys():
        raise ConfigError(f"unknown sections: {sorted(unknown)}")
    sections = {}
    for section, cls in _SECTIONS.items():
        values = data.get(section) or {}
        if not isinstance(values, dict):
            raise ConfigError(f"{section}: expected settings, got {values!r}")
        hints = typing.get_type_hints(cls)
        if unknown := values.keys() - hints.keys():
            raise ConfigError(f"{section}: unknown settings {sorted(unknown)}")
        missing = [f.name for f in fields(cls) if f.default is MISSING and f.name not in values]
        if missing:
            raise ConfigError(f"{section}: missing settings {missing}")
        checked = {}
        for key, value in values.items():
            name = f"{section}.{key}"
            if key in _TIMES:
                checked[key] = _to_milliseconds(name, value)
            else:
                checked[key] = _check_type(name, value, hints[key])
        try:
            sections[section] = cls(**checked)
        except ValueError as exc:
            raise ConfigError(f"{section}: {exc}") from exc
    return ServerConfig(**sections)


def load_config(description: str, args: list[str] | None = None) -> ServerConfig:
    """Read the file given by --config, then apply the other flags on top."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--config", type=Path, help="YAML file with the settings")
    for section, cls in _SECTIONS.items():
        group = parser.add_argument_group(section)
        for setting in fields(cls):
            group.add_argument(
                f"--{section}.{setting.name.replace('_', '-')}",
                dest=f"{section}.{setting.name}",
                metavar="VALUE",
                default=argparse.SUPPRESS,  # so only flags that were given appear
            )
    flags = vars(parser.parse_args(args))
    path = flags.pop("config")
    try:
        data = {} if path is None else yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        # Read like values in the file, so that types work the same way.
        values = {name: yaml.safe_load(text) for name, text in flags.items()}
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read the settings: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("the config file must consist of sections")
    for name, value in values.items():
        section, key = name.split(".")
        if not isinstance(data.get(section) or {}, dict):
            break  # build_config() reports it
        data[section] = {**(data.get(section) or {}), key: value}
    return build_config(data)


# --- Sockets ------------------------------------------------------------------


def _options(config: SocketSection) -> dict[str, tuple[int, int, int | None]]:
    """Return name -> (level, option, wanted value or None)."""
    wanted = {
        "TCP_NODELAY": (socket.IPPROTO_TCP, int(config.tcp_nodelay)),
        "SO_KEEPALIVE": (socket.SOL_SOCKET, int(config.keepalive)),
        "TCP_KEEPIDLE": (socket.IPPROTO_TCP, config.keepalive_idle_s),
        "TCP_KEEPINTVL": (socket.IPPROTO_TCP, config.keepalive_interval_s),
        "TCP_KEEPCNT": (socket.IPPROTO_TCP, config.keepalive_probes),
        "SO_SNDBUF": (socket.SOL_SOCKET, config.send_buffer),
        "SO_RCVBUF": (socket.SOL_SOCKET, config.receive_buffer),
        "TCP_USER_TIMEOUT": (socket.IPPROTO_TCP, config.tcp_user_timeout_ms),
    }
    # Not every system has every option. The servers run on Linux, which has all.
    return {
        name: (level, getattr(socket, name), value)
        for name, (level, value) in wanted.items()
        if hasattr(socket, name)
    }


def set_socket_options(sock: socket.socket, config: SocketSection) -> None:
    """Apply the settings to a listening or accepted socket."""
    for level, option, value in _options(config).values():
        if value is not None:
            sock.setsockopt(level, option, value)


def read_socket_options(sock: socket.socket, config: SocketSection) -> dict[str, int]:
    """Return what the kernel really uses."""
    return {
        name: sock.getsockopt(level, option)
        for name, (level, option, _) in _options(config).items()
    }


def create_listener(server: ServerSection, options: SocketSection) -> socket.socket:
    """Return a bound and listening socket, and log its effective settings."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        # Without it, a restarted server cannot bind while old connections are still
        # in TIME_WAIT, which lasts 60 s.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # Accepted sockets inherit these. The receive buffer must be set here: the
        # window scale is fixed in the handshake, which is over before accept().
        set_socket_options(sock, options)
        sock.bind((server.host, server.port))
        sock.listen(server.backlog)
    except OSError:
        sock.close()
        raise
    somaxconn = _read_int("/proc/sys/net/core/somaxconn")
    log.info(
        "listening",
        extra={
            "data": {
                "host": server.host,
                "port": sock.getsockname()[1],
                "backlog": server.backlog,
                "somaxconn": somaxconn,
                "effective_backlog": min(server.backlog, somaxconn or server.backlog),
                "socket_options": read_socket_options(sock, options),
            }
        },
    )
    return sock


def _read_int(path: str) -> int | None:
    try:
        return int(Path(path).read_text())
    except FileNotFoundError:  # not Linux
        return None


# --- Replies ------------------------------------------------------------------


def reply_code(reply: p.Message) -> str:
    """Return the name under which metrics.py counts a reply."""
    return reply.get("code", p.ACK)


def is_late(message: p.Message, reply: p.Message, arrived_at: int, exam: ExamConfig) -> bool:
    """Was this a SAVE or SUBMIT that was acknowledged in the grace window?"""
    return (
        message["type"] in (p.SAVE, p.SUBMIT)
        and reply["type"] == p.ACK
        and arrived_at >= exam.exam_end
    )


# --- Logs ---------------------------------------------------------------------


class JsonFormatter(logging.Formatter):
    """One JSON object per line. More fields come from extra={"data": {...}}."""

    def format(self, record: logging.LogRecord) -> str:
        seconds = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
        line = {
            "time": f"{seconds}.{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
            **getattr(record, "data", {}),
        }
        if record.exc_info:
            line["traceback"] = self.formatException(record.exc_info)
        return json.dumps(line, default=str)


def start_logging(level: str) -> logging.handlers.QueueListener:
    """Send all logs to stderr as JSON. Call stop() on the result at the end."""
    lines: queue.SimpleQueue = queue.SimpleQueue()
    handler = logging.handlers.QueueHandler(lines)
    handler.setFormatter(JsonFormatter())  # applied before the record is queued
    logging.basicConfig(level=level, handlers=[handler], force=True)
    listener = logging.handlers.QueueListener(lines, logging.StreamHandler(sys.stderr))
    listener.start()
    return listener
