"""Limits that keep the server usable under overload and abuse.

Owner: Member B
Specification: docs/PROTOCOL.md, sections 1, 5, 11, 12 and 14.

Design
------
ServerLimits decides whether a connection or request is accepted. It implements the
hook that session.py calls (admit, release, count_rejected), plus a few calls that
the servers make themselves. It never touches a socket and never waits. All three
servers therefore apply the same limits, and tests can use a fake clock.

Why per IP before login, but per token after it: up to 1,000 students in the campus
lab share one address behind NAT. A limit per address that is strict enough to stop
an abuser would also lock out the lab. Before login the address is all we know, so
the limit is per address but generous, and it ends at login. After login the token
identifies one student, so an abuser only slows down themselves.

Why 100 new connections per second: 1,000 lab students logging in over 10 s make 100
per second. The burst of 200 absorbs uneven arrivals.

Why a successful LOGIN or RESUME returns the token it used: after a server restart a
whole lab reconnects within seconds, and near the deadline it cannot wait. A client
that proves who it is therefore costs its address nothing in the end. Its address is
limited only by the 200 connections that are not logged in yet. Connections that fail
or stay silent return nothing, so a flood still empties the bucket.

Why token buckets: a bucket allows a short burst but enforces the average rate, and
needs only two numbers per entry. A counter that restarts every second would allow
twice the limit around the moment of the restart.

Why refused clients get different waiting times: if 700 clients were all told "10 ms",
they would return together and be refused again. Each refusal therefore promises the
next free place in the queue (see RetryQueue).

Why requests are counted when they arrive: session.py handles the requests of one
connection one after the other, and the asyncio server has only 128 workers. admit()
alone would never see a 9th waiting request, or 2,000 in progress. request_arrived()
counts them and remembers the verdict. admit() delivers it later, which keeps the
order of checks and replies that the spec demands.

Why waiting times are at most 1 s near the deadline: in the last 60 s and in the grace
window, a longer wait could cost a student their last answers.

Memory: an entry is kept only while it matters. An idle one is removed once its bucket
is full again, because a new entry would be identical. There are also at most
max_idle_entries idle ones per table. At that cap the entry idle for longest is dropped.
Its client gets a fresh burst, which is harmless next to the global limits. The
alternative, refusing unknown addresses, would let an attacker with many addresses
lock out every student.

Out of scope: SYN floods. They fill the kernel's queue before accept() returns, so no
code here runs. SYN cookies in the kernel handle them (E7). For the same reason a
spoofed address never gets here: its handshake cannot complete. The tables can only be
filled by clients that really own many addresses.

Known weakness: an attacker inside the lab shares its address and can use up its
login allowance. That delays new logins from the lab. Students who are logged in are
not affected. E7 measures this. A client with a valid login gets its token back every
time, so it is session.py that limits how often one student can log in.

How a server uses this module
-----------------------------
    limits = ServerLimits(LimitsConfig(), exam_config, metrics)
    service = ExamService(exam_config, store, limits)

- connection_opened() after every accept(). If it returns a Rejection, send
  service.reject(conn, rejection) and close. Process no requests of that connection.
- request_arrived() for each complete frame, in order, before handle().
- request_replied() once the reply is written, or if there was none.
- Stop reading from a connection while more than max_requests_per_connection of its
  requests are waiting. Otherwise its refused requests would use memory without limit.
- enter_close_wait() before waiting for the client to close first. If it returns
  False, reset the connection instead.
- connection_closed() exactly when the socket is closed, for refused connections too,
  and after the last handle() of that connection returned.
- Use TimeoutPolicy.next_deadline() for all receiving timeouts.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, fields

import protocol as p
from metrics import Metrics
from session import ConnState, ExamConfig, Rejection, system_clock

log = logging.getLogger(__name__)


# --- Settings -----------------------------------------------------------------


def _require_positive(settings: object) -> None:
    for field in fields(settings):
        if not getattr(settings, field.name) > 0:
            raise ValueError(f"{field.name} must be above 0")


@dataclass(frozen=True)
class LimitsConfig:
    """Defaults from the spec, sections 1, 12 and 14, unless noted.

    "One connection per token" is not a setting. It is a rule of the protocol, and
    session.py enforces it: RESUME detaches the old connection, and LOGIN always
    makes a new token.
    """

    max_connections: int = 2_500
    max_in_flight: int = 2_000
    max_close_wait: int = 200
    max_requests_per_connection: int = 8
    # Before LOGIN or RESUME, for each IP address.
    ip_connections_per_second: float = 100
    ip_burst: int = 200
    ip_max_not_logged_in: int = 200
    # After it, for each token.
    token_requests_per_second: float = 5
    token_burst: int = 20

    # Not in the spec. Waiting time when the whole server is full: it starts at the
    # minimum (the spec's example uses 2 s) and grows so that this many clients per
    # second are asked to return.
    overload_retry_ms: int = 2_000
    overload_returns_per_second: float = 1_000
    # Longest wait we ever ask for. It limits how far an attacker can push back others
    # at the same address, and it is well below the 15 s grace window.
    max_retry_ms: int = 5_000
    # The same near the deadline, see ExamConfig.in_final_phase().
    final_max_retry_ms: int = 1_000
    # Idle addresses, and idle tokens, that are remembered.
    max_idle_entries: int = 10_000

    def __post_init__(self) -> None:
        _require_positive(self)
        if self.overload_retry_ms > self.max_retry_ms:
            raise ValueError("overload_retry_ms must not be above max_retry_ms")


@dataclass(frozen=True)
class TimeoutPolicy:
    """Timeouts for the servers, in seconds (spec sections 11 and 12).

    They are also the defence against slow clients. There is no minimum number of
    bytes per second: the total time for a frame already limits a slow sender, and a
    rate would punish students with a bad mobile link.
    """

    first_frame: float = 10
    read: float = 10
    idle: float = 45
    write: float = 30
    close_wait: float = 1

    def __post_init__(self) -> None:
        _require_positive(self)

    def next_deadline(
        self,
        opened_at: float,
        last_frame_at: float | None,
        frame_started_at: float | None,
    ) -> tuple[float, str]:
        """Return when to give up receiving, and which of metrics.TIMEOUTS that is.

        last_frame_at is None until a LOGIN or RESUME is complete. frame_started_at
        is when the first byte of an incomplete frame arrived, or None. Never move it
        when more bytes arrive: a client sending one byte every 9 s could otherwise
        stay for ever.
        """
        if last_frame_at is None:
            deadlines = [(opened_at + self.first_frame, "first_frame")]
        else:
            deadlines = [(last_frame_at + self.idle, "idle")]
        if frame_started_at is not None:
            deadlines.append((frame_started_at + self.read, "read"))
        return min(deadlines)


# --- Building blocks ----------------------------------------------------------


class TokenBucket:
    """Holds up to burst tokens and gains rate tokens per second. Thread-safe."""

    def __init__(self, rate: float, burst: float, now: float) -> None:
        self._rate = rate
        self._burst = burst
        self._tokens = burst
        self._updated = now
        self._lock = threading.Lock()

    def take(self, now: float) -> float:
        """Take one token and return 0, or return the seconds until there is one."""
        with self._lock:
            # No function calls in here, for the reason given in metrics.py.
            # Threads may arrive with slightly older times; never go backwards.
            if now > self._updated:
                self._tokens += (now - self._updated) * self._rate
                if self._tokens > self._burst:
                    self._tokens = self._burst
                self._updated = now
            # The margin covers rounding: a client that returns exactly on time must
            # not be refused because of 0.9999999 tokens.
            if self._tokens >= 1 - 1e-6:
                self._tokens -= 1
                return 0.0
            return (1 - self._tokens) / self._rate

    def refund(self) -> None:
        """Return one token that was taken."""
        with self._lock:
            self._tokens += 1
            # Time may have refilled the bucket already.
            if self._tokens > self._burst:
                self._tokens = self._burst


class RetryQueue:
    """Spreads the clients that are told to return later. Not locked.

    Each call promises the next place, 1/rate seconds after the previous one. It is
    only an estimate: a client may return late, or never.
    """

    def __init__(self, rate: float, minimum: float, maximum: float) -> None:
        self._step = 1 / rate
        self._minimum = minimum
        self._maximum = maximum
        self._last = -math.inf

    def next(self, now: float) -> float:
        """Return how many seconds the client should wait."""
        self._last = min(
            max(self._last, now + self._minimum) + self._step, now + self._maximum
        )
        return self._last - now


class _Entry:
    """What we remember about one IP address or one token."""

    __slots__ = ("key", "bucket", "retry", "users", "idle_since", "holder")

    def __init__(self, key: str, bucket: TokenBucket, retry: RetryQueue | None) -> None:
        self.key = key
        self.bucket = bucket
        self.retry = retry
        self.users = 0  # connections that this entry currently counts
        self.idle_since = 0.0
        self.holder: ConnState | None = None  # tokens only


class _Table:
    """Entries by IP address or token, with bounded memory. Not locked.

    Entries in use are as many as there are connections at most. Idle ones are kept
    apart, oldest first, so finding one to remove never needs a search.
    """

    def __init__(
        self, create: Callable[[str, float], _Entry], max_idle: int, keep: float
    ) -> None:
        self._create = create
        self._max_idle = max_idle
        self._keep = keep  # seconds until an idle entry equals a new one
        self._used: dict[str, _Entry] = {}
        self._idle: OrderedDict[str, _Entry] = OrderedDict()

    def __len__(self) -> int:
        return len(self._used) + len(self._idle)

    def get(self, key: str, now: float) -> _Entry:
        """Return the entry, which counts as just used."""
        entry = self._used.get(key)
        if entry is None:
            entry = self._idle.pop(key, None) or self._create(key, now)
            self._add_idle(entry, now)
        return entry

    def acquire(self, entry: _Entry) -> None:
        """One more connection uses the entry, which came from get() just now."""
        if entry.users == 0:
            del self._idle[entry.key]
            self._used[entry.key] = entry
        entry.users += 1

    def release(self, entry: _Entry, now: float) -> None:
        entry.users -= 1
        if entry.users == 0:
            del self._used[entry.key]
            self._add_idle(entry, now)

    def _add_idle(self, entry: _Entry, now: float) -> None:
        entry.idle_since = now
        self._idle[entry.key] = entry
        # Two per call: more than are added, so the table shrinks, but never a long
        # pause for one unlucky client.
        for _ in range(2):
            oldest = next(iter(self._idle.values()))
            if len(self._idle) <= self._max_idle and (
                now - oldest.idle_since < self._keep
            ):
                break
            del self._idle[oldest.key]


# Verdicts of request_arrived(). ADMITTED holds one of the max_in_flight places.
_ADMITTED = "admitted"
_TOO_MANY_HERE = "connection_requests"
_SERVER_FULL = "in_flight"


class _Connection:
    """What we remember about one accepted connection."""

    __slots__ = ("ip_entry", "token_entry", "waiting", "verdicts")

    def __init__(self, ip_entry: _Entry) -> None:
        self.ip_entry: _Entry | None = ip_entry  # None after login
        self.token_entry: _Entry | None = None  # None before login
        self.waiting = 0  # requests without a written reply
        # One for each request that handle() has not seen yet, in order.
        self.verdicts: deque[str] = deque()


# --- The limits ---------------------------------------------------------------


class ServerLimits:
    """Implements session.Limits. Safe to use from threads and event loops."""

    def __init__(
        self,
        config: LimitsConfig,
        exam: ExamConfig,
        metrics: Metrics,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], int] = system_clock,
    ) -> None:
        self._config = config
        self._exam = exam
        self._metrics = metrics
        # Monotonic: changing the computer's clock must not open or close a limit.
        self._clock = clock
        # Only to find the last minute of the exam, which is set in real time.
        self._wall_clock = wall_clock
        max_retry = config.max_retry_ms / 1000

        # Guards the connections and both tables.
        self._lock = threading.Lock()
        self._connections: dict[ConnState, _Connection] = {}
        self._close_wait: set[ConnState] = set()

        def new_ip(ip: str, now: float) -> _Entry:
            rate = config.ip_connections_per_second
            return _Entry(
                ip, TokenBucket(rate, config.ip_burst, now), RetryQueue(rate, 0, max_retry)
            )

        def new_token(token: str, now: float) -> _Entry:
            rate = config.token_requests_per_second
            return _Entry(token, TokenBucket(rate, config.token_burst, now), None)

        self._ips = _Table(
            new_ip,
            config.max_idle_entries,
            # Long enough for its promises to run out as well.
            max(config.ip_burst / config.ip_connections_per_second, max_retry),
        )
        self._tokens = _Table(
            new_token,
            config.max_idle_entries,
            config.token_burst / config.token_requests_per_second,
        )

        # Guards the two request counters, which change far more often. A lock of its
        # own keeps a burst of new connections from holding up saves. The two locks
        # are never held together.
        self._request_lock = threading.Lock()
        self._in_flight = 0

        self._overload_lock = threading.Lock()
        self._overload_retry = RetryQueue(
            config.overload_returns_per_second, config.overload_retry_ms / 1000, max_retry
        )

    # --- Connections: called by the server ------------------------------------

    def connection_opened(self, conn: ConnState) -> Rejection | None:
        """Accept (None) or refuse a new connection."""
        now = self._clock()
        config = self._config
        with self._lock:
            # First, so that a full server does no further work for a flood.
            if len(self._connections) >= config.max_connections:
                reason, wait = "max_connections", 0.0
            else:
                entry = self._ips.get(conn.ip, now)
                # The bucket comes last: a refusal for another reason must not use
                # up a token.
                if entry.users >= config.ip_max_not_logged_in:
                    reason, wait = "ip_connections", entry.retry.next(now)
                elif entry.bucket.take(now):
                    reason, wait = "ip_rate", entry.retry.next(now)
                else:
                    self._ips.acquire(entry)
                    self._connections[conn] = _Connection(entry)
                    return None
        if reason == "max_connections":
            return self._refuse_overload(conn, reason, now, close=True)
        return self._refuse(
            conn, p.RATE_LIMITED, reason, wait, True, "too many new connections"
        )

    def enter_close_wait(self, conn: ConnState) -> bool:
        """May this connection wait for the client to close first? If not, reset it."""
        with self._lock:
            allowed = len(self._close_wait) < self._config.max_close_wait
            if allowed:
                self._close_wait.add(conn)
        if not allowed:
            self._metrics.increment("close_wait_full")
        return allowed

    def connection_closed(self, conn: ConnState) -> None:
        """The socket is closed. Frees everything the connection held."""
        now = self._clock()
        with self._lock:
            self._close_wait.discard(conn)
            record = self._connections.pop(conn, None)
            if record is None:
                return  # it was refused, or this is a second call
            if record.ip_entry is not None:
                self._ips.release(record.ip_entry, now)
            if record.token_entry is not None:
                if record.token_entry.holder is conn:
                    record.token_entry.holder = None
                self._tokens.release(record.token_entry, now)
        # Requests that were never handled, for example after a takeover.
        while (verdict := self._next_verdict(record)) is not None:
            if verdict is _ADMITTED:
                self._free_place()

    # --- Requests: called by the server ---------------------------------------

    def request_arrived(self, conn: ConnState) -> None:
        """A complete frame arrived. admit() delivers the verdict later."""
        record = self._connections.get(conn)
        if record is None:
            return  # admit() reports it
        with self._request_lock:
            record.waiting += 1
            if record.waiting > self._config.max_requests_per_connection:
                verdict = _TOO_MANY_HERE
            elif self._in_flight >= self._config.max_in_flight:
                verdict = _SERVER_FULL
            else:
                self._in_flight += 1
                verdict = _ADMITTED
        record.verdicts.append(verdict)

    def request_replied(self, conn: ConnState) -> None:
        """The reply is written, or there is none. Once for each request_arrived()."""
        record = self._connections.get(conn)
        if record is not None:
            with self._request_lock:
                record.waiting -= 1

    # --- Requests: the hook of session.py -------------------------------------

    def admit(self, conn: ConnState, request_type: str) -> Rejection | None:
        """Accept (None) or refuse a request."""
        now = self._clock()
        record = self._connections.get(conn)
        if record is None:
            # Either the server forgot connection_opened(), or the connection ended
            # meanwhile. Nothing was stored, so refusing is safe in both cases.
            log.error("request on a connection that is not registered")
            return self._refuse_overload(conn, "unregistered", now, close=True)

        verdict = self._next_verdict(record)
        if verdict is None:
            log.error("admit() without request_arrived()")
            return self._refuse_overload(conn, "unregistered", now, close=True)
        if verdict is _SERVER_FULL:
            # Stays open: a reconnect would cost us more than a retry.
            return self._refuse_overload(conn, verdict, now, close=False)
        if verdict is _TOO_MANY_HERE:
            return self._refuse(
                conn,
                p.RATE_LIMITED,
                verdict,
                1 / self._config.token_requests_per_second,
                conn.token is None,  # spec section 5: before login it closes
                "too many requests awaiting a reply",
            )
        if record.token_entry is not None:
            wait = record.token_entry.bucket.take(now)
            if wait:
                self._free_place()
                return self._refuse(
                    conn, p.RATE_LIMITED, "token_rate", wait, False, "too many requests"
                )
        return None

    def release(self, conn: ConnState, request_type: str) -> None:
        """An admitted request has finished."""
        self._free_place()
        # session.py sets the token while it handles LOGIN or RESUME, so this is the
        # first moment after a successful login, and before its reply is sent.
        if conn.token is not None:
            record = self._connections.get(conn)
            if record is not None and record.token_entry is None:
                self._logged_in(conn)

    def count_rejected(self, conn: ConnState) -> None:
        """A request was refused before admit(), for example as a BAD_REQUEST."""
        record = self._connections.get(conn)
        if record is None:
            return
        # There is no verdict for a BAD_FRAME, which is not a request.
        if self._next_verdict(record) is _ADMITTED:
            self._free_place()
        # Before login there is nothing to charge. Charging the address would let one
        # faulty client use up the allowance of its whole lab.
        if record.token_entry is not None:
            record.token_entry.bucket.take(self._clock())

    # --- Internals ------------------------------------------------------------

    def _logged_in(self, conn: ConnState) -> None:
        """Stop counting the connection for its address; count it for its token."""
        now = self._clock()
        with self._lock:
            record = self._connections.get(conn)
            if record is None or record.token_entry is not None:
                return
            record.ip_entry.bucket.refund()
            self._ips.release(record.ip_entry, now)
            record.ip_entry = None
            # After RESUME the entry already exists, so reconnecting does not refill
            # the bucket.
            entry = self._tokens.get(conn.token, now)
            self._tokens.acquire(entry)
            old, entry.holder = entry.holder, conn
            record.token_entry = entry
        if old is not None and not old.detached:
            log.critical("two active connections share one session")

    @staticmethod
    def _next_verdict(record: _Connection) -> str | None:
        try:
            return record.verdicts.popleft()
        except IndexError:
            return None

    def _free_place(self) -> None:
        with self._request_lock:
            self._in_flight -= 1

    def _refuse_overload(
        self, conn: ConnState, reason: str, now: float, close: bool
    ) -> Rejection:
        with self._overload_lock:
            wait = self._overload_retry.next(now)
        return self._refuse(conn, p.OVERLOADED, reason, wait, close, "server is full")

    def _refuse(
        self,
        conn: ConnState,
        code: str,
        reason: str,
        wait: float,
        close: bool,
        message: str,
    ) -> Rejection:
        phase = "before_login" if conn.token is None else "after_login"
        self._metrics.rejected(code, phase, reason)
        # Rounded up: returning a moment too early would mean another refusal.
        wait_ms = math.ceil(wait * 1000)
        if self._exam.in_final_phase(self._wall_clock()):
            wait_ms = min(wait_ms, self._config.final_max_retry_ms)
        return Rejection(code, wait_ms, close, message)

    def stats(self) -> dict[str, int]:
        """Current numbers, for tests and for looking into problems."""
        with self._lock:
            numbers = {
                "connections": len(self._connections),
                "close_wait": len(self._close_wait),
                "ip_entries": len(self._ips),
                "token_entries": len(self._tokens),
            }
        with self._request_lock:
            return {**numbers, "in_flight": self._in_flight}
