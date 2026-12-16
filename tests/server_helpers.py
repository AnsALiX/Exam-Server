"""What the tests of all servers share: a real server in its own process."""

import json
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import yaml

from scripts.gen_paper import make_paper
from session import hash_credential
from store import AnswerStore
from tools.smoke_client import ExamClient

REPO = Path(__file__).parent.parent
PASSWORD = "pw"
ASYNC, THREADED = "server_async", "server_threaded"


class Server:
    """Starts and stops `python -m <module>`, and reads its log."""

    def __init__(self, module, folder, students=20, paper=(10, 20_480), preexec=None, **sections):
        self.module = module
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
        self.preexec = preexec  # runs in the new process, for example to set limits
        self.start()

    def start(self):
        # After a restart, the same port again, as for a real server.
        self.config["server"]["port"] = self.port
        path = self.folder / "server.yaml"
        path.write_text(yaml.safe_dump(self.config))
        self.lines = []
        self.process = subprocess.Popen(
            [sys.executable, "-m", self.module, "--config", str(path)],
            cwd=REPO,
            stderr=subprocess.PIPE,
            text=True,
            preexec_fn=self.preexec,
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


def slow_reader(server, number):
    """Log in with a small receive buffer, so that a large paper cannot be sent at once."""
    client = ExamClient("127.0.0.1", server.port)
    client.close()
    client.sock = socket.socket()
    client.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    client.sock.connect(("127.0.0.1", server.port))
    assert client.login(f"S{number}", PASSWORD)["type"] == "ACK"
    return client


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
