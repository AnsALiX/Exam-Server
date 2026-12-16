"""Exam rules: sessions, the exam timer, and what each request means.

Owner: Member A
Specification: docs/PROTOCOL.md, sections 4 to 10.

Design
------
ExamService takes one decoded request and returns one reply, plus actions for the
server such as "reset that other connection". It never touches a socket. All three
servers therefore apply exactly the same rules, and the rules can be tested
without a network. A server only moves bytes and carries out the actions.

Key invariant: an ACK for SAVE or SUBMIT is built only after the store has
returned, which means that the data is durable.

Why one lock per student: a LOGIN creates a session and then revokes the others. If
two LOGINs for one student ran at the same time, each could revoke the other, and
the student would be left with no valid session. A single lock for everyone would
also prevent that, but one disk flush would then hold up all other logins.

Why RESUME detaches the old connection before it reads held_seqs: a save on the old
connection may still be on its way to the disk. If the list were read first, that
save could be stored a moment later. The client would not see it in the list and
would resend it for nothing. Detaching first makes the list final.

Why the duplicate check comes before the exam-open check: a save may be stored just
before the deadline while its ACK is lost. The retry arrives after the deadline.
Answering EXAM_CLOSED would tell the student that a stored answer was lost.

Why tokens are 128 random bits: a token replaces the password for the rest of the
exam. With 2^128 possible values, guessing one of 2,000 valid tokens is hopeless at
any request rate. They come from the secrets module, because the output of random
can be predicted.

Lock order, to rule out deadlocks: student lock, then a connection's write lock,
then the short internal locks. Code that holds a write lock never waits for a
student lock.

How a server uses this module
-----------------------------
- Create one ConnState per accepted connection, and call disconnected() when it
  ends, for whatever reason.
- Pass the requests of one connection to handle() one at a time and in order.
- Carry out actions on other connections first, then send the reply, then close
  this connection if the result says so.
- Process FrameError.messages before calling handle_frame_error().
- Call paper_sent() once a GET_PAPER reply is completely written.
- Send HandlerResult.to_bytes(), not a fresh encoding of the reply.
- Call disconnected() only after the last handle() of that connection returned.
- Call finalize() once when the grace window has ended. It waits for requests in
  progress, so an asyncio server must use asyncio.to_thread(service.finalize).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol

import protocol as p
from protocol import Message
from store import AnswerStore, Result, StoreError

log = logging.getLogger(__name__)

# The 3rd AUTH_FAILED or INVALID_TOKEN on a connection closes it (spec section 5).
MAX_FAILURES = 3


@dataclass(frozen=True)
class ExamConfig:
    """Settings of one exam. Times are in milliseconds since 1970 (UTC)."""

    exam_start: int
    exam_end: int
    paper_path: str = "data/paper_small.json"
    credentials_path: str = "data/credentials.db.json"
    grace_ms: int = 15_000
    # How long a client may still confirm what was stored, after the grace window.
    token_extra_ms: int = 600_000
    # Suggested wait after a storage failure, and after a second GET_PAPER.
    retry_after_ms: int = 1_000
    # How long finalize() waits for requests that are still in progress.
    drain_timeout_ms: int = 30_000
    # Threads for handle_async(). A group commit cannot be larger than this.
    workers: int = 128
    # BAD_REQUEST replies on one connection. The next one becomes a BAD_FRAME that
    # closes it: a correct client never gets this far, and the connection would
    # otherwise stay useful to an attacker for ever.
    max_bad_requests: int = 20
    # Successful LOGINs of one student within the window. Each one writes to the
    # disk, and the limits per address do not slow down a client that can log in.
    max_logins: int = 3
    login_window_ms: int = 60_000
    # From this long before exam_end until the grace window has ended, refused clients
    # are asked to wait only a short time: a longer wait could miss the deadline.
    # limits.py uses this period as well.
    final_phase_ms: int = 60_000
    final_login_retry_ms: int = 5_000

    def __post_init__(self) -> None:
        if self.exam_end <= self.exam_start:
            raise ValueError("exam_end must be after exam_start")

    @property
    def grace_end(self) -> int:
        return self.exam_end + self.grace_ms

    def in_final_phase(self, now: int) -> bool:
        return self.exam_end - self.final_phase_ms <= now < self.grace_end

    @property
    def token_end(self) -> int:
        return self.grace_end + self.token_extra_ms


def system_clock() -> int:
    """Current time in milliseconds. Tests pass a fake clock instead."""
    return time.time_ns() // 1_000_000


# --- Credentials (spec section 10) --------------------------------------------


def hash_credential(salt: bytes, credential: str) -> bytes:
    """Hash one credential. Also used by scripts/gen_credentials.py.

    A single SHA-256 is fast enough for 2,000 logins in 10 s. It is safe only
    because the test credentials are long and random. Passwords chosen by people
    would need argon2 or bcrypt.
    """
    return hashlib.sha256(salt + credential.encode("utf-8")).digest()


class Credentials:
    """Salted hashes of all students, held in memory."""

    def __init__(self, path: str) -> None:
        with open(path, encoding="utf-8") as file:
            students = json.load(file)["students"]
        self._records = {
            student_id: (bytes.fromhex(record["salt"]), bytes.fromhex(record["hash"]))
            for student_id, record in students.items()
        }
        # Compared against when the ID is unknown; nothing hashes to it.
        self._nobody = (secrets.token_bytes(16), bytes(32))

    def verify(self, student_id: str, credential: str) -> bool:
        # An unknown ID goes through the same steps as a known one. An early
        # return would be measurably faster and reveal which IDs exist.
        salt, expected = self._records.get(student_id, self._nobody)
        # compare_digest takes the same time wherever the first difference is.
        return hmac.compare_digest(hash_credential(salt, credential), expected)


# --- Paper (spec sections 2 and 4) --------------------------------------------


def load_paper(path: str) -> tuple[Message, frozenset[str]]:
    """Load the paper and return it with its question IDs.

    Raises ValueError if it is unusable, so that the server does not start.
    """
    with open(path, encoding="utf-8") as file:
        paper = json.load(file)
    ids = [question["question_id"] for question in paper["questions"]]
    if not ids or len(set(ids)) != len(ids):
        raise ValueError(f"{path}: question IDs must be present and unique")
    for question_id in ids:
        if not isinstance(question_id, str) or not 1 <= len(question_id) <= 32:
            raise ValueError(f"{path}: bad question ID {question_id!r}")

    # Build the largest possible reply once. An emoji takes 4 bytes, the most that
    # any character needs. Finding out during the exam would be too late.
    longest = "\U0001f600" * p.MAX_ANSWER_CHARS
    reply = p.make_ack(
        p.GET_PAPER,
        None,
        p.MAX_SEQ,
        p.MAX_SEQ,
        paper=paper,
        saved_answers=dict.fromkeys(ids, longest),
    )
    try:
        p.encode(reply)
    except p.EncodeError as exc:
        raise ValueError(f"{path}: paper and answers do not fit a frame: {exc}") from exc
    return paper, frozenset(ids)


# --- Connections, actions and results -----------------------------------------


@dataclass(eq=False)  # compared and hashed by identity
class ConnState:
    """What the service knows about one connection."""

    ip: str
    # For the server's own use, for example its socket or stream writer.
    transport: Any = None

    # The rest belongs to ExamService.
    token: str | None = None
    student_id: str | None = None
    failures: int = 0
    bad_requests: int = 0
    submitted: bool = False
    paper_in_flight: bool = False
    # Set once another connection took over, or this one ended. It is never reset.
    detached: bool = False
    # Held while a SAVE or SUBMIT is checked and stored, and by nothing else.
    write_lock: threading.Lock = field(default_factory=threading.Lock)


class ActionKind(Enum):
    """What a server must do to a connection."""

    # After sending the reply: wait up to 1 s for the client to close, then close.
    CLOSE_THIS = "close_this"
    # Stop reading conn, finish sending its replies, send message, then close it
    # like CLOSE_THIS.
    CLOSE_OTHER = "close_other"
    # Stop reading conn and reset it (RST).
    RST_OTHER = "rst_other"


@dataclass(frozen=True)
class Action:
    """One instruction for the server. The connection may already be gone."""

    kind: ActionKind
    conn: ConnState
    message: Message | None = None


@dataclass(frozen=True)
class HandlerResult:
    """reply is None only if the connection was taken over: then send nothing."""

    reply: Message | None
    actions: tuple[Action, ...] = ()
    # Set if the reply was encoded in advance, which only GET_PAPER does.
    frame: bytes | None = None

    def to_bytes(self) -> bytes:
        """Return the frame to send. Call it only if there is a reply."""
        return p.encode(self.reply) if self.frame is None else self.frame


# --- Limits hook (spec section 14) --------------------------------------------


@dataclass(frozen=True)
class Rejection:
    """Why the limits refuse a request. code is RATE_LIMITED or OVERLOADED."""

    code: str
    retry_after_ms: int
    close: bool
    message: str = "too many requests"


class Limits(Protocol):
    """Interface that limits.py (Member B) implements.

    Before login, conn.token is None and conn.ip identifies the client. After
    login, conn.token does. Methods must return quickly: handle_async() calls them
    on the event loop for HEARTBEAT.
    """

    def admit(self, conn: ConnState, request_type: str) -> Rejection | None:
        """Accept (None) or refuse a request."""

    def release(self, conn: ConnState, request_type: str) -> None:
        """An admitted request has finished. Called exactly once for each."""

    def count_rejected(self, conn: ConnState) -> None:
        """A request was refused before admit(). It still counts towards the rate."""


class NoLimits:
    """Default: accept everything."""

    def admit(self, conn: ConnState, request_type: str) -> Rejection | None:
        return None

    def release(self, conn: ConnState, request_type: str) -> None:
        return None

    def count_rejected(self, conn: ConnState) -> None:
        return None


# --- The service --------------------------------------------------------------


class ExamService:
    """Applies the exam rules. Safe to call from many threads."""

    def __init__(
        self,
        config: ExamConfig,
        store: AnswerStore,
        limits: Limits | None = None,
        clock: Callable[[], int] = system_clock,
    ) -> None:
        self._config = config
        self._store = store
        self._limits = NoLimits() if limits is None else limits
        self._clock = clock
        self._credentials = Credentials(config.credentials_path)
        self._paper, self._question_ids = load_paper(config.paper_path)
        # Encoded once for everyone; see _get_paper().
        self._paper_json = p.to_json(self._paper)

        # Guards the three dictionaries. Never held while waiting for anything.
        self._registry_lock = threading.Lock()
        # Entries are made only after a valid credential or token, so the number
        # of students limits their size and strangers cannot make them grow.
        self._student_locks: dict[str, threading.Lock] = {}
        self._active: dict[str, ConnState] = {}
        self._last_ip: dict[str, str] = {}
        # Times of the latest logins. Each entry is guarded by its student's lock.
        self._logins: dict[str, deque[int]] = {}

        # Counts the requests that arrived in time and are not finished, so that
        # finalize() can wait for them.
        self._drain = threading.Condition()
        self._in_time = 0
        self._finalized = False

        # Starts threads only when handle_async() needs them.
        self._executor = ThreadPoolExecutor(config.workers, "exam-service")
        self._handlers = {
            p.LOGIN: self._login,
            p.RESUME: self._resume,
            p.GET_PAPER: self._get_paper,
            p.HEARTBEAT: self._heartbeat,
            p.SAVE: self._save_or_submit,
            p.SUBMIT: self._save_or_submit,
        }

    # --- Called by the server -------------------------------------------------

    def handle(
        self, conn: ConnState, message: Message, arrived_at: int | None = None
    ) -> HandlerResult:
        """Process one request and return its reply. Blocks while data is stored.

        arrived_at is when the complete frame arrived; by default, now. The grace
        window is judged by it, so that a request is not refused because the
        server itself was slow.
        """
        if arrived_at is None:
            arrived_at = self._clock()
        counted = self._request_arrived(arrived_at)
        try:
            return self._handle(conn, message, arrived_at)
        finally:
            self._request_finished(counted)

    def _handle(
        self, conn: ConnState, message: Message, arrived_at: int
    ) -> HandlerResult:
        if conn.detached:
            return HandlerResult(None)

        request_type = message["type"]
        try:
            p.validate_request(message, None)  # question_id comes later
        except p.RequestError as exc:
            self._limits.count_rejected(conn)
            return self._bad_request(conn, message, str(exc))

        if request_type in (p.LOGIN, p.RESUME):
            if conn.token is not None:
                self._limits.count_rejected(conn)
                return self._bad_request(
                    conn, message, "this connection already has a session"
                )
        elif message["token"] != conn.token or arrived_at >= self._config.token_end:
            # conn.token is None before LOGIN or RESUME, so this also enforces
            # that one of them comes first.
            self._limits.count_rejected(conn)
            return self._failure(conn, message, p.INVALID_TOKEN, "token is not valid")

        rejection = self._limits.admit(conn, request_type)
        if rejection is not None:
            return self.reject(conn, rejection, message)
        # Filled by the handler. Kept here so that a takeover that already
        # happened is reported even if the store fails afterwards.
        actions: list[Action] = []
        try:
            return self._handlers[request_type](conn, message, arrived_at, actions)
        except StoreError as exc:
            log.error("%s not stored: %s", request_type, exc)
            return self._error(
                message,
                p.OVERLOADED,
                "storage is not available, retry later",
                actions=actions,
                retry_after_ms=self._config.retry_after_ms,
            )
        finally:
            self._limits.release(conn, request_type)

    async def handle_async(
        self, conn: ConnState, message: Message, arrived_at: int | None = None
    ) -> HandlerResult:
        """handle() for the asyncio server: never blocks the event loop.

        The whole call runs in a worker thread, so both kinds of server execute
        the same code.
        """
        if arrived_at is None:
            # Taken now and not in the worker, which may start later.
            arrived_at = self._clock()
        if message["type"] == p.HEARTBEAT:
            # Needs no storage. Waiting for a worker behind many saves could make
            # a healthy client look dead.
            return self.handle(conn, message, arrived_at)
        # Counted from now on and not from when a worker is free. Otherwise
        # finalize() could overlook a request that is still waiting for one.
        counted = self._request_arrived(arrived_at)
        try:
            future = self._executor.submit(self._handle, conn, message, arrived_at)
        except RuntimeError:  # close() was called
            self._request_finished(counted)
            raise
        future.add_done_callback(lambda _: self._request_finished(counted))
        # shield: if the waiting task is cancelled, the request is still processed.
        return await asyncio.shield(asyncio.wrap_future(future))

    def handle_frame_error(self, conn: ConnState, error: p.FrameError) -> HandlerResult:
        """Reply to a corrupted stream. Process error.messages first."""
        self._limits.count_rejected(conn)
        return self._error(None, p.BAD_FRAME, str(error), close_conn=conn)

    def reject(
        self, conn: ConnState, rejection: Rejection, message: Message | None = None
    ) -> HandlerResult:
        """Reply for a refused request, or with message=None a refused connection."""
        return self._error(
            message,
            rejection.code,
            rejection.message,
            close_conn=conn if rejection.close else None,
            retry_after_ms=rejection.retry_after_ms,
        )

    def paper_sent(self, conn: ConnState) -> None:
        """The reply to GET_PAPER is completely written; allow another one."""
        conn.paper_in_flight = False

    def active_sessions(self) -> int:
        """Number of sessions with an open connection, for metrics.py."""
        with self._registry_lock:
            return len(self._active)

    def disconnected(self, conn: ConnState) -> None:
        """The connection ended. The session stays valid for RESUME."""
        with self._registry_lock:
            conn.detached = True
            # Another connection may already have taken its place.
            if self._active.get(conn.student_id) is conn:
                del self._active[conn.student_id]

    def finalize(self) -> int:
        """Make the stored answers final for all who did not submit.

        Call once when the grace window has ended, also after a restart. First
        waits, for at most drain_timeout_ms, until every request that arrived in
        time is finished. handle() returns only after the commit, so the store's
        queue holds none of their writes by then. Returns the number of students.
        If it raises StoreError, call it again.
        """
        now = self._clock()
        if now < self._config.grace_end:
            raise ValueError("the grace window has not ended yet")
        with self._drain:
            # Requests that arrive from now on are refused because of their arrival
            # time, so this number can only fall.
            drained = self._drain.wait_for(
                lambda: self._in_time == 0, self._config.drain_timeout_ms / 1000
            )
            if not drained:
                # The exam cannot stay open for ever. These requests are not
                # refused: see _finalize_again().
                log.critical(
                    "finalizing although %d request(s) are still in progress after "
                    "%d ms",
                    self._in_time,
                    self._config.drain_timeout_ms,
                )
            # Set under the same lock, so that every request either was waited for
            # or sees this flag.
            self._finalized = True
        count = self._store.finalize_unsubmitted(now)
        log.info("exam finalized: %d student(s) submitted automatically", count)
        return count

    def close(self) -> None:
        """Finish the calls in progress. The store is closed by its owner."""
        self._executor.shutdown()

    # --- LOGIN and RESUME -----------------------------------------------------

    def _login(
        self, conn: ConnState, message: Message, arrived_at: int, actions: list[Action]
    ) -> HandlerResult:
        student_id = message["student_id"]
        if not self._credentials.verify(student_id, message["credential"]):
            # The same text for a wrong ID and a wrong credential.
            return self._failure(
                conn, message, p.AUTH_FAILED, "wrong student ID or credential"
            )

        with self._student_lock(student_id):
            # Checked before touching the old connection, so that a refused LOGIN
            # changes nothing.
            if self._store.is_submitted(student_id):
                return self._closed(message, p.SUBMITTED)
            if arrived_at >= self._config.grace_end:
                return self._closed(message, p.ENDED)

            wait_ms = self._login_wait_ms(student_id)
            if wait_ms > 0:
                # Closes, like every RATE_LIMITED before login. The connection gets
                # no token, so limits.py does not refund its address either.
                return self._error(
                    message,
                    p.RATE_LIMITED,
                    "too many logins, retry later",
                    close_conn=conn,
                    retry_after_ms=wait_ms,
                )

            # Until the new session exists, the old token stays valid. If the store
            # fails now, a reset lets the old client come back with RESUME.
            old = self._take_over(student_id, actions)
            # A SUBMIT may have been in progress on the old connection.
            if self._store.is_submitted(student_id):
                return self._closed(message, p.SUBMITTED, actions)

            token = secrets.token_hex(16)
            self._store.create_session(token, student_id)
            self._logins[student_id].append(self._clock())
            revoked = self._store.revoke_sessions(student_id, token)
            if revoked:
                log.warning(
                    "second login: student %s at %d from %s, previous address %s",
                    student_id,
                    arrived_at,
                    conn.ip,
                    self._last_ip.get(student_id, "unknown (before a restart)"),
                )
            if old is not None:
                # Its token is revoked now, so tell that client instead of
                # resetting it. It must not log in again by itself.
                replaced = self._error(
                    None, p.INVALID_TOKEN, "replaced by a newer login", close_conn=old
                )
                actions[:] = [Action(ActionKind.CLOSE_OTHER, old, replaced.reply)]
            self._attach(conn, token, student_id, submitted=False)
            return self._ack(
                message, actions, token=token, exam_end=self._config.exam_end
            )

    def _resume(
        self, conn: ConnState, message: Message, arrived_at: int, actions: list[Action]
    ) -> HandlerResult:
        token = message["token"]
        # From the store and not from memory, so it also works after a restart.
        session = self._store.get_session(token)
        if session is None or arrived_at >= self._config.token_end:
            return self._failure(conn, message, p.INVALID_TOKEN, "token is not valid")

        student_id = session.student_id
        with self._student_lock(student_id):
            # Read again: a LOGIN may have revoked it while we waited for the lock.
            if self._store.get_session(token).revoked_at is not None:
                return self._failure(
                    conn, message, p.INVALID_TOKEN, "token is not valid"
                )
            # The order matters; see the header. After this line no further write
            # can be added to the session, so what follows is complete.
            self._take_over(student_id, actions)
            held_seqs = self._store.held_seqs(token)
            # Logs CRITICAL if an acknowledged answer is missing. The client still
            # gets its reply: it can resend what it kept.
            self._store.verify_no_loss(token, message["last_seen_seq"])
            submitted = self._store.is_submitted(student_id)
            self._attach(conn, token, student_id, submitted)
            return self._ack(
                message,
                actions,
                exam_end=self._config.exam_end,
                held_seqs=held_seqs,
                submitted=submitted,
            )

    def _login_wait_ms(self, student_id: str) -> int:
        """Return how long the student must wait to log in again; 0 if not at all."""
        now, window = self._clock(), self._config.login_window_ms
        times = self._logins.setdefault(student_id, deque())
        # A time in the future means that the server's clock was set back. Drop it,
        # or the student could be locked out for that long.
        while times and not 0 <= now - times[0] < window:
            times.popleft()
        if len(times) < self._config.max_logins:
            return 0
        wait_ms = times[0] + window - now
        if self._config.in_final_phase(now):
            # Shorter than the real wait, so a client that returns on time may be
            # refused again. It must not give up until after the deadline, though.
            return min(wait_ms, self._config.final_login_retry_ms)
        return wait_ms

    def _student_lock(self, student_id: str) -> threading.Lock:
        with self._registry_lock:
            return self._student_locks.setdefault(student_id, threading.Lock())

    def _take_over(self, student_id: str, actions: list[Action]) -> ConnState | None:
        """Detach the student's current connection and wait for its last write."""
        with self._registry_lock:
            old = self._active.pop(student_id, None)
            if old is None:
                return None
            # First the flag, then the lock: a request that has not started yet
            # sees the flag and does nothing.
            old.detached = True
        actions.append(Action(ActionKind.RST_OTHER, old))
        with old.write_lock:
            # Nothing to do inside: getting the lock means that the write that was
            # in progress has finished.
            return old

    def _attach(
        self, conn: ConnState, token: str, student_id: str, submitted: bool
    ) -> None:
        conn.token = token
        conn.student_id = student_id
        conn.submitted = submitted
        with self._registry_lock:
            self._last_ip[student_id] = conn.ip
            # The client may have disconnected in the meantime. Registering it now
            # would keep a dead connection in memory.
            if not conn.detached:
                self._active[student_id] = conn

    # --- Requests of a session ------------------------------------------------

    def _heartbeat(
        self, conn: ConnState, message: Message, arrived_at: int, actions: list[Action]
    ) -> HandlerResult:
        return self._ack(message)

    def _get_paper(
        self, conn: ConnState, message: Message, arrived_at: int, actions: list[Action]
    ) -> HandlerResult:
        reason = self._closed_reason(conn, arrived_at)
        if reason is not None:
            return self._closed(message, reason)
        if conn.paper_in_flight:
            # Each copy may take 2.5 MiB of memory until the client has read it.
            return self._error(
                message,
                p.RATE_LIMITED,
                "the paper is already being sent",
                retry_after_ms=self._config.retry_after_ms,
            )
        answers = self._store.saved_answers(conn.student_id)
        conn.paper_in_flight = True
        reply = self._ack(message, saved_answers=answers).reply
        # Only the answers differ between students, so only they are encoded here.
        # This also happens in a worker thread and not on the event loop.
        frame = p.encode_with_json_field(reply, "paper", self._paper_json)
        return HandlerResult({**reply, "paper": self._paper}, frame=frame)

    def _save_or_submit(
        self, conn: ConnState, message: Message, arrived_at: int, actions: list[Action]
    ) -> HandlerResult:
        try:
            p.check_question_id(message, self._question_ids)
        except p.RequestError as exc:
            return self._bad_request(conn, message, str(exc))

        with conn.write_lock:
            # Checked under the lock: a takeover sets the flag and then waits for
            # the lock, so no write can start after the takeover.
            if conn.detached:
                return HandlerResult(None)
            reason = self._closed_reason(conn, arrived_at)
            if reason is not None:
                return self._answer_when_closed(conn, message, reason)
            # Finds duplicates by itself, so no separate check is needed here.
            late = arrived_at >= self._config.exam_end
            result = self._store_request(message, late)
            if self._finalized:
                self._finalize_again()

            if result is Result.CONFLICT:
                return self._conflict(conn, message)
            if message["type"] == p.SUBMIT:
                conn.submitted = True
            if late:
                log.warning(
                    "late %s: student %s, seq %d, arrived %d ms after the end",
                    message["type"],
                    conn.student_id,
                    message["seq"],
                    arrived_at - self._config.exam_end,
                )
        return self._stored(message, result)

    def _store_request(self, message: Message, late: bool) -> Result:
        if message["type"] == p.SUBMIT:
            return self._store.submit(message["token"], message["seq"], late)
        return self._store.save(
            message["token"],
            message["seq"],
            message["question_id"],
            message["answer"],
            late,
        )

    def _answer_when_closed(
        self, conn: ConnState, message: Message, reason: str
    ) -> HandlerResult:
        """Nothing new is stored, but a retry of something stored is confirmed."""
        result = self._store.find_duplicate(
            message["token"],
            message["seq"],
            message["type"],
            message.get("question_id"),
            message.get("answer"),
        )
        if result is None:
            return self._closed(message, reason)
        if result is Result.CONFLICT:
            return self._conflict(conn, message)
        return self._stored(message, result)

    def _closed_reason(self, conn: ConnState, arrived_at: int) -> str | None:
        if conn.submitted:
            return p.SUBMITTED
        if arrived_at < self._config.exam_start:
            return p.NOT_STARTED
        if arrived_at >= self._config.grace_end:
            return p.ENDED
        return None

    def _request_arrived(self, arrived_at: int) -> bool:
        """Count a request that finalize() must wait for; return whether it does."""
        if arrived_at >= self._config.grace_end:
            return False
        with self._drain:
            self._in_time += 1
        return True

    def _request_finished(self, counted: bool) -> None:
        if counted:
            with self._drain:
                self._in_time -= 1
                self._drain.notify_all()

    def _finalize_again(self) -> None:
        """Include a request that arrived in time but was stored after finalize().

        Possible after a drain timeout, or if the server passed the request on very
        late. It must not be refused, because the student was in time. Finalizing
        again marks the student if this was their first answer.
        """
        try:
            self._store.finalize_unsubmitted(self._clock())
        except StoreError as exc:
            # The answer itself is stored, so it is still acknowledged.
            log.critical("finalize() must be called again: %s", exc)

    # --- Building replies -----------------------------------------------------

    def _times(self) -> tuple[int, int]:
        now = self._clock()
        return self._config.exam_end - now, now

    def _ack(
        self, message: Message, actions: list[Action] | None = None, **extra: Any
    ) -> HandlerResult:
        reply = p.make_ack(message["type"], _seq_of(message), *self._times(), **extra)
        return HandlerResult(reply, tuple(actions or ()))

    def _stored(self, message: Message, result: Result) -> HandlerResult:
        if result is Result.DUPLICATE_OK:
            return self._ack(message, code=p.DUPLICATE_OK)
        return self._ack(message)

    def _error(
        self,
        message: Message | None,
        code: str,
        text: str,
        close_conn: ConnState | None = None,
        actions: list[Action] | None = None,
        **extra: Any,
    ) -> HandlerResult:
        """Build an ERROR. Passing close_conn also closes that connection."""
        reply = p.make_error(
            None if message is None else message["type"],
            None if message is None else _seq_of(message),
            *self._times(),
            code,
            text,
            close_conn is not None,
            **extra,
        )
        all_actions = list(actions or ())
        if close_conn is not None:
            all_actions.append(Action(ActionKind.CLOSE_THIS, close_conn))
        return HandlerResult(reply, tuple(all_actions))

    def _failure(
        self, conn: ConnState, message: Message, code: str, text: str
    ) -> HandlerResult:
        """AUTH_FAILED and INVALID_TOKEN share one counter for each connection."""
        conn.failures += 1
        close = conn.failures >= MAX_FAILURES
        return self._error(message, code, text, close_conn=conn if close else None)

    def _bad_request(
        self, conn: ConnState, message: Message, text: str
    ) -> HandlerResult:
        """BAD_REQUEST, or BAD_FRAME and close if this connection had too many."""
        conn.bad_requests += 1
        if conn.bad_requests > self._config.max_bad_requests:
            # Still names the request, so the client knows which one was refused.
            return self._error(
                message, p.BAD_FRAME, "too many invalid requests", close_conn=conn
            )
        return self._error(message, p.BAD_REQUEST, text)

    def _conflict(self, conn: ConnState, message: Message) -> HandlerResult:
        return self._bad_request(
            conn, message, "seq was already used with different content"
        )

    def _closed(
        self, message: Message, reason: str, actions: list[Action] | None = None
    ) -> HandlerResult:
        extra: dict[str, Any] = {"reason": reason}
        if reason == p.NOT_STARTED:
            extra["retry_after_ms"] = max(0, self._config.exam_start - self._clock())
        return self._error(
            message, p.EXAM_CLOSED, f"exam closed: {reason}", actions=actions, **extra
        )


def _seq_of(message: Message) -> int | None:
    """The seq to repeat in a reply, or None if there is no usable one."""
    if message["type"] not in (p.SAVE, p.SUBMIT):
        return None
    seq = message.get("seq")
    # A BAD_REQUEST may carry anything here, even a large object. Do not send it
    # back.
    if isinstance(seq, int) and not isinstance(seq, bool) and 1 <= seq <= p.MAX_SEQ:
        return seq
    return None
