"""Small exam client for trying out a server by hand, and for the demo.

Owner: Member A

    python tools/smoke_client.py --port 9000
    python tools/smoke_client.py --run "login S0001 PASSWORD; paper; save Q1 My answer; submit"

Design
------
One blocking socket and one request at a time, so that every step can be watched. It is
not the load generator: it never retries by itself. It does check the zero-loss promise:
after RESUME, every number that was acknowledged must be in held_seqs.

Commands: login ID PASSWORD, paper, save QUESTION TEXT, resend, heartbeat, submit,
drop (cut the connection without saying goodbye), resume, quit.

With --run, the exit code is 1 if a reply was an ERROR or an answer was lost.
"""

from __future__ import annotations

import argparse
import socket
import struct
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import protocol as p  # noqa: E402


class LostAnswerError(Exception):
    """The server does not have an answer that it acknowledged."""


class ExamClient:
    """One student. Remembers its token and what was acknowledged."""

    def __init__(self, host: str, port: int, timeout: float = 10) -> None:
        self._address = (host, port)
        self._timeout = timeout
        self.token: str | None = None
        self.seq = 0
        self.acked: set[int] = set()
        self.sent: dict[int, p.Message] = {}  # every SAVE and SUBMIT, for resending
        self.sock: socket.socket | None = None
        self.connect()

    # --- Connection -----------------------------------------------------------

    def connect(self) -> None:
        if self.sock is not None:
            self.close()
        self.sock = socket.create_connection(self._address, self._timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._decoder = p.FrameDecoder(p.Direction.SERVER_TO_CLIENT)
        self._replies: list[p.Message] = []

    def close(self) -> None:
        """Close normally. As we close first, TIME_WAIT is on our side."""
        self.sock.close()

    def drop(self) -> None:
        """Cut the connection with a reset, like a network that fails."""
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        self.sock.close()

    def send(self, *messages: p.Message) -> None:
        self.sock.sendall(b"".join(p.encode(message) for message in messages))

    def receive(self) -> p.Message:
        """Return the next reply. Raises ConnectionError if the server has closed."""
        while not self._replies:
            data = self.sock.recv(65_536)
            if not data:
                raise ConnectionError("the server closed the connection")
            self._replies += self._decoder.feed(data)
        return self._replies.pop(0)

    def request(self, message: p.Message) -> p.Message:
        self.send(message)
        reply = self.receive()
        if reply["type"] == p.ACK and reply["seq"] is not None:
            self.acked.add(reply["seq"])
        return reply

    # --- Requests -------------------------------------------------------------

    def login(self, student_id: str, credential: str) -> p.Message:
        reply = self.request(
            {"type": p.LOGIN, "student_id": student_id, "credential": credential}
        )
        if reply["type"] == p.ACK:
            # A new session starts again at 1.
            self.token, self.seq = reply["token"], 0
            self.acked, self.sent = set(), {}
        return reply

    def paper(self) -> p.Message:
        return self.request({"type": p.GET_PAPER, "token": self.token})

    def heartbeat(self) -> p.Message:
        return self.request({"type": p.HEARTBEAT, "token": self.token})

    def numbered(self, kind: str, **fields: Any) -> p.Message:
        """Build the next SAVE or SUBMIT without sending it."""
        self.seq += 1
        message = {"type": kind, "token": self.token, "seq": self.seq, **fields}
        self.sent[self.seq] = message
        return message

    def save(self, question_id: str, answer: str) -> p.Message:
        return self.request(self.numbered(p.SAVE, question_id=question_id, answer=answer))

    def submit(self) -> p.Message:
        return self.request(self.numbered(p.SUBMIT))

    def last_seen_seq(self) -> int:
        """The highest number up to which everything was acknowledged."""
        seq = 0
        while seq + 1 in self.acked:
            seq += 1
        return seq

    def resume(self) -> p.Message:
        """Continue the session on a new connection."""
        self.connect()
        reply = self.request(
            {"type": p.RESUME, "token": self.token, "last_seen_seq": self.last_seen_seq()}
        )
        if reply["type"] == p.ACK:
            missing = self.acked - set(reply["held_seqs"])
            if missing:
                raise LostAnswerError(f"acknowledged but not held: {sorted(missing)}")
            # Being listed counts as acknowledged (spec section 10).
            self.acked |= set(reply["held_seqs"])
        return reply


# --- Commands -----------------------------------------------------------------


def run_command(client: ExamClient, line: str) -> list[p.Message]:
    """Carry out one command and return the replies."""
    command, _, rest = line.strip().partition(" ")
    if command == "login":
        student_id, _, password = rest.partition(" ")
        return [client.login(student_id, password)]
    if command == "paper":
        return [client.paper()]
    if command == "save":
        question_id, _, text = rest.partition(" ")
        return [client.save(question_id, text)]
    if command == "resend":
        # Everything without an ACK, or the latest one to show DUPLICATE_OK.
        seqs = sorted(client.sent.keys() - client.acked) or sorted(client.sent)[-1:]
        return [client.request(client.sent[seq]) for seq in seqs]
    if command == "heartbeat":
        return [client.heartbeat()]
    if command == "submit":
        return [client.submit()]
    if command == "drop":
        client.drop()
        return []
    if command == "resume":
        return [client.resume()]
    raise ValueError(f"unknown command: {command!r}")


def describe(reply: p.Message) -> str:
    """One line for a reply, without the token and the long texts."""
    skip = {"type", "request", "token", "server_time"}
    parts = []
    for name, value in reply.items():
        if name == "paper":
            value = f"{len(value['questions'])} questions"
        if name not in skip and value is not None:
            parts.append(f"{name}={value}")
    return f"{reply['type']} {reply['request']}: {' '.join(parts)}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Small exam client for manual tests.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--run", metavar="COMMANDS", help="commands separated by ;")
    args = parser.parse_args()

    if args.run is None:
        print("commands: login, paper, save, resend, heartbeat, submit, drop, resume, quit")
        lines = iter(lambda: input("> "), "quit")
    else:
        lines = filter(str.strip, args.run.split(";"))

    failed = False
    try:
        client = ExamClient(args.host, args.port)
        for line in lines:
            try:
                for reply in run_command(client, line):
                    print(describe(reply))
                    failed |= reply["type"] == p.ERROR
            except (OSError, ValueError) as exc:
                print(f"failed: {exc}")
                failed = True
            except LostAnswerError as exc:
                print(f"LOST ANSWER: {exc}")
                failed = True
        client.close()
    except OSError as exc:
        print(f"cannot connect: {exc}", file=sys.stderr)
        return 1
    except EOFError:  # end of the input, like quit
        print()
    # Typed by hand, errors are often the point of the exercise.
    return int(failed and args.run is not None)


if __name__ == "__main__":
    sys.exit(main())
