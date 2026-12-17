"""One simulated student: a client that follows docs/PROTOCOL.md.

Owner: Member C

Design
------
Each student is one coroutine, so one process holds hundreds of them. It does what a real
exam client does, in this order: wait for its arrival time, connect, LOGIN, GET_PAPER,
then save an answer every 30 s (exam time) and send a HEARTBEAT when it has been quiet for
15 s. Near the end it saves once more and, if it is a submitter, sends SUBMIT. It keeps
resending what has no ACK until the grace window is over.

One request at a time. The protocol allows 8, but one is what a real client needs at 2
requests per minute, and it keeps the order rules simple: SAVE and SUBMIT are numbered,
wait in self._pending, and leave it in order, so SUBMIT is never sent while an earlier SAVE
still waits (docs/PROTOCOL.md, section 6).

Failures follow docs/PROTOCOL.md, section 13: a lost connection or a reply that does not
come within 10 s closes the connection; the student waits random(0, min(cap, 2 s x 2^n))
and reconnects with RESUME. Requests in held_seqs count as acknowledged; the rest are sent
again with their old seq. OVERLOADED and RATE_LIMITED are retried after retry_after_ms
plus the same random wait. After 10 attempts the student gives up and keeps its answers.

What is measured, in the log (JSON lines): the TCP setup time of every connection, the
latency of every reply, every retry, reconnect and timeout, and every acknowledged seq with
the hash of its content, which check.py compares with the database. Tokens are not
written, only a fingerprint: the logs are evidence and may be shared.

Roles are drawn once per student from the seed, so the same students are slow or
disconnect whatever the split across processes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import socket
import string
import struct
import time
from collections import Counter, deque
from dataclasses import dataclass
from typing import IO, Any

import protocol as p
from loadgen.config import Config
from store import _content_hash

# Anything that means: this connection is no longer usable.
NET_ERRORS = (OSError, asyncio.TimeoutError, p.FrameError)
RETRYABLE = frozenset({p.OVERLOADED, p.RATE_LIMITED})
_RESET_ON_CLOSE = struct.pack("ii", 1, 0)
_WORDS = string.ascii_lowercase + "     "


def fingerprint(token: str) -> str:
    """Identifies a session in the logs without revealing its token."""
    return hashlib.sha256(token.encode()).hexdigest()[:16]


def backoff_s(rng: random.Random, attempt: int, base: float, cap: float) -> float:
    """docs/PROTOCOL.md, section 13: random over the whole interval."""
    return rng.uniform(0, min(cap, base * 2**attempt))


@dataclass(frozen=True)
class Roles:
    slow: bool = False
    disconnects: int = 0
    submits: bool = True
    source_ip: str | None = None


class EventLog:
    """One JSON line per event, for the whole process."""

    def __init__(self, file: IO[str]) -> None:
        self._file = file

    def __call__(self, event: str, **fields: Any) -> None:
        self._file.write(json.dumps({"w": int(time.time() * 1000), "e": event, **fields}) + "\n")


class Student:
    def __init__(
        self,
        student_id: str,
        password: str,
        group: str,
        config: Config,
        roles: Roles,
        start_at: float,
        log: EventLog,
        stats: Counter,
    ) -> None:
        self.id = student_id
        self._password = password
        self._group = group
        self._config = config
        self.roles = roles
        self.start_at = start_at  # wall clock, seconds
        self._log = log
        self.stats = stats
        self._rng = random.Random(f"{config.seed}:{student_id}:behaviour")

        self._token: str | None = None
        self._seq = 0
        self._pending: dict[int, p.Message] = {}  # numbered requests without a reply yet
        self._acked: set[int] = set()
        self._finished: set[int] = set()  # acknowledged, or rejected with BAD_REQUEST
        self._questions: list[str] = []
        self._end: float | None = None  # exam end on the monotonic clock
        self._attempt = 0
        self._backoff_next = False  # set when a connection was lost
        self._dropped = False
        self.stopped: str | None = None

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._decoder = p.FrameDecoder(p.Direction.SERVER_TO_CLIENT)
        self._replies: deque = deque()
        self._abandoned: list[asyncio.StreamWriter] = []  # kept open on purpose
        self._last_sent = 0.0

    def _event(self, event: str, **fields: Any) -> None:
        self._log(event, s=self.id, g=self._group, **fields)

    # --- The exam ---------------------------------------------------------------------

    async def run(self) -> None:
        try:
            await asyncio.sleep(max(0.0, self.start_at - time.time()))
            if await self._ensure_session() and await self._get_paper():
                await self._exam()
                await self._finish()
        except Exception as exc:
            # Broad on purpose: one broken student must not stop the others. It is
            # counted, and the summary shows it.
            self.stats["crashed"] += 1
            self._event("crashed", error=repr(exc))
        finally:
            self._close()
            for writer in self._abandoned:
                writer.transport.abort()
            unacked = sorted(self._pending)
            self.stats["unacked_at_end"] += len(unacked)
            self._event(
                "done", acked=len(self._acked), unacked=unacked, stopped=self.stopped
            )

    def _remaining(self) -> float:
        return self._end - time.monotonic() if self._end is not None else float("inf")

    async def _exam(self) -> None:
        behaviour, scale = self._config.behaviour, self._config.time_scale
        heartbeat = behaviour.heartbeat_s / scale
        # The last SAVE comes at a random moment in the deadline window.
        final_offset = self._rng.uniform(0, self._config.deadline.window_s)
        now = time.monotonic()
        first_save = now + self._save_gap()
        cuts = sorted(
            now + self._rng.uniform(0, max(0.0, self._remaining() - final_offset))
            for _ in range(self.roles.disconnects)
        )
        next_save = first_save
        while not self.stopped:
            now = time.monotonic()
            final_at = self._end - final_offset  # _end is corrected by every reply
            # A planned disconnect first: a reply may have moved the end forward, and a
            # drop just before the deadline is a case that E5 must see.
            if cuts and now >= cuts[0]:
                cuts.pop(0)
                self._cut()
                if not await self._ensure_session():
                    return
            elif now >= final_at:
                return
            elif now >= next_save:
                self._add_save()
                if not await self._flush():
                    return
                next_save = time.monotonic() + self._save_gap()
            elif self._writer is not None and now - self._last_sent >= heartbeat:
                await self._heartbeat()
            else:
                wake = min(final_at, next_save, *cuts[:1])
                if self._writer is not None:
                    wake = min(wake, self._last_sent + heartbeat)
                await asyncio.sleep(max(0.0, wake - now))

    async def _finish(self) -> None:
        if self.stopped:
            return
        self._add_save()
        if self.roles.submits:
            self._add({"type": p.SUBMIT})
        # After the end, the server still takes what is on its way, for the grace window.
        left = self._remaining() + self._config.deadline.grace_s
        try:
            await asyncio.wait_for(self._flush(), timeout=max(0.1, left))
        except asyncio.TimeoutError:
            self.stopped = "grace window over"
            self._event("gave_up", why=self.stopped, unacked=sorted(self._pending))

    def _save_gap(self) -> float:
        behaviour = self._config.behaviour
        gap = behaviour.save_interval_s + self._rng.uniform(
            -behaviour.save_jitter_s, behaviour.save_jitter_s
        )
        return gap / self._config.time_scale

    def _add_save(self) -> None:
        behaviour = self._config.behaviour
        length = self._rng.randint(behaviour.answer_min_chars, behaviour.answer_max_chars)
        answer = "".join(self._rng.choice(_WORDS) for _ in range(length))
        self._add(
            {"type": p.SAVE, "question_id": self._rng.choice(self._questions), "answer": answer}
        )

    def _add(self, message: p.Message) -> None:
        self._seq += 1
        self._pending[self._seq] = {**message, "seq": self._seq}

    # --- Requests ---------------------------------------------------------------------

    async def _flush(self) -> bool:
        """Send the numbered requests in order until all have a reply."""
        while self._pending and not self.stopped:
            if not await self._ensure_session():
                return False
            if not self._pending:
                break  # RESUME's held_seqs covered the rest
            seq = next(iter(self._pending))
            message = {**self._pending[seq], "token": self._token}
            reply = await self._exchange(message)
            if reply is None:
                continue  # connection lost: _ensure_session reconnects
            if reply["type"] == p.ACK:
                self._acknowledge(seq, "reply")
                self._attempt = 0
                self._request_done()
            elif not await self._handle_error(reply, seq):
                return False
        return not self.stopped

    async def _get_paper(self) -> bool:
        while not self.stopped:
            if not await self._ensure_session():
                return False
            reply = await self._exchange({"type": p.GET_PAPER, "token": self._token})
            if reply is None:
                continue
            if reply["type"] == p.ACK:
                self._questions = [q["question_id"] for q in reply["paper"]["questions"]]
                self.stats["papers"] += 1
                self._attempt = 0
                self._request_done()
                return True
            if not await self._handle_error(reply, None):
                return False
        return False

    async def _heartbeat(self) -> None:
        reply = await self._exchange({"type": p.HEARTBEAT, "token": self._token})
        # Not retried: the next request does the same job.
        if reply is not None and reply["type"] == p.ERROR and reply["code"] not in RETRYABLE:
            await self._handle_error(reply, None)

    async def _handle_error(self, reply: p.Message, seq: int | None) -> bool:
        """React as section 13 says. Returns False if the student must stop."""
        code = reply["code"]
        self.stats[f"errors.{code}"] += 1
        not_started = code == p.EXAM_CLOSED and reply.get("reason") == p.NOT_STARTED
        if code in RETRYABLE or not_started:
            # Waiting for the start is not a failure, and may take long.
            self._attempt += not not_started
            if self._attempt > self._config.retry.max_attempts:
                return self._give_up(code)
            wait = reply.get("retry_after_ms", 0) / 1000
            if code in RETRYABLE:
                wait += self._backoff()
            self.stats["retries"] += 1
            self._event("retry", request=reply["request"], seq=seq, code=code, wait_ms=int(wait * 1000))
            if reply.get("close"):
                self._close()
            await asyncio.sleep(wait)
            return True
        if code in (p.BAD_REQUEST, p.BAD_FRAME):
            # Never sent again; the answer is reported as not saved.
            self._event("rejected", request=reply["request"], seq=seq, code=code, message=reply["message"])
            if seq is not None:
                self._pending.pop(seq, None)
                self._finished.add(seq)
            if code == p.BAD_FRAME or reply.get("close"):
                self._lose_connection()
            return True
        # AUTH_FAILED, INVALID_TOKEN, EXAM_CLOSED: a person would have to decide.
        self.stopped = code if code != p.EXAM_CLOSED else f"{code} {reply.get('reason')}"
        self.stats[f"stopped.{self.stopped}"] += 1
        self._event("stopped", why=self.stopped, unacked=sorted(self._pending))
        return False

    def _give_up(self, why: str) -> bool:
        self.stopped = f"gave up: {why}"
        self.stats["gave_up"] += 1
        self._event("gave_up", why=why, unacked=sorted(self._pending))
        return False

    def _backoff(self) -> float:
        retry = self._config.retry
        final = self._remaining() <= retry.final_phase_s
        return backoff_s(self._rng, self._attempt, retry.base_s, retry.final_cap_s if final else retry.cap_s)

    def _acknowledge(self, seq: int, how: str) -> None:
        message = self._pending.pop(seq)
        self._acked.add(seq)
        self._finished.add(seq)
        kind = message["type"]
        self.stats["saves_acked" if kind == p.SAVE else "submits_acked"] += 1
        content = _content_hash(kind, message.get("question_id"), message.get("answer"))
        self._event(
            "ack",
            tok=fingerprint(self._token),
            seq=seq,
            kind=kind,
            q=message.get("question_id"),
            h=content.hex(),
            via=how,
        )

    def _request_done(self) -> None:
        if self._config.connection.mode == "per_request":
            self._close()  # the client closes first, so TIME_WAIT is on our side

    # --- Sessions and connections -----------------------------------------------------

    async def _ensure_session(self) -> bool:
        """Connect and send LOGIN or RESUME, until it works or the attempts run out."""
        retry = self._config.retry
        while self._writer is None:
            if self.stopped:
                return False
            if self._attempt >= retry.max_attempts:
                return self._give_up("connect")
            if self._backoff_next:
                await asyncio.sleep(self._backoff())
            if not await self._open():
                self._attempt += 1
                self._backoff_next = True
                continue
            if self._token is None:
                request = {"type": p.LOGIN, "student_id": self.id, "credential": self._password}
            else:
                request = {"type": p.RESUME, "token": self._token, "last_seen_seq": self._last_seen()}
            reply = await self._exchange(request)
            if reply is None:
                self._attempt += 1
                continue
            if reply["type"] == p.ERROR:
                self._close()
                if not await self._handle_error(reply, None):
                    return False
                continue
            if request["type"] == p.LOGIN:
                self._token = reply["token"]
                self.stats["logins"] += 1
            else:
                self._resumed(reply)
            self._attempt = 0
            self._backoff_next = False
        return True

    def _resumed(self, reply: p.Message) -> None:
        held = set(reply["held_seqs"])
        lost = sorted(self._acked - held)
        if lost:
            # docs/PROTOCOL.md, section 10: this must never happen.
            self.stats["lost"] += len(lost)
            self._event("lost", tok=fingerprint(self._token), missing=lost)
        for seq in [seq for seq in self._pending if seq in held]:
            self._acknowledge(seq, "held")  # stored, but its ACK was lost
        if self._dropped:
            self._dropped = False
            self.stats["reconnects"] += 1
            self._event("reconnect", resent=sorted(self._pending))

    def _last_seen(self) -> int:
        seq = 0
        while seq + 1 in self._finished:
            seq += 1
        return seq

    async def _open(self) -> bool:
        config = self._config.connection
        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setblocking(False)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, int(config.tcp_nodelay))
        if self.roles.slow:
            # Before connecting: the window scale is agreed in the handshake.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self._config.slow.receive_buffer)
        started = time.perf_counter()
        try:
            if self.roles.source_ip:
                sock.bind((self.roles.source_ip, 0))
            target = (self._config.target.host, self._config.target.port)
            await asyncio.wait_for(loop.sock_connect(sock, target), config.connect_timeout_s)
        except NET_ERRORS as exc:
            sock.close()
            self.stats["connects_failed"] += 1
            self._event("connect", ok=False, error=type(exc).__name__, attempt=self._attempt)
            return False
        self.stats["connects"] += 1
        self._event("connect", ok=True, ms=round((time.perf_counter() - started) * 1000, 2))
        # A small reader buffer makes a slow student stop the server, as a real one does.
        limit = 4096 if self.roles.slow else 2**16
        self._reader, self._writer = await asyncio.open_connection(sock=sock, limit=limit)
        return True

    async def _exchange(self, message: p.Message) -> p.Message | None:
        """Send one request and wait for its reply. None if the connection failed."""
        timeout = self._config.connection.reply_timeout_s
        started = time.perf_counter()
        try:
            self._writer.write(p.encode(message))
            await asyncio.wait_for(self._writer.drain(), timeout)
            self._last_sent = time.monotonic()
            reply = await self._read_reply(timeout)
        except NET_ERRORS as exc:
            kind = "timeout" if isinstance(exc, asyncio.TimeoutError) else "net_error"
            self.stats[kind + "s"] += 1
            self._event(kind, request=message["type"], seq=message.get("seq"), error=type(exc).__name__)
            self._lose_connection()
            return None
        self._end = time.monotonic() + reply["remaining_ms"] / 1000
        self.stats[f"replies.{message['type']}"] += 1
        self._event(
            "reply",
            request=message["type"],
            seq=message.get("seq"),
            code=reply.get("code", reply["type"]),
            ms=round((time.perf_counter() - started) * 1000, 2),
        )
        return reply

    async def _read_reply(self, timeout: float) -> p.Message:
        # The timeout is for each read: a slow student downloading the paper makes
        # progress all the time and must not count as a failure.
        slow = self.roles.slow
        size = max(1, self._config.slow.read_bytes_per_s // 10) if slow else 2**16
        while not self._replies:
            data = await asyncio.wait_for(self._reader.read(size), timeout)
            if not data:
                raise ConnectionResetError("the server closed the connection")
            self._replies.extend(self._decoder.feed(data))
            if slow:
                await asyncio.sleep(0.1)
        return self._replies.popleft()

    def _cut(self) -> None:
        """A planned disconnect, without telling the server."""
        self.stats["disconnects"] += 1
        self._event("disconnect", mode=self._config.disconnect.mode)
        if self._writer is None:
            return
        if self._config.disconnect.mode == "abandon":
            # No FIN and no RST, as when the link goes down: the server learns of it only
            # through RESUME on the new connection.
            self._writer.transport.pause_reading()
            self._abandoned.append(self._writer)
            self._writer = None
        else:
            self._writer.get_extra_info("socket").setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, _RESET_ON_CLOSE
            )
        self._lose_connection()

    def _lose_connection(self) -> None:
        self._close(abort=True)
        self._dropped = self._token is not None
        self._backoff_next = True

    def _close(self, abort: bool = False) -> None:
        if self._writer is not None:
            if abort:
                self._writer.transport.abort()
            else:
                self._writer.close()
        self._reader = self._writer = None
        self._decoder = p.FrameDecoder(p.Direction.SERVER_TO_CLIENT)
        self._replies.clear()
