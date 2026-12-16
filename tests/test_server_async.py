"""Integration tests: the real server in its own process, with real sockets."""

import asyncio
import json
import os
import signal
import socket
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

import protocol as p
from scripts.gen_paper import make_paper
from session import hash_credential
from store import AnswerStore
from tools.smoke_client import ExamClient

REPO = Path(__file__).parent.parent
PASSWORD = "pw"

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="the server runs on Linux"
)


class Server:
    """Starts and stops `python -m server_async`, and reads its log."""

    def __init__(self, folder, students=20, paper=(10, 20_480), **sections):
        self.folder = folder
        self.database = str(folder / "exam.db")
        self.metrics_path = folder / "metrics.jsonl"
        salt = b"\xab" * 16
        records = {
            f"S{i}": {"salt": salt.hex(), "hash": hash_credential(salt, PASSWORD).hex()}
            for i in range(students)
        }
        (folder / "credentials.json").write_text(json.dumps({"students": records}))
        (folder / "paper.json").write_text(json.dumps(make_paper(*paper)))
        now = time.time_ns() // 1_000_000
        config = {
            "exam": {
                "exam_start": now - 60_000,
                "exam_end": now + 3_600_000,
                "paper_path": str(folder / "paper.json"),
                "credentials_path": str(folder / "credentials.json"),
            },
            "server": {"host": "127.0.0.1", "port": 0},
            "store": {"path": self.database},
            "metrics": {"path": str(self.metrics_path), "interval_s": 0.2},
        }
        for name, values in sections.items():
            config.setdefault(name, {}).update(values)
        self.config = config
        self.port = 0
        self.start()

    def start(self):
        # After a restart, the same port again, as for a real server.
        self.config["server"]["port"] = self.port
        path = self.folder / "server.yaml"
        path.write_text(yaml.safe_dump(self.config))
        self.lines = []
        self.process = subprocess.Popen(
            [sys.executable, "-m", "server_async", "--config", str(path)],
            cwd=REPO,
            stderr=subprocess.PIPE,
            text=True,
        )
        self._reader = threading.Thread(target=self._read_log, daemon=True)
        self._reader.start()
        self.wait_for_log("ready")
        self.port = self.events("listening")[0]["port"]

    def _read_log(self):
        for line in self.process.stderr:
            self.lines.append(json.loads(line))  # every line must be valid JSON

    def events(self, name):
        return [line for line in list(self.lines) if line["event"] == name]

    def wait_for_log(self, name, count=1, timeout=10):
        deadline = time.monotonic() + timeout
        while len(found := self.events(name)) < count:
            assert time.monotonic() < deadline, f"no {name!r} in {self.lines[-5:]}"
            time.sleep(0.01)
        return found

    def stop(self, number=signal.SIGTERM):
        """Returns the exit code."""
        if self.process.poll() is None:
            self.process.send_signal(number)
        code = self.process.wait(30)
        self._reader.join(10)
        return code

    def client(self, student=None):
        client = ExamClient("127.0.0.1", self.port)
        if student is not None:
            assert client.login(f"S{student}", PASSWORD)["type"] == "ACK"
        return client

    def samples(self):
        return [json.loads(line) for line in self.metrics_path.read_text().splitlines()]

    def problems(self):
        return [line for line in self.lines if line["level"] in ("ERROR", "CRITICAL")]


@pytest.fixture
def start(tmp_path):
    """Call it with settings to get a running server."""
    servers = []

    def run(**options):
        servers.append(Server(tmp_path, **options))
        return servers[-1]

    yield run
    for server in servers:
        server.stop(signal.SIGKILL)


def assert_closed(client, within, reset=False):
    """The server must close the connection within this time, and not before."""
    earliest, latest = within
    started = time.monotonic()
    client.sock.settimeout(latest + 5)
    try:
        data = client.sock.recv(1)
        was_reset = False
    except ConnectionResetError:
        data, was_reset = b"", True
    took = time.monotonic() - started
    assert data == b"" and was_reset == reset
    assert earliest <= took <= latest


def code(reply):
    return reply.get("code", reply["type"])


def time_wait_holders(*pair):
    """Return the local ports in TIME_WAIT for a connection between two ports."""
    found = []
    for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
        _, local, remote, state = line.split()[:4]
        ports = int(local.split(":")[1], 16), int(remote.split(":")[1], 16)
        # Both ports: an earlier test may have left entries with one of them.
        if set(ports) == set(pair) and state == "06":  # 06 is TIME_WAIT
            found.append(ports[0])
    return found


# --- Normal use ---------------------------------------------------------------


def test_full_exam(start):
    server = start()
    client = server.client(1)
    reply = client.paper()
    assert len(reply["paper"]["questions"]) == 10 and reply["saved_answers"] == {}
    for i in range(1, 6):
        reply = client.save(f"Q{i}", f"answer {i} \U0001f600")
        assert (code(reply), reply["seq"]) == ("ACK", i)
    assert client.paper()["saved_answers"]["Q5"] == "answer 5 \U0001f600"
    assert code(client.heartbeat()) == "ACK"
    assert (code(client.submit()), client.seq) == ("ACK", 6)
    assert client.save("Q1", "too late")["reason"] == "SUBMITTED"

    client_port = client.sock.getsockname()[1]
    client.close()
    closed = server.wait_for_log("connection closed")[0]
    assert (closed["reason"], closed["student"]) == ("normal", "S1")
    # Whoever closes first is left with TIME_WAIT, and that must be the client.
    assert time_wait_holders(client_port, server.port) == [client_port]
    assert server.problems() == []


def test_replies_to_pipelined_requests_are_in_order(start):
    client = start().client(1)
    saves = [client.numbered("SAVE", question_id="Q1", answer=str(i)) for i in range(9)]
    client.send(*saves)  # one segment, so they arrive together
    replies = [client.receive() for _ in range(9)]
    assert [reply["seq"] for reply in replies] == list(range(1, 10))
    assert [code(reply) for reply in replies] == ["ACK"] * 8 + ["RATE_LIMITED"]
    assert replies[8]["close"] is False
    assert code(client.request(saves[8])) == "ACK"  # the retry with the same seq


def test_frame_that_arrives_in_pieces(start):
    client = start().client(1)
    frame = p.encode(client.numbered("SAVE", question_id="Q1", answer="slow"))
    for i in range(0, len(frame), 10):
        client.sock.sendall(frame[i : i + 10])
        time.sleep(0.002)
    assert code(client.receive()) == "ACK"


def test_smoke_client_script(start):
    server = start()
    commands = (
        f"login S1 {PASSWORD}; paper; save Q1 some words; drop; resume; resend; "
        "heartbeat; submit"
    )
    command = [sys.executable, str(REPO / "tools" / "smoke_client.py"), "--port", str(server.port)]
    result = subprocess.run([*command, "--run", commands], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ACK RESUME" in result.stdout and "code=DUPLICATE_OK" in result.stdout
    result = subprocess.run([*command, "--run", "login S1 wrong"], capture_output=True, text=True)
    assert result.returncode == 1 and "AUTH_FAILED" in result.stdout


# --- Lost connections ---------------------------------------------------------


def test_lost_ack(start):
    server = start()
    client = server.client(1)
    client.save("Q1", "first")
    message = client.numbered("SAVE", question_id="Q2", answer="second")
    client.send(message)
    client.drop()  # before the ACK can be read
    server.wait_for_log("connection closed")
    reply = client.resume()
    assert reply["held_seqs"] == [1, 2] and reply["submitted"] is False
    assert code(client.request(message)) == "DUPLICATE_OK"


def test_resume_takes_over_an_open_connection(start):
    server = start()
    old, new = server.client(1), server.client()
    old.save("Q1", "x")
    reply = new.request({"type": "RESUME", "token": old.token, "last_seen_seq": 1})
    assert reply["held_seqs"] == [1]
    assert_closed(old, within=(0, 1), reset=True)
    closed = server.wait_for_log("connection closed")[0]
    assert closed["reason"] == "rst_takeover"
    new.token = old.token
    assert code(new.heartbeat()) == "ACK"


def test_second_login_tells_the_first_client(start):
    server = start()
    first = server.client(1)
    server.client(1)
    reply = first.receive()
    assert (reply["code"], reply["close"]) == ("INVALID_TOKEN", True)
    assert_closed(first, within=(0.5, 2))  # time to read it and to close first


# --- Bad input ----------------------------------------------------------------


def test_bad_request_stays_open_and_bad_frame_closes(start):
    server = start()
    client = server.client(1)
    assert code(client.save("Q99", "x")) == "BAD_REQUEST"
    assert code(client.save("Q1", "x")) == "ACK"

    # A valid request right before the corrupted frame is still answered.
    save = p.encode(client.numbered("SAVE", question_id="Q1", answer="last"))
    client.sock.sendall(save + b"\xff\xff\xff\xff" + b"garbage")
    assert (client.receive()["seq"], client.receive()["code"]) == (3, "BAD_FRAME")
    client.sock.sendall(b"more garbage")  # discarded, and must not cause a reset
    assert_closed(client, within=(0.5, 2))
    assert server.wait_for_log("connection closed")[0]["reason"] == "error"
    assert client.resume()["held_seqs"] == [2, 3]


# --- Timeouts -----------------------------------------------------------------


def test_first_frame_timeout(start):
    server = start(timeouts={"first_frame": 0.6})
    silent, chatty = server.client(), server.client()
    # Requests other than LOGIN and RESUME do not stop the clock.
    assert code(chatty.request({"type": "HEARTBEAT", "token": "0" * 32})) == "INVALID_TOKEN"
    logged_in = server.client(1)
    assert_closed(silent, within=(0.3, 1), reset=True)
    assert_closed(chatty, within=(0, 0.5), reset=True)
    time.sleep(0.3)
    assert code(logged_in.heartbeat()) == "ACK"
    details = [line["detail"] for line in server.wait_for_log("connection closed", 2)]
    assert details == ["first_frame timeout"] * 2


def test_read_timeout_does_not_restart_with_each_byte(start):
    server = start(timeouts={"read": 0.8})
    client = server.client(1)
    frame = p.encode(client.numbered("SAVE", question_id="Q1", answer="x" * 500))
    started = time.monotonic()
    with pytest.raises(ConnectionError):  # reset, like a slowloris client should be
        for i in range(len(frame)):
            client.sock.sendall(frame[i : i + 1])
            time.sleep(0.05)
    assert 0.7 < time.monotonic() - started < 1.5
    assert server.wait_for_log("connection closed")[0]["detail"] == "read timeout"


def test_idle_timeout_and_heartbeat(start):
    server = start(timeouts={"idle": 0.6})
    idle, alive = server.client(1), server.client(2)
    for _ in range(5):
        time.sleep(0.3)
        assert code(alive.heartbeat()) == "ACK"
    with pytest.raises(ConnectionError):
        idle.heartbeat()
    closed = server.wait_for_log("connection closed")[0]
    assert (closed["reason"], closed["student"]) == ("idle", "S1")
    assert 0.55 < closed["seconds"] < 1.2


def test_write_timeout_and_memory_of_a_client_that_does_not_read(start):
    server = start(
        paper=(40, 524_288), timeouts={"write": 1.0}, socket={"send_buffer": 16_384}
    )
    client = ExamClient("127.0.0.1", server.port)
    client.close()
    # A small receive buffer, set before connecting, so the paper gets stuck.
    client.sock = socket.socket()
    client.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    client.sock.connect(("127.0.0.1", server.port))
    client.login("S1", PASSWORD)
    client.send({"type": "GET_PAPER", "token": client.token})
    closed = server.wait_for_log("connection closed", 2)[1]
    assert closed["detail"] == "write timeout" and 0.9 < closed["seconds"] < 2
    time.sleep(0.3)
    assert max(sample["gauges"]["pending_write_bytes"] for sample in server.samples()) > 300_000
    assert server.samples()[-1]["gauges"]["pending_write_bytes"] == 0


def test_client_that_never_reads_is_not_read_either(start):
    """Backpressure: the client's own sends must get stuck."""
    server = start(
        paper=(40, 524_288), socket={"send_buffer": 16_384, "receive_buffer": 16_384}
    )
    client = ExamClient("127.0.0.1", server.port)
    client.close()
    client.sock = socket.socket()
    for option in (socket.SO_RCVBUF, socket.SO_SNDBUF):
        client.sock.setsockopt(socket.SOL_SOCKET, option, 16_384)
    client.sock.connect(("127.0.0.1", server.port))
    client.login("S1", PASSWORD)
    client.send({"type": "GET_PAPER", "token": client.token})
    time.sleep(0.3)
    client.sock.settimeout(1)
    heartbeat = p.encode({"type": "HEARTBEAT", "token": client.token})
    sent = 0
    with pytest.raises(TimeoutError):
        while sent < 5_000_000:
            sent += client.sock.send(heartbeat * 1000)
    assert sent < 1_000_000
    # Other clients are not affected.
    assert code(server.client(2).save("Q1", "x")) == "ACK"


# --- Limits -------------------------------------------------------------------


def test_connection_limit(start):
    server = start(limits={"max_connections": 2})
    first, _ = server.client(1), server.client(2)
    refused = server.client()
    reply = refused.receive()
    assert (reply["code"], reply["close"], reply["request"]) == ("OVERLOADED", True, None)
    assert reply["retry_after_ms"] >= 2000
    assert_closed(refused, within=(0.5, 2))
    first.close()
    server.wait_for_log("connection closed", 2)
    server.client(3)
    assert server.stop() == 0
    counters = server.samples()[-1]["counters"]
    assert counters["rejections.before_login.max_connections"] == 1
    assert counters["connections_closed.overload"] == 1


def test_connections_beyond_the_close_wait_limit_are_reset(start):
    server = start(limits={"max_connections": 1, "max_close_wait": 1})
    first = server.client(1)
    waiting, beyond = server.client(), server.client()
    assert waiting.receive()["code"] == "OVERLOADED"
    with pytest.raises(ConnectionResetError):
        beyond.receive()
        beyond.receive()
    assert code(first.heartbeat()) == "ACK"


# --- Socket options -----------------------------------------------------------


def test_socket_options_are_applied_and_read_back(start):
    server = start(
        server={"backlog": 50},
        socket={
            "tcp_nodelay": False,
            "keepalive_idle_s": 11,
            "keepalive_interval_s": 3,
            "keepalive_probes": 4,
            "send_buffer": 30_000,
            "receive_buffer": 40_000,
            "tcp_user_timeout_ms": 12_345,
        },
    )
    server.client(1)
    expected = {
        "TCP_NODELAY": 0,
        "SO_KEEPALIVE": 1,
        "TCP_KEEPIDLE": 11,
        "TCP_KEEPINTVL": 3,
        "TCP_KEEPCNT": 4,
        "SO_SNDBUF": 60_000,  # Linux doubles what we ask for
        "SO_RCVBUF": 80_000,
        "TCP_USER_TIMEOUT": 12_345,
    }
    listening = server.events("listening")[0]
    assert (listening["backlog"], listening["effective_backlog"]) == (50, 50)
    assert listening["socket_options"] == expected
    assert server.wait_for_log("first accepted socket")[0]["socket_options"] == expected


def test_backlog_is_not_replaced_by_the_one_of_asyncio(start):
    server = start(server={"backlog": 321})
    result = subprocess.run(["ss", "-ltnH"], capture_output=True, text=True, check=True)
    # For a listening socket, Send-Q is the backlog.
    rows = [line.split() for line in result.stdout.splitlines()]
    assert [row[2] for row in rows if row[3].endswith(f":{server.port}")] == ["321"]


# --- The event loop -----------------------------------------------------------


def test_a_slow_disk_does_not_stop_the_event_loop(start):
    server = start()
    saver, other = server.client(1), server.client(2)
    blocker = sqlite3.connect(server.database, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")  # no one else can write now
    saver.send(saver.numbered("SAVE", question_id="Q1", answer="waits"))
    for _ in range(10):
        started = time.monotonic()
        assert code(other.heartbeat()) == "ACK"
        assert time.monotonic() - started < 0.5
    saver.sock.settimeout(0.2)
    with pytest.raises(TimeoutError):  # no ACK before the data is stored
        saver.receive()
    blocker.execute("ROLLBACK")
    blocker.close()
    saver.sock.settimeout(10)
    assert code(saver.receive()) == "ACK"


# --- End of the exam ----------------------------------------------------------


def test_exam_is_finalized_at_the_end_of_the_grace_window(start):
    end = time.time_ns() // 1_000_000 + 2500
    server = start(exam={"exam_end": end, "grace_ms": 1000})
    client = server.client(1)
    client.save("Q1", "in time")
    time.sleep(max(0, end / 1000 - time.time()) + 0.2)
    assert code(client.save("Q2", "late")) == "ACK"
    finalized = server.wait_for_log("exam finalized")[0]
    assert finalized["automatic_submissions"] == 1
    assert client.save("Q3", "too late")["reason"] == "ENDED"
    assert server.stop() == 0
    assert server.samples()[-1]["counters"]["late_requests"] == 1
    store = AnswerStore(server.database)
    assert store.is_submitted("S1")
    store.close()


def test_server_closes_if_the_client_does_not_after_submit(start):
    server = start(server={"after_submit_s": 0.5})
    client = server.client(1)
    assert code(client.submit()) == "ACK"
    assert_closed(client, within=(0.3, 1.5))


# --- Shutdown and crash -------------------------------------------------------


class SavingClient(threading.Thread):
    """Saves without a pause until the connection breaks."""

    def __init__(self, server, number):
        super().__init__(daemon=True)
        self.client = server.client(number)
        self.start()

    def run(self):
        try:
            while True:
                n = self.client.seq + 1
                reply = self.client.save(f"Q{n % 10 + 1}", f"answer {n}")
                assert code(reply) == "ACK", reply
        except OSError:
            return


FAST = {"token_requests_per_second": 1e6, "token_burst": 1_000_000}


def check_database(server, clients):
    """Every acknowledged answer must be in the database."""
    store = AnswerStore(server.database)
    for client in clients:
        assert store.verify_no_loss(client.token, client.last_seen_seq()) == []
        assert client.acked <= set(store.held_seqs(client.token))
    store.close()


def test_sigterm_finishes_requests_and_exits_with_0(start):
    server = start(limits=FAST)
    savers = [SavingClient(server, i) for i in range(10)]
    time.sleep(0.5)
    assert server.stop() == 0
    for saver in savers:
        saver.join(10)
    check_database(server, [saver.client for saver in savers])
    assert [line["event"] for line in server.lines][-1] == "stopped"
    assert server.problems() == []

    final = server.samples()[-1]
    counters = final["counters"]
    assert final["type"] == "final"
    for name in ("in_flight", "connections_open", "sessions"):
        assert final["gauges"][name] == 0
    assert max(sample["gauges"]["sessions"] for sample in server.samples()) == 10
    # What was acknowledged and received is what the server says it sent.
    assert counters["replies.ACK"] >= sum(len(saver.client.acked) + 1 for saver in savers)
    assert counters["requests.SAVE"] + 10 == counters["requests_finished"]
    assert counters["bytes_in"] > 0 and counters["bytes_out"] > 0


def test_request_in_progress_still_gets_its_ack_at_shutdown(start):
    server = start()
    client = server.client(1)
    blocker = sqlite3.connect(server.database, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    client.send(client.numbered("SAVE", question_id="Q1", answer="last"))
    time.sleep(0.2)
    server.process.send_signal(signal.SIGTERM)
    server.wait_for_log("shutting down")
    with pytest.raises(ConnectionRefusedError):
        server.client()
    blocker.execute("ROLLBACK")
    blocker.close()
    assert code(client.receive()) == "ACK"
    assert_closed(client, within=(0, 1))
    assert server.stop() == 0


def test_crash_loses_no_acknowledged_answer(start):
    server = start(students=50, limits=FAST)
    savers = [SavingClient(server, i) for i in range(50)]
    time.sleep(1.5)
    server.stop(signal.SIGKILL)
    for saver in savers:
        saver.join(10)
        assert not saver.is_alive()
    clients = [saver.client for saver in savers]
    assert all(len(client.acked) > 1 for client in clients)
    assert server.events("shutting down") == []

    server.start()
    before = {client: set(client.acked) for client in clients}
    with ThreadPoolExecutor(50) as pool:
        replies = list(pool.map(lambda client: client.resume(), clients))  # checks acked
    confirmed = 0
    for client, reply in zip(clients, replies):
        assert before[client] <= set(reply["held_seqs"])
        # The last request had no ACK. Whether it was stored or not, the retry is safe.
        last = client.sent[client.seq]
        stored = client.seq in reply["held_seqs"]
        assert code(client.request(last)) == ("DUPLICATE_OK" if stored else "ACK")
        assert client.paper()["saved_answers"][last["question_id"]] == last["answer"]
        confirmed += len(client.acked)
    assert server.problems() == []
    assert server.stop() == 0
    check_database(server, clients)
    print(f"crash test: {confirmed} answers acknowledged, 0 lost")


# --- Many clients -------------------------------------------------------------


def test_500_clients_at_once(start, capsys):
    server = start(students=500)

    async def student(number):
        # 25 addresses, so that the limits per address stay at their defaults.
        address = (f"127.0.1.{number % 25 + 1}", 0)
        started = time.perf_counter()
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", server.port, local_addr=address, limit=p.MAX_SERVER_BODY
        )
        connected = time.perf_counter()

        async def request(message):
            writer.write(p.encode(message))
            length = int.from_bytes(await reader.readexactly(4), "big")
            reply = json.loads(await reader.readexactly(length))
            assert reply["type"] == "ACK", reply
            return reply

        reply = await request(
            {"type": "LOGIN", "student_id": f"S{number}", "credential": PASSWORD}
        )
        logged_in = time.perf_counter()
        token = reply["token"]
        await request({"type": "GET_PAPER", "token": token})
        for seq in range(1, 4):
            save = {"type": "SAVE", "token": token, "seq": seq, "question_id": "Q1"}
            await request({**save, "answer": f"{number}-{seq}"})
        await request({"type": "SUBMIT", "token": token, "seq": 4})
        writer.close()
        await writer.wait_closed()
        return connected - started, logged_in - connected

    async def everyone():
        return await asyncio.wait_for(asyncio.gather(*map(student, range(500))), 60)

    times = asyncio.run(everyone())
    server.wait_for_log("connection closed", 500)
    assert server.stop() == 0
    assert server.problems() == []
    counters = server.samples()[-1]["counters"]
    assert counters["connections_closed.normal"] == counters["connections_accepted"] == 500
    assert counters["replies.ACK"] == 500 * 6
    with capsys.disabled():
        for name, values in zip(("connect", "login"), zip(*times)):
            cuts = statistics.quantiles(values, n=100)
            print(f"\nINDICATIVE ONLY, {name}: p50 {cuts[49] * 1e3:.1f} ms, p99 {cuts[98] * 1e3:.1f} ms")


# --- Starting -----------------------------------------------------------------


def test_server_refuses_to_start_with_bad_settings(start, tmp_path):
    def run(*flags):
        command = [sys.executable, "-m", "server_async", *flags]
        return subprocess.run(command, cwd=REPO, capture_output=True, text=True, timeout=20)

    result = run("--server.prt", "1")
    assert result.returncode == 2
    result = run("--exam.exam-start", "1")
    assert result.returncode == 2 and "exam_end" in result.stderr

    server = start()  # its port is taken now
    flags = ["--config", str(tmp_path / "server.yaml"), "--server.port", str(server.port)]
    result = run(*flags)
    assert result.returncode == 1 and "Address already in use" in result.stderr
