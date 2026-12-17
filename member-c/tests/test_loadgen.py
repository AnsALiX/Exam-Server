"""Tests for loadgen/: settings, retry waits, the CPU guard, and real runs against a server."""

import asyncio
import csv
import json
import random
import sqlite3
import subprocess
import sys
import time

import pytest
from server_helpers import ASYNC, PASSWORD, REPO, THREADED

from loadgen import check, report
from loadgen.config import ConfigError, load
from loadgen.guard import CpuGuard, read_cpu_times
from loadgen.student import backoff_s

linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs a server, Linux")


# --- Settings ---------------------------------------------------------------------


def test_example_file_has_every_setting_with_its_default():
    from_file = load(REPO / "loadgen" / "config.example.yaml")
    assert from_file == load(None)


@pytest.mark.parametrize(
    "override, message",
    [
        ("connection.mod=persistent", "unknown setting"),
        ("connection.mode=sometimes", "persistent or per_request"),
        ("disconnect.share=2", "from 0 to 1"),
        ("time_scale=0", "above 0"),
        ("behaviour.save_jitter_s=30", "less than save_interval_s"),
        ("retry.max_attempts=1.5", "must be a int"),
        ("seed", "NAME=VALUE"),
    ],
)
def test_bad_settings_are_refused(override, message):
    with pytest.raises(ConfigError, match=message):
        load(None, [override])


def test_overrides_are_parsed_as_yaml():
    config = load(None, ["connection.source_ips=[10.0.0.1, 10.0.0.2]", "time_scale=60"])
    assert config.connection.source_ips == ("10.0.0.1", "10.0.0.2")
    assert config.time_scale == 60.0


# --- Retry waits (docs/PROTOCOL.md, section 13) ------------------------------------


@pytest.mark.parametrize("attempt, cap, largest", [(0, 30, 2), (3, 30, 16), (5, 30, 30), (5, 2, 2)])
def test_backoff_is_random_over_the_whole_interval(attempt, cap, largest):
    rng = random.Random(1)
    waits = [backoff_s(rng, attempt, 2.0, cap) for _ in range(2000)]
    assert 0 <= min(waits) < largest * 0.05 and largest * 0.95 < max(waits) <= largest


# --- CPU guard and report ---------------------------------------------------------


def test_cpu_times_count_only_the_allowed_cpus(tmp_path):
    stat = tmp_path / "stat"
    stat.write_text(
        "cpu  9 9 9 9 9 9 9 9 0 0\n"
        "cpu0 10 0 10 70 10 0 0 0 0 0\n"
        "cpu1 50 0 0 50 0 0 0 0 0 0\n"
    )
    assert read_cpu_times([1], stat) == (50, 100)
    assert read_cpu_times([0, 1], stat) == (70, 200)  # iowait counts as idle


def test_guard_marks_a_run_with_busy_samples_invalid(tmp_path):
    guard = CpuGuard(tmp_path / "cpu.jsonl", 1.0, 0.85)
    assert not guard.result(0.10)["valid"]  # no samples, no evidence
    for share in [0.1] * 9 + [0.9]:  # 10% busy: still valid
        guard._sample(1.0, share, None, None)
    assert guard.result(0.10)["valid"]
    guard._sample(1.0, 0.9, None, None)
    result = guard.result(0.10)
    assert not result["valid"] and result["busy_samples"] == 2
    # The CPUs as a whole count too, even if this process is quiet.
    guard._sample(1.0, 0.0, (0, 0), (90, 100))
    assert guard.busy == 3
    # Seconds without active students do not count, busy or not.
    for _ in range(50):
        guard._sample(1.0, 0.0, None, None, counted=False)
    assert guard.samples == 12 and not guard.result(0.10)["valid"]


@linux
def test_guard_sees_a_busy_event_loop(tmp_path):
    async def burn():
        guard = CpuGuard(tmp_path / "cpu.jsonl", 0.2, 0.85)
        task = asyncio.create_task(guard.run())
        await asyncio.sleep(0.5)
        until = time.monotonic() + 1.0
        while time.monotonic() < until:
            await asyncio.sleep(0)  # busy, but lets the guard run
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return guard

    guard = asyncio.run(burn())
    lines = [json.loads(line) for line in (tmp_path / "cpu.jsonl").read_text().splitlines()]
    assert guard.busy >= 3 and sum(line["busy"] for line in lines) == guard.busy
    assert lines[0]["process"] < 0.5 < guard.highest["process"]


def test_percentile_is_a_measured_value():
    values = list(range(1, 101))
    assert report.percentile(values, 0.5) == 50
    assert report.percentile(values, 0.99) == 99
    assert report.percentile([7.0], 0.99) == 7.0


# --- Runs against a real server ----------------------------------------------------


@pytest.fixture
def module():
    return ASYNC


def credentials(tmp_path, count=20):
    path = tmp_path / "credentials.csv"
    with open(path, "w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["student_id", "password"])
        writer.writerows([f"S{i}", PASSWORD] for i in range(count))
    return path


def exam_server(start, seconds, **sections):
    now = time.time_ns() // 1_000_000
    return start(exam={"exam_start": now - 1000, "exam_end": now + seconds * 1000}, **sections)


def run_loadgen(server, tmp_path, *settings, students="1-20", name="lg", extra=()):
    from loadgen.__main__ import main

    out = tmp_path / "out"
    fast = [
        f"credentials={credentials(tmp_path)}",
        "target.host=127.0.0.1",
        f"target.port={server.port}",
        "time_scale=30",  # a save every second
        "arrival.spread_s=1",
        "deadline.window_s=1",
        "retry.base_s=0.2",
    ]
    args = ["--name", name, "--students", students, "--out", str(out), *extra]
    for setting in fast + list(settings):
        args += ["--set", setting]
    assert main(args) == 0
    return out, json.loads((out / f"{name}.summary.json").read_text())


def events(out, name="lg"):
    return [json.loads(line) for line in (out / f"{name}.events.jsonl").read_text().splitlines()]


@linux
@pytest.mark.parametrize("module", [ASYNC, THREADED])
def test_exam_with_disconnects_loses_nothing(start, tmp_path, module):
    server = exam_server(start, 7)
    out, summary = run_loadgen(
        server, tmp_path, "disconnect.share=0.5", "disconnect.times=2", "deadline.submit_share=0.5"
    )
    stats, roles = summary["stats"], summary["roles"]
    assert stats["logins"] == stats["papers"] == 20
    assert stats["saves_acked"] >= 20 * 5
    assert stats["submits_acked"] == roles["submitting"] > 0
    assert stats["disconnects"] == 2 * roles["disconnecting"] > 0
    assert stats["reconnects"] == stats["disconnects"]
    assert stats.get("lost", 0) == stats.get("unacked_at_end", 0) == 0
    assert summary["verdict"] == "VALID"

    result = check.check(server.database, out)
    assert result["verdict"] == "PASS", result
    assert result["acknowledged"] == stats["saves_acked"] + stats["submits_acked"]
    # The server saw the takeovers, and the last SAVE of every student is in the answers.
    closed = [line["reason"] for line in server.events("connection closed")]
    assert "rst_takeover" in closed or "error" in closed


@linux
def test_per_request_mode_opens_a_connection_for_each_request(start, tmp_path):
    server = exam_server(start, 5)
    out, summary = run_loadgen(server, tmp_path, "connection.mode=per_request", students="1-5")
    stats = summary["stats"]
    requests = stats["replies.SAVE"] + stats["replies.SUBMIT"] + stats["replies.GET_PAPER"]
    # One for LOGIN and GET_PAPER, then one with RESUME for every numbered request.
    assert stats["connects"] == requests
    assert stats["replies.RESUME"] == requests - stats["replies.GET_PAPER"]
    assert "replies.HEARTBEAT" not in stats
    assert check.check(server.database, out)["verdict"] == "PASS"


@linux
def test_slow_and_silent_clients(start, tmp_path):
    server = exam_server(start, 6, paper=(10, 20_480))
    out, summary = run_loadgen(
        server, tmp_path, "slow.share=0.5", "slow.read_bytes_per_s=10000",
        "disconnect.share=0.5", "disconnect.mode=abandon", students="1-10",
    )
    paper = {e["s"]: e["ms"] for e in events(out) if e["e"] == "reply" and e["request"] == "GET_PAPER"}
    assert summary["roles"]["slow"] > 0
    # About 20 KB at 10 KB/s: the slow students need at least a second for the paper.
    assert sorted(paper.values())[-summary["roles"]["slow"]] > 1000
    assert summary["stats"]["reconnects"] == summary["roles"]["disconnecting"] > 0
    assert check.check(server.database, out)["verdict"] == "PASS"


@linux
def test_several_processes_with_their_own_source_addresses(start, tmp_path):
    server = exam_server(start, 6)
    credentials(tmp_path)
    common = [
        sys.executable, "-m", "loadgen", "--out", str(tmp_path / "out"),
        "--set", f"credentials={tmp_path / 'credentials.csv'}", "--set", "target.host=127.0.0.1",
        "--set", f"target.port={server.port}", "--set", "time_scale=30",
        "--set", "arrival.spread_s=1", "--set", "deadline.window_s=1",
    ]
    processes = [
        subprocess.Popen(common + ["--name", "a", "--students", "1-7", "--source-ips", "127.0.0.2,127.0.0.3"], cwd=REPO),
        subprocess.Popen(common + ["--name", "b", "--students", "8-14", "--source-ips", "127.0.0.4"], cwd=REPO),
    ]
    assert [process.wait(60) for process in processes] == [0, 0]
    addresses = {line["ip"] for line in server.events("connection opened")}
    assert {"127.0.0.2", "127.0.0.3", "127.0.0.4"} <= addresses

    summary = report.summarize(tmp_path / "out")
    assert summary["students"] == 14 and summary["verdict"] == "VALID"
    assert summary["latency_ms"]["lab SAVE"]["count"] >= 14 * 3  # about one a second, after arrival and before the window
    assert check.check(server.database, tmp_path / "out")["verdict"] == "PASS"


@linux
def test_check_finds_a_lost_and_an_overwritten_answer(start, tmp_path):
    server = exam_server(start, 5)
    out, _ = run_loadgen(server, tmp_path, "deadline.submit_share=1", students="1-5")
    server.stop()
    acks = [e for e in events(out) if e["e"] == "ack"]
    save = next(e for e in acks if e["kind"] == "SAVE")
    submit = next(e for e in acks if e["kind"] == "SUBMIT")
    db = sqlite3.connect(server.database)
    tokens = {check.fingerprint(t): t for (t,) in db.execute("SELECT token FROM sessions")}
    with db:
        db.execute("DELETE FROM requests WHERE token = ? AND seq = ?", (tokens[save["tok"]], save["seq"]))
        db.execute("UPDATE answers SET answer = 'old' WHERE student_id = ?", (submit["s"],))
        db.execute("UPDATE submissions SET auto = 1, token = NULL, seq = NULL WHERE student_id = ?", (submit["s"],))
    db.close()
    result = check.check(server.database, out)
    assert result["verdict"] == "FAIL"
    assert result["missing"] == [{"student": save["s"], "seq": save["seq"], "kind": "SAVE"}]
    assert {row["student"] for row in result["answer_not_latest"]} == {submit["s"]}
    assert result["submit_not_recorded"] == [submit["s"]]


@linux
def test_busy_cpu_makes_the_run_invalid(start, tmp_path):
    server = exam_server(start, 3)
    out, summary = run_loadgen(server, tmp_path, "guard.busy_share=0", students="1-3")
    assert summary["verdict"] == "INVALID (client-bound)"
    assert report.summarize(out)["verdict"] == "INVALID (client-bound): lg"


# --- Client rules against a scripted server ----------------------------------------


class ScriptedServer:
    """Answers like an exam server, but loses replies and answers when told to."""

    def __init__(self, lose_ack=(), lose_request=(), forget=()):
        self.lose_ack = set(lose_ack)  # stored, then the connection breaks before the ACK
        self.lose_request = set(lose_request)  # the connection breaks before it is stored
        self.forget = set(forget)  # stored and acknowledged, but missing after RESUME
        self.stored, self.received, self.connections = {}, [], 0
        self.end = time.monotonic() + 3

    def reply(self, request, **fields):
        import protocol as p

        remaining = max(0, int((self.end - time.monotonic()) * 1000))
        return p.encode({"type": "ACK", "request": request["type"], "seq": request.get("seq"),
                         "remaining_ms": remaining, "server_time": int(time.time() * 1000), **fields})

    async def handle(self, reader, writer):
        import protocol as p

        self.connections += 1
        decoder = p.FrameDecoder(p.Direction.CLIENT_TO_SERVER)
        while data := await reader.read(65536):
            for request in decoder.feed(data):
                self.received.append((request["type"], request.get("seq")))
                kind, seq = request["type"], request.get("seq")
                if kind in ("SAVE", "SUBMIT"):
                    if seq in self.lose_request:
                        self.lose_request.discard(seq)
                        writer.transport.abort()
                        return
                    self.stored[seq] = request
                    if seq in self.lose_ack:
                        self.lose_ack.discard(seq)
                        writer.transport.abort()
                        return
                extra = {}
                if kind == "LOGIN":
                    extra = {"token": "ab" * 16, "exam_end": 0}
                elif kind == "GET_PAPER":
                    extra = {"paper": {"questions": [{"question_id": "Q1"}, {"question_id": "Q2"}]},
                             "saved_answers": {}}
                elif kind == "RESUME":
                    extra = {"held_seqs": sorted(set(self.stored) - self.forget),
                             "submitted": False, "exam_end": 0}
                writer.write(self.reply(request, **extra))


def scripted_run(server, *settings):
    import io
    from collections import Counter

    from loadgen.student import EventLog, Roles, Student

    async def go():
        listener = await asyncio.start_server(server.handle, "127.0.0.1", 0)
        port = listener.sockets[0].getsockname()[1]
        config = load(None, ["target.host=127.0.0.1", f"target.port={port}", "time_scale=30",
                             "retry.base_s=0.05", "deadline.window_s=0.5", "deadline.grace_s=2",
                             *settings])
        stats, out = Counter(), io.StringIO()
        student = Student("S1", "pw", "lab", config, Roles(submits=True), time.time(),
                          EventLog(out), stats)
        await student.run()
        listener.close()
        return stats, [json.loads(line) for line in out.getvalue().splitlines()]

    return asyncio.run(go())


def test_lost_ack_is_taken_from_held_seqs_and_lost_request_is_resent():
    server = ScriptedServer(lose_ack={1}, lose_request={2})
    stats, log = scripted_run(server)
    acks = {e["seq"]: e["via"] for e in log if e["e"] == "ack"}
    assert acks[1] == "held"  # stored before the break: not sent again
    assert acks[2] == "reply"  # never stored: sent again with the same seq
    assert [seq for kind, seq in server.received if kind == "SAVE"].count(1) == 1
    assert [seq for kind, seq in server.received if kind == "SAVE"].count(2) == 2
    assert stats["reconnects"] == 2 and stats["unacked_at_end"] == 0
    assert sorted(server.stored) == sorted(acks)  # SUBMIT came last, after every SAVE
    assert server.stored[max(server.stored)]["type"] == "SUBMIT"


def test_a_forgotten_answer_is_reported_as_lost():
    server = ScriptedServer(forget={1}, lose_ack={2})
    stats, log = scripted_run(server)
    lost = [e for e in log if e["e"] == "lost"]
    assert stats["lost"] == 1 and lost[0]["missing"] == [1]


def test_roles_do_not_depend_on_how_students_are_split():
    from loadgen.__main__ import draw_roles

    config = load(None, ["disconnect.share=0.5", "slow.share=0.5", "deadline.submit_share=0.5"])
    first = [draw_roles(config, f"S{i}", i, ()) for i in range(40)]
    again = [draw_roles(config, f"S{i}", 0, ()) for i in range(40)]
    assert first == again
    assert 5 < sum(role.slow for role in first) < 35  # and they do differ between students
