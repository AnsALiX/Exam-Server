"""Tests for what only server_threaded.py has: its threads.

The tests that all servers share are in test_server_async.py.
"""

import os
import socket
import sys
import time
from pathlib import Path

import pytest
from server_helpers import THREADED, Server, code, slow_reader

resource = pytest.importorskip("resource", reason="the servers run on Linux")
pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="the servers run on Linux"
)


@pytest.fixture
def module():
    return THREADED


def threads(server):
    return server.samples()[-1]["process"]["threads"]


def test_stuck_threads_do_not_block_others(start):
    server = start(paper=(40, 524_288), socket={"send_buffer": 16_384})
    stuck = []
    for i in range(10):
        # Blocked in a write: the client does not read the large paper.
        client = slow_reader(server, i)
        client.send({"type": "GET_PAPER", "token": client.token})
        stuck.append(client)
        # Blocked in a read: half a frame.
        client = server.client()
        client.sock.sendall(b"\x00\x00")
        stuck.append(client)
    time.sleep(0.5)
    sample = server.samples()[-1]
    assert sample["gauges"]["pending_write_bytes"] > 10 * 300_000

    other = server.client(15)
    for i in range(15):
        started = time.monotonic()
        assert code(other.save("Q1", str(i))) == "ACK"
        assert time.monotonic() - started < 0.5


def test_writing_to_a_half_closed_client_does_not_use_the_cpu(start):
    def cpu_seconds():
        fields = Path(f"/proc/{server.process.pid}/stat").read_text().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")

    server = start(paper=(40, 524_288), socket={"send_buffer": 16_384})
    client = slow_reader(server, 1)
    client.send({"type": "GET_PAPER", "token": client.token})
    time.sleep(0.3)
    client.sock.shutdown(socket.SHUT_WR)
    before = cpu_seconds()
    time.sleep(1)
    assert cpu_seconds() - before < 0.3
    # A half-closed client may still read, and gets the whole paper.
    assert client.receive()["type"] == "ACK"


def test_one_thread_per_connection_and_none_left_over(start):
    server = start()
    time.sleep(0.5)
    before = threads(server)
    clients = [server.client(i) for i in range(20)]
    time.sleep(0.5)
    assert threads(server) == before + 20
    for client in clients[:10]:
        client.close()
    for client in clients[10:]:
        client.drop()
    server.wait_for_log("connection closed", 20)
    time.sleep(0.5)
    assert threads(server) == before
    assert server.samples()[-1]["gauges"]["connections_open"] == 0


def test_refused_connections_beyond_the_close_wait_limit_get_no_thread(start):
    server = start(limits={"max_connections": 1, "max_close_wait": 3})
    first = server.client(1)
    time.sleep(0.5)
    before = threads(server)
    refused = [server.client() for _ in range(30)]
    time.sleep(0.4)
    most = max(sample["process"]["threads"] for sample in server.samples())
    assert before < most <= before + 3
    assert code(first.heartbeat()) == "ACK"
    del refused


def test_nested_json_does_not_overflow_a_thread_stack(start):
    """With a 128 KB stack, this one frame would crash the process and every client."""
    server = start(server={"thread_stack_bytes": 262_144})
    attacker, student = server.client(), server.client(1)
    body = b"[" * 60_000
    attacker.sock.sendall(len(body).to_bytes(4, "big") + body)
    assert attacker.receive()["code"] == "BAD_FRAME"
    assert code(student.heartbeat()) == "ACK"


def test_too_small_stack_is_refused(tmp_path):
    with pytest.raises(AssertionError, match="thread_stack_bytes must be at least"):
        Server(THREADED, tmp_path, server={"thread_stack_bytes": 131_072})


def test_client_is_reset_when_no_thread_can_start(start):
    """E1 may find this limit. The other clients must survive it."""
    server = start(
        server={"thread_stack_bytes": 100_000_000},
        # Address space for a few of these stacks only.
        preexec=lambda: resource.setrlimit(resource.RLIMIT_AS, (1_500_000_000,) * 2),
    )
    clients = []
    with pytest.raises((ConnectionError, AssertionError)):
        for i in range(19):
            clients.append(server.client(i))
    assert len(clients) >= 2
    assert "thread" in server.wait_for_log("cannot serve a connection: can't start new thread")[0]["event"]
    assert all(code(client.heartbeat()) == "ACK" for client in clients)
    clients.pop().close()
    server.wait_for_log("connection closed", 2)
    time.sleep(0.2)
    server.client(19)  # there is room again
