"""Durable answer storage: the source of the zero-loss guarantee.

Owner: Member A
Specification: docs/PROTOCOL.md, sections 6 to 10.

Design
------
Durability contract: a method that writes returns only after SQLite has flushed
the data to disk. The server sends an ACK only after that return, so an
acknowledged answer survives a crash, a restart or a power cut. If anything goes
wrong the method raises StoreError, and nothing may be acknowledged.

Why WAL mode with synchronous=FULL: in WAL mode a commit appends to one log file,
and readers do not block the writer. With FULL, every commit flushes that log.
With NORMAL, SQLite skips this flush, so a power cut could lose the latest
commits, which is exactly the data that students were told is safe.

Why two flush policies: a flush takes far longer than the rest of a save.

- per_save flushes once per call. Callers must queue for the disk, so latency
  grows with load.
- group_commit flushes calls that arrive close together only once, so throughput
  is much higher. It batches only when there is something to batch. A call that
  finds the queue empty is committed at once, so it adds no waiting at low load.
  If more calls are queued, the writer collects them until the batch has max_batch
  calls or the first one is max_wait_ms old. While a flush is running, new calls
  queue up and form the next batch, so batches grow with the load by themselves.

Experiment E3 measures this trade-off. In both policies one writer thread takes
calls from one queue; per_save is simply a batch size of 1. The batching is
therefore the only difference, and calls are served in order of arrival. (A lock
around per_save was tried first. Python locks are not first come, first served:
with 500 callers a few threads kept taking the lock and others waited seconds.)

Why a PRIMARY KEY enforces idempotency: "check whether it exists, then insert" in
the application is two steps, and two threads can both pass the check. The
database's unique index makes it one step, and it still holds after a restart.

Limitation: on Windows, Docker Desktop keeps container files and named volumes on
a virtual disk. Flush times measured there do not match a physical Linux server.

Calling this from asyncio (V3)
------------------------------
Every method blocks, so calling one directly would stop the event loop and with
it every client. Use an executor made for this purpose:

    pool = ThreadPoolExecutor(max_workers=128)
    result = await loop.run_in_executor(pool, store.save, token, seq, ...)

Each waiting call occupies one worker, so a batch cannot be larger than the number
of workers. asyncio's default executor has at most 32, which would limit group
commit to half of the default max_batch.
"""

from __future__ import annotations

import hashlib
import json
import logging
import queue
import sqlite3
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from typing import Any, NamedTuple

log = logging.getLogger(__name__)

DEFAULT_PATH = "/data/exam.db"
# The repo is mounted here from Windows; see _check_path().
FORBIDDEN_ROOT = "/app"

PER_SAVE = "per_save"
GROUP_COMMIT = "group_commit"

DEFAULT_MAX_BATCH = 64
DEFAULT_MAX_WAIT_MS = 5.0

# Reads are short, so a few connections are enough. One per thread would cost the
# threaded server several file descriptors for each of its 2,000 clients.
READER_CONNECTIONS = 4

# verify_no_loss() gets its upper limit from the client; see there.
MAX_REPORTED_MISSING = 1000

# How many recent commit times stats() can report, to keep memory bounded.
COMMIT_TIMES_KEPT = 10_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    -- One row per LOGIN. Kept after it is revoked, because answers refer to it.
    token      TEXT PRIMARY KEY,
    student_id TEXT NOT NULL,
    -- Strictly increasing for each student, so it also orders the sessions.
    created_at INTEGER NOT NULL,
    revoked_at INTEGER              -- NULL while the session is valid
);
CREATE INDEX IF NOT EXISTS sessions_by_student ON sessions (student_id, created_at);

CREATE TABLE IF NOT EXISTS requests (
    -- Every SAVE and SUBMIT that was ever stored, including superseded ones.
    token        TEXT NOT NULL REFERENCES sessions (token),
    seq          INTEGER NOT NULL CHECK (seq >= 1),
    kind         TEXT NOT NULL CHECK (kind IN ('SAVE', 'SUBMIT')),
    question_id  TEXT,
    -- Tells a retry (same content) from a reused number (different content).
    content_hash BLOB NOT NULL,
    stored_at    INTEGER NOT NULL,
    late         INTEGER NOT NULL CHECK (late IN (0, 1)),
    -- This line is what makes retries safe: a second row for the same request
    -- cannot exist, whatever the application does.
    PRIMARY KEY (token, seq),
    -- A SAVE always names a question and a SUBMIT never does.
    CHECK ((kind = 'SAVE') = (question_id IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS answers (
    -- The current answer only. The key belongs to the student and not to the
    -- session, so answers survive a second LOGIN.
    student_id  TEXT NOT NULL,
    question_id TEXT NOT NULL,
    answer      TEXT NOT NULL,
    token       TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    stored_at   INTEGER NOT NULL,
    PRIMARY KEY (student_id, question_id),
    -- An answer cannot exist without the request that brought it.
    FOREIGN KEY (token, seq) REFERENCES requests (token, seq)
);

CREATE TABLE IF NOT EXISTS submissions (
    -- The key allows one submission per student, however many sessions they had.
    student_id   TEXT PRIMARY KEY,
    token        TEXT,
    seq          INTEGER,
    submitted_at INTEGER NOT NULL,
    auto         INTEGER NOT NULL CHECK (auto IN (0, 1)),
    -- An automatic submission has no SUBMIT request to refer to.
    CHECK ((auto = 1) = (token IS NULL AND seq IS NULL)),
    FOREIGN KEY (token, seq) REFERENCES requests (token, seq)
);
"""

TABLES = ("sessions", "requests", "answers", "submissions")


class Result(Enum):
    """Outcome of save() and submit(). All three are reported only when durable."""

    STORED = "STORED"
    DUPLICATE_OK = "DUPLICATE_OK"
    # Same token and seq, different content: the first version was kept. The
    # server replies BAD_REQUEST.
    CONFLICT = "CONFLICT"


class Session(NamedTuple):
    """One row of the sessions table."""

    student_id: str
    created_at: int
    revoked_at: int | None


class StoreError(Exception):
    """The data may not be on disk: send no ACK. The server replies OVERLOADED."""


class UnknownTokenError(Exception):
    """The token was never issued. The server replies INVALID_TOKEN."""


class TokenExistsError(Exception):
    """create_session() got a token that is already in use."""


# An operation runs inside a transaction that the caller opens and commits.
Operation = Callable[[sqlite3.Connection], Any]


class _Pending(NamedTuple):
    """One call waiting for the writer thread."""

    operation: Operation
    future: Future
    queued_at: float


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _check_path(path: str) -> Path:
    # resolve() first, so that "..", a relative path or a symbolic link cannot
    # hide the real location.
    resolved = Path(path).resolve()
    root = Path(FORBIDDEN_ROOT).resolve()
    if resolved == root or root in resolved.parents:
        raise StoreError(
            f"database path {resolved} is under {FORBIDDEN_ROOT}, which is a "
            "Windows bind mount: flushes there are not those of a Linux disk "
            f"(docs/PROTOCOL.md, section 8). Use for example {DEFAULT_PATH}"
        )
    return resolved


def _content_hash(kind: str, question_id: str | None, answer: str | None) -> bytes:
    # JSON keeps the parts apart. Plain joining would give ("Q1", "2x") and
    # ("Q12", "x") the same hash. late is left out: a retry may arrive later than
    # the original and is still the same request.
    content = json.dumps([kind, question_id, answer], ensure_ascii=False)
    return hashlib.sha256(content.encode("utf-8")).digest()


class AnswerStore:
    """Sessions, answers and submissions. All methods may be called by any thread.

    The store enforces idempotency and answer order. It does not decide whether a
    request is allowed: checking for a revoked token, a closed exam or an earlier
    submission is the job of session.py.
    """

    def __init__(
        self,
        path: str = DEFAULT_PATH,
        policy: str = GROUP_COMMIT,
        max_batch: int = DEFAULT_MAX_BATCH,
        max_wait_ms: float = DEFAULT_MAX_WAIT_MS,
    ) -> None:
        if policy not in (PER_SAVE, GROUP_COMMIT):
            raise ValueError(f"unknown flush policy: {policy!r}")
        if max_batch < 1 or max_wait_ms < 0:
            raise ValueError("max_batch must be at least 1, max_wait_ms at least 0")
        self._path = _check_path(path)
        self._policy = policy
        self._max_batch = 1 if policy == PER_SAVE else max_batch
        self._max_wait = max_wait_ms / 1000

        self._stats_lock = threading.Lock()
        self._commits = 0
        self._failed_commits = 0
        self._batch_sizes: Counter[int] = Counter()
        self._commit_times: deque[float] = deque(maxlen=COMMIT_TIMES_KEPT)

        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._write_conn = self._connect()
            self.row_counts = self._recover()
            self._readers: queue.Queue[sqlite3.Connection | None] = queue.Queue()
            for _ in range(READER_CONNECTIONS):
                reader = self._connect()
                reader.execute("PRAGMA query_only = ON")
                self._readers.put(reader)
        except (sqlite3.Error, OSError) as exc:
            raise StoreError(f"cannot open {self._path}: {exc}") from exc

        # Makes "check that the store is open, then add to the queue" one step.
        self._lock = threading.Lock()
        self._closed = False
        self._queue: queue.Queue[_Pending | None] = queue.Queue()
        # daemon: a server that stops without close() must not hang. That is the
        # same as a crash, which the store survives.
        self._writer = threading.Thread(
            target=self._writer_loop, name="store-writer", daemon=True
        )
        self._writer.start()

    # --- Opening and recovery ------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        # isolation_level=None: we write BEGIN and COMMIT ourselves, so it is
        # visible in the code when the flush happens.
        # check_same_thread=False: connections are opened here but used by other
        # threads. The writer thread and the reader pool make sure that only one
        # thread at a time uses each of them.
        conn = sqlite3.connect(
            self._path, isolation_level=None, check_same_thread=False, timeout=5
        )
        # SQLite does not raise an error when it cannot use WAL; it answers with
        # the mode that it kept.
        mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        if mode != "wal":
            raise StoreError(f"WAL mode is not available at {self._path}: {mode}")
        # These two belong to the connection and not to the file, so they must be
        # set every time.
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _recover(self) -> dict[str, int]:
        """Check the database after opening it and return its row counts.

        SQLite itself replays the committed part of the log on the first read and
        ignores an unfinished transaction at the end. This step verifies the
        result, so that the server never starts on a damaged database.
        """
        conn = self._write_conn
        problems = [row[0] for row in conn.execute("PRAGMA integrity_check")]
        if problems != ["ok"]:
            raise StoreError(f"{self._path} is damaged: {problems[:5]}")
        conn.executescript(SCHEMA)
        counts = {
            table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in TABLES
        }
        log.info("opened %s (%s), integrity ok, rows: %s", self._path, self._policy, counts)
        return counts

    def close(self) -> None:
        """Finish the writes already accepted, then close. Safe to call twice."""
        with self._lock:
            if self._closed:
                return
            # Under the same lock as _write(), so that no call can be queued
            # behind the stop signal and then wait forever.
            self._closed = True
            self._queue.put(None)
        self._writer.join()
        for _ in range(READER_CONNECTIONS):
            self._readers.get().close()  # waits for reads in progress
        self._readers.put(None)
        self._write_conn.close()

    # --- Writing -------------------------------------------------------------

    def _write(self, operation: Operation) -> Any:
        """Run one operation, returning only when it is durable."""
        future: Future = Future()
        with self._lock:
            if self._closed:
                raise StoreError("the store is closed")
            self._queue.put(_Pending(operation, future, time.monotonic()))
        # Every waiting caller is one queue entry, so the server's limit on
        # requests in progress also limits this queue.
        return future.result()

    def _writer_loop(self) -> None:
        """Runs in the writer thread, the only one that uses the write connection."""
        running = True
        while running:
            first = self._queue.get()
            if first is None:
                return
            batch = [first]
            # Counted from when the first call was queued. If the previous commit
            # already took longer, take what is there and wait no further.
            deadline = first.queued_at + self._max_wait
            while len(batch) < self._max_batch:
                # A lone call does not wait: nothing suggests that others are
                # coming. A second one shows that calls are arriving together.
                wait = 0 if len(batch) == 1 else max(0, deadline - time.monotonic())
                try:
                    item = self._queue.get(timeout=wait)
                except queue.Empty:
                    break
                if item is None:
                    running = False  # close(): commit this batch, then stop
                    break
                batch.append(item)

            outcomes = self._run_transaction([item.operation for item in batch])
            # Callers are released only here, after the flush.
            for item, (value, error) in zip(batch, outcomes):
                if error is None:
                    item.future.set_result(value)
                else:
                    item.future.set_exception(error)

    def _run_transaction(
        self, operations: list[Operation]
    ) -> list[tuple[Any, Exception | None]]:
        """Run operations in one transaction; return (value, error) for each.

        Either the whole batch is durable on return, or every operation in it
        gets a StoreError.
        """
        conn = self._write_conn
        try:
            # Only true if an earlier rollback failed. Without this, every later
            # BEGIN would fail as well.
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            changes_before = conn.total_changes
            conn.execute("BEGIN IMMEDIATE")
            outcomes: list[tuple[Any, Exception | None]] = []
            for operation in operations:
                try:
                    outcomes.append((operation(conn), None))
                except (UnknownTokenError, TokenExistsError) as exc:
                    # Raised before the operation wrote anything, so the rest of
                    # the batch is not affected.
                    outcomes.append((None, exc))
            started = time.perf_counter()
            conn.execute("COMMIT")  # returns after the log is flushed to disk
            elapsed = time.perf_counter() - started
        except Exception as exc:
            # Deliberately broad: whatever went wrong, no caller may believe that
            # its data is stored, and the writer thread must survive.
            log.error("commit of %d operation(s) failed: %s", len(operations), exc)
            self._roll_back(conn)
            with self._stats_lock:
                self._failed_commits += 1
            return [(None, self._store_error(exc)) for _ in operations]

        # A batch of duplicates changes nothing, so SQLite does not flush.
        # Counting it would make the flush look faster than it is.
        if conn.total_changes != changes_before:
            with self._stats_lock:
                self._commits += 1
                self._batch_sizes[len(operations)] += 1
                self._commit_times.append(elapsed)
        return outcomes

    @staticmethod
    def _store_error(cause: Exception) -> StoreError:
        # A new object for each caller: raising one object in several threads
        # would mix up their tracebacks.
        error = StoreError(f"not stored: {cause}")
        error.__cause__ = cause
        return error

    @staticmethod
    def _roll_back(conn: sqlite3.Connection) -> None:
        try:
            # Some errors, such as a full disk, make SQLite roll back by itself.
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except sqlite3.Error as exc:
            log.error("rollback failed, will be tried again: %s", exc)

    # --- Sessions ------------------------------------------------------------

    def create_session(self, token: str, student_id: str) -> None:
        """Store a new session. LOGIN may be acknowledged once this returns."""

        def operation(conn: sqlite3.Connection) -> None:
            if _find_session(conn, token) is not None:
                raise TokenExistsError("token already exists")
            # At least 1 more than the student's latest session. Two logins in the
            # same millisecond, or a clock that was set back, would otherwise
            # make it unclear which session is newer.
            conn.execute(
                "INSERT INTO sessions (token, student_id, created_at) "
                "SELECT ?, ?, max(?, coalesce(max(created_at) + 1, 0)) "
                "FROM sessions WHERE student_id = ?",
                (token, student_id, _now_ms(), student_id),
            )

        self._write(operation)

    def get_session(self, token: str) -> Session | None:
        """Return the session, or None. RESUME needs this after a restart."""
        with self._reader() as conn:
            return _find_session(conn, token)

    def revoke_sessions(self, student_id: str, except_token: str) -> int:
        """Revoke the student's other valid sessions and return how many."""

        def operation(conn: sqlite3.Connection) -> int:
            return conn.execute(
                "UPDATE sessions SET revoked_at = ? "
                "WHERE student_id = ? AND token <> ? AND revoked_at IS NULL",
                (_now_ms(), student_id, except_token),
            ).rowcount

        return self._write(operation)

    # --- SAVE and SUBMIT -----------------------------------------------------

    def save(
        self, token: str, seq: int, question_id: str, answer: str, late: bool
    ) -> Result:
        """Store one answer. late marks an arrival in the grace window.

        If the same (token, seq) is still waiting to be committed, this call is
        processed after it, finds its row and returns DUPLICATE_OK in or after the
        same commit. If that commit fails, neither call reports success.
        """
        # Computed by the caller's thread, to keep the writer thread free.
        content_hash = _content_hash("SAVE", question_id, answer)

        def operation(conn: sqlite3.Connection) -> Result:
            session = _require_session(conn, token)
            now = _now_ms()
            result = _insert_request(
                conn, token, seq, "SAVE", question_id, content_hash, now, late
            )
            if result is Result.STORED and _is_newest(
                conn, session, seq, question_id
            ):
                conn.execute(
                    "INSERT INTO answers VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (student_id, question_id) DO UPDATE SET "
                    "answer = excluded.answer, token = excluded.token, "
                    "seq = excluded.seq, stored_at = excluded.stored_at",
                    (session.student_id, question_id, answer, token, seq, now),
                )
            return result

        return self._write(operation)

    def submit(self, token: str, seq: int, late: bool) -> Result:
        """Store a SUBMIT and mark the student as submitted."""
        content_hash = _content_hash("SUBMIT", None, None)

        def operation(conn: sqlite3.Connection) -> Result:
            session = _require_session(conn, token)
            now = _now_ms()
            result = _insert_request(
                conn, token, seq, "SUBMIT", None, content_hash, now, late
            )
            if result is Result.STORED:
                # The first submission stays, with its original time.
                conn.execute(
                    "INSERT INTO submissions VALUES (?, ?, ?, ?, 0) "
                    "ON CONFLICT (student_id) DO NOTHING",
                    (session.student_id, token, seq, now),
                )
            return result

        return self._write(operation)

    def finalize_unsubmitted(self, at_time: int) -> int:
        """Submit for every student who has answers but sent no SUBMIT.

        Call it when the grace window has ended and no more saves are accepted.
        at_time is in milliseconds. Returns the number of students; a second call
        finds nothing left to do.
        """

        def operation(conn: sqlite3.Connection) -> int:
            return conn.execute(
                "INSERT INTO submissions (student_id, submitted_at, auto) "
                "SELECT DISTINCT student_id, ?, 1 FROM answers "
                "WHERE student_id NOT IN (SELECT student_id FROM submissions)",
                (at_time,),
            ).rowcount

        return self._write(operation)

    # --- Reading -------------------------------------------------------------

    @contextmanager
    def _reader(self) -> Iterator[sqlite3.Connection]:
        """Lend out a read connection. It sees only committed data."""
        conn = self._readers.get()
        try:
            if conn is None:
                raise StoreError("the store is closed")
            yield conn
        except sqlite3.Error as exc:
            raise StoreError(f"read failed: {exc}") from exc
        finally:
            # After close() this puts None back, for the next caller to find.
            self._readers.put(conn)

    def held_seqs(self, token: str) -> list[int]:
        """Return every stored seq of the session in ascending order."""
        with self._reader() as conn:
            rows = conn.execute(
                "SELECT seq FROM requests WHERE token = ? ORDER BY seq", (token,)
            ).fetchall()
        return [seq for (seq,) in rows]

    def find_duplicate(
        self,
        token: str,
        seq: int,
        kind: str,
        question_id: str | None = None,
        answer: str | None = None,
    ) -> Result | None:
        """Look up a SAVE or SUBMIT without storing it; None if it is new.

        For the time when the exam is closed: nothing new may be stored, but a
        retry of a stored request must still get DUPLICATE_OK. While the exam is
        open, save() and submit() find duplicates themselves.
        """
        with self._reader() as conn:
            row = conn.execute(
                "SELECT content_hash FROM requests WHERE token = ? AND seq = ?",
                (token, seq),
            ).fetchone()
        if row is None:
            return None
        if row[0] == _content_hash(kind, question_id, answer):
            return Result.DUPLICATE_OK
        return Result.CONFLICT

    def saved_answers(self, student_id: str) -> dict[str, str]:
        """Return the student's current answers as {question_id: answer}."""
        with self._reader() as conn:
            return dict(
                conn.execute(
                    "SELECT question_id, answer FROM answers WHERE student_id = ?",
                    (student_id,),
                ).fetchall()
            )

    def is_submitted(self, student_id: str) -> bool:
        """Tell whether the student submitted, or was submitted automatically."""
        with self._reader() as conn:
            row = conn.execute(
                "SELECT 1 FROM submissions WHERE student_id = ?", (student_id,)
            ).fetchone()
        return row is not None

    def verify_no_loss(self, token: str, last_seen_seq: int) -> list[int]:
        """Return the acknowledged seqs that are not stored; must be empty.

        last_seen_seq is what the client claims to have been acknowledged. A
        faulty client may claim any number up to 2^53 - 1, so at most
        MAX_REPORTED_MISSING numbers are listed. Listing all would use up the
        server's memory.
        """
        missing: list[int] = []
        expected = 1
        # The extra last entry covers a gap after the highest stored number.
        for seq in [*self.held_seqs(token), last_seen_seq + 1]:
            stop = min(seq, last_seen_seq + 1)
            room = MAX_REPORTED_MISSING - len(missing)
            missing.extend(range(expected, min(stop, expected + room)))
            expected = seq + 1
        if missing:
            # Not the whole token: whoever can read the log could use it.
            log.critical(
                "LOST ANSWERS: session %s... was acknowledged up to %d, "
                "but these are not stored (first %d): %s",
                token[:8],
                last_seen_seq,
                min(len(missing), 20),
                missing[:20],
            )
        return missing

    def stats(self) -> dict[str, Any]:
        """Return counters for metrics.py.

        commits counts only transactions that changed data. batch_sizes maps the
        number of operations in a commit to how often that happened.
        commit_seconds holds the most recent COMMIT times, including the flush.
        """
        with self._stats_lock:
            return {
                "commits": self._commits,
                "failed_commits": self._failed_commits,
                "batch_sizes": dict(self._batch_sizes),
                "commit_seconds": list(self._commit_times),
                "queue_length": self._queue.qsize(),
            }


# --- SQL shared by several operations ----------------------------------------


def _find_session(conn: sqlite3.Connection, token: str) -> Session | None:
    row = conn.execute(
        "SELECT student_id, created_at, revoked_at FROM sessions WHERE token = ?",
        (token,),
    ).fetchone()
    return None if row is None else Session(*row)


def _require_session(conn: sqlite3.Connection, token: str) -> Session:
    session = _find_session(conn, token)
    if session is None:
        raise UnknownTokenError("token was never issued")
    return session


def _insert_request(
    conn: sqlite3.Connection,
    token: str,
    seq: int,
    kind: str,
    question_id: str | None,
    content_hash: bytes,
    now: int,
    late: bool,
) -> Result:
    # Insert first and look afterwards only if the key was taken, so the PRIMARY
    # KEY decides what is a duplicate.
    inserted = conn.execute(
        "INSERT INTO requests VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (token, seq) DO NOTHING",
        (token, seq, kind, question_id, content_hash, now, int(late)),
    ).rowcount
    if inserted:
        return Result.STORED
    (stored_hash,) = conn.execute(
        "SELECT content_hash FROM requests WHERE token = ? AND seq = ?", (token, seq)
    ).fetchone()
    return Result.DUPLICATE_OK if stored_hash == content_hash else Result.CONFLICT


def _is_newest(
    conn: sqlite3.Connection, session: Session, seq: int, question_id: str
) -> bool:
    """Tell whether this save should become the student's current answer."""
    current = conn.execute(
        "SELECT s.created_at, a.seq FROM answers a JOIN sessions s USING (token) "
        "WHERE a.student_id = ? AND a.question_id = ?",
        (session.student_id, question_id),
    ).fetchone()
    # Tuples compare from left to right: a newer session wins, and within one
    # session the higher seq wins.
    return current is None or (session.created_at, seq) > current
