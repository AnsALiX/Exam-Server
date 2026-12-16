"""Tests for server_common.py: settings, sockets and logs."""

import json
import logging
import socket
from dataclasses import asdict
from pathlib import Path

import pytest
import yaml

import server_common as sc
from limits import LimitsConfig, TimeoutPolicy
from server_common import ConfigError, build_config, load_config
from session import ExamConfig

EXAMPLE = Path(__file__).parent.parent / "config" / "server.example.yaml"
EXAM = {"exam": {"exam_start": 1000, "exam_end": 2000}}


def load(*args):
    return load_config("test", list(args))


# --- Settings -----------------------------------------------------------------


def test_example_file_has_every_setting_with_its_default():
    given = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    config = load("--config", str(EXAMPLE))
    expected = asdict(build_config(EXAM))
    for name, section in asdict(config).items():
        assert set(given[name]) == set(section), name
        for key, value in section.items():
            if key not in ("exam_start", "exam_end"):
                assert value == expected[name][key], f"{name}.{key}"


def test_flags_override_the_file(tmp_path):
    path = tmp_path / "server.yaml"
    path.write_text(yaml.safe_dump({**EXAM, "server": {"port": 1234, "backlog": 5}}))
    config = load(
        "--config", str(path), "--server.port", "4321", "--socket.tcp-nodelay", "false",
        "--limits.max-connections", "7", "--store.policy", "per_save",
    )
    assert (config.server.port, config.server.backlog) == (4321, 5)
    assert config.socket.tcp_nodelay is False
    assert config.limits == LimitsConfig(max_connections=7)
    assert config.store.policy == "per_save"
    assert config.timeouts == TimeoutPolicy()


def test_flags_are_enough():
    config = load("--exam.exam-start", "1000", "--exam.exam-end", "2000")
    assert config.exam == ExamConfig(1000, 2000)


def test_times_with_a_zone():
    config = build_config(
        # With and without quotes in YAML.
        yaml.safe_load(
            "exam:\n  exam_start: '1970-01-01T05:00:01+05:00'\n"
            "  exam_end: 1970-01-01T05:00:02+05:00\n"
        )
    )
    assert (config.exam.exam_start, config.exam.exam_end) == (1000, 2000)


@pytest.mark.parametrize(
    "change, problem",
    [
        ({"exam": {"exam_start": 1}}, "missing settings ['exam_end']"),
        ({"exam": {"exam_start": 2, "exam_end": 1}}, "exam_end must be after"),
        ({"exam": {"exam_start": "2026-01-01T09:00:00", "exam_end": 1}}, "time zone"),
        ({"exam": {"exam_start": "soon", "exam_end": 1}}, "not a time"),
        ({"exam": {"exam_start": True, "exam_end": 1}}, "not a time"),
        ({"sever": {}}, "unknown sections: ['sever']"),
        ({"server": {"prot": 1}}, "unknown settings ['prot']"),
        ({"server": {"port": "9000"}}, "server.port: expected int"),
        ({"server": {"port": True}}, "server.port: expected int"),
        ({"server": {"port": None}}, "server.port: expected int"),
        ({"server": 5}, "server: expected settings"),
        ({"limits": {"max_connections": 0}}, "max_connections must be above 0"),
    ],
)
def test_bad_settings_stop_the_server(change, problem):
    with pytest.raises(ConfigError) as info:
        build_config({**EXAM, **change})
    assert problem in str(info.value)


def test_unreadable_files(tmp_path):
    with pytest.raises(ConfigError):
        load("--config", str(tmp_path / "missing.yaml"))
    for content in ("a: [", "just text"):
        (tmp_path / "bad.yaml").write_text(content)
        with pytest.raises(ConfigError):
            load("--config", str(tmp_path / "bad.yaml"))


# --- Sockets ------------------------------------------------------------------


def test_listener_is_bound_and_logged(caplog):
    options = sc.SocketSection(tcp_nodelay=False, keepalive=False)
    with caplog.at_level(logging.INFO):
        sock = sc.create_listener(sc.ServerSection("127.0.0.1", 0, backlog=7), options)
    with sock:
        data = caplog.records[0].data
        assert data["port"] == sock.getsockname()[1] > 0
        assert data["effective_backlog"] == data["backlog"] == 7
        assert data["socket_options"]["TCP_NODELAY"] == 0
        assert data["socket_options"]["SO_KEEPALIVE"] == 0
        socket.create_connection(sock.getsockname()).close()


# --- Logs ---------------------------------------------------------------------


def test_log_lines_are_json():
    record = logging.makeLogRecord(
        {"name": "x", "levelname": "INFO", "msg": "a\n%s", "args": ("b",), "data": {"port": 5}}
    )
    line = sc.JsonFormatter().format(record)
    assert "\n" not in line
    values = json.loads(line)
    assert (values["event"], values["port"], values["level"]) == ("a\nb", 5, "INFO")


def test_log_lines_keep_the_traceback():
    try:
        raise RuntimeError("boom")
    except RuntimeError as exc:
        info = (type(exc), exc, exc.__traceback__)
    record = logging.makeLogRecord({"msg": "failed", "exc_info": info})
    assert "boom" in json.loads(sc.JsonFormatter().format(record))["traceback"]
