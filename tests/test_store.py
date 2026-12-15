"""Tests for store.py. Most of them run once for each flush policy."""

import logging
import os
import random
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import store as st
from store import GROUP_COMMIT, PER_SAVE, AnswerStore, Result, StoreError

REPO = Path(__file__).parent.parent
POLICIES = [PER_SAVE, GROUP_COMMIT]


@pytest.fixture(params=POLICIES)
def policy(request):
    return request.param


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "exam.db")


@pytest.fixture
def store(db_path, policy):
    store = AnswerStore(db_path, policy)
    store.create_session("t1", "alice")
    yield store
    store.close()


def query(path, sql, *args):
    """Look at the database from outside the store."""
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute(sql, args).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


class CommitHook:
    """Wraps the write connection and calls hook() just before each COMMIT."""

    def __init__(self, conn, hook):
        self._conn = conn
        self._hook = hook

    def execute(self, sql, *args):
        if sql == "COMMIT":
            self._hook()
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def wait_until(condition):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.001)


class BusyWriter:
    """Holds the writer inside one commit, so that a test can fill the queue."""

    def __init__(self, store):
        self._store = store
        self._real = store._write_conn
        self._entered, self._release = threading.Event(), threading.Event()
        store._write_conn = CommitHook(self._real, self._hook)
        self._thread = threading.Thread(
            target=store.create_session, args=("busy", "nobody")
        )
        self._thread.start()
        assert self._entered.wait(5)

    def _hook(self):
        self._entered.set()
        assert self._release.wait(5)

    def wait_for_queue(self, length):
        wait_until(lambda: self._store.stats()["queue_length"] == length)

    def release(self):
        self._release.set()
        self._thread.join(5)


# --- Idempotency --------------------------------------------------------------


def test_save_then_repeat(store, db_path):
    assert store.save("t1", 1, "Q1", "ایک", False) is Result.STORED
    before = query(db_path, "SELECT * FROM requests"), query(db_path, "SELECT * FROM answers")
    commits = store.stats()["commits"]

    # A retry may arrive late; it is still the same request.
    assert store.save("t1", 1, "Q1", "ایک", True) is Result.DUPLICATE_OK

    after = query(db_path, "SELECT * FROM requests"), query(db_path, "SELECT * FROM answers")
    assert after == before
    assert store.stats()["commits"] == commits


@pytest.mark.parametrize("question, answer", [("Q1", "two"), ("Q2", "one")])
def test_same_seq_with_different_content_is_a_conflict(store, question, answer):
    store.save("t1", 1, "Q1", "one", False)
    assert store.save("t1", 1, question, answer, False) is Result.CONFLICT
    assert store.saved_answers("alice") == {"Q1": "one"}


def test_save_and_submit_share_the_sequence(store):
    store.save("t1", 1, "Q1", "one", False)
    assert store.submit("t1", 1, False) is Result.CONFLICT
    assert not store.is_submitted("alice")


def test_the_same_seq_in_two_sessions_is_not_a_duplicate(store):
    store.create_session("t2", "bob")
    assert store.save("t1", 1, "Q1", "a", False) is Result.STORED
    assert store.save("t2", 1, "Q1", "b", False) is Result.STORED
    assert store.saved_answers("alice") == {"Q1": "a"}
    assert store.saved_answers("bob") == {"Q1": "b"}


def test_duplicate_of_a_pending_save_waits_for_it(store):
    """The first copy is held inside COMMIT while the second one arrives."""
    in_commit, release = threading.Event(), threading.Event()

    def hook():
        in_commit.set()
        assert release.wait(5)

    store._write_conn = CommitHook(store._write_conn, hook)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(store.save, "t1", 1, "Q1", "one", False)
        assert in_commit.wait(5)
        second = pool.submit(store.save, "t1", 1, "Q1", "one", False)
        wait_until(lambda: store.stats()["queue_length"] == 1)
        # Neither may report anything before the data is durable.
        assert not first.done() and not second.done()
        assert store.held_seqs("t1") == []
        release.set()
        assert first.result(5) is Result.STORED
        assert second.result(5) is Result.DUPLICATE_OK


def test_duplicates_in_one_batch(db_path):
    store = AnswerStore(db_path, GROUP_COMMIT, max_batch=10)
    store.create_session("t1", "alice")
    writer = BusyWriter(store)
    commits = store.stats()["commits"]
    with ThreadPoolExecutor(10) as pool:
        calls = [pool.submit(store.save, "t1", 1, "Q1", "x", False) for _ in range(10)]
        writer.wait_for_queue(10)
        writer.release()
        results = [call.result(10) for call in calls]
    assert results.count(Result.STORED) == 1
    assert results.count(Result.DUPLICATE_OK) == 9
    assert store.stats()["commits"] == commits + 2  # the held commit and the batch
    store.close()


# --- Which answer wins --------------------------------------------------------


def test_higher_seq_wins(store):
    store.save("t1", 1, "Q1", "old", False)
    store.save("t1", 2, "Q1", "new", False)
    assert store.saved_answers("alice") == {"Q1": "new"}


def test_older_seq_that_arrives_late_is_stored_but_not_applied(store):
    store.save("t1", 2, "Q1", "new", False)
    assert store.save("t1", 1, "Q1", "old", False) is Result.STORED
    assert store.saved_answers("alice") == {"Q1": "new"}
    assert store.held_seqs("t1") == [1, 2]


def test_newer_session_replaces_older(store):
    store.save("t1", 50, "Q1", "old session", False)
    store.create_session("t2", "alice")
    store.save("t2", 1, "Q1", "new session", False)
    assert store.saved_answers("alice") == {"Q1": "new session"}
    # A write still in progress on the old connection must not win, even though
    # its number is higher.
    assert store.save("t1", 51, "Q1", "too late", False) is Result.STORED
    assert store.saved_answers("alice") == {"Q1": "new session"}


def test_session_order_survives_a_clock_that_goes_back(store, monkeypatch):
    store.save("t1", 1, "Q1", "old session", False)
    monkeypatch.setattr(st, "_now_ms", lambda: 1000)
    store.create_session("t2", "alice")
    store.save("t2", 1, "Q1", "new session", False)
    assert store.saved_answers("alice") == {"Q1": "new session"}


def test_empty_answer_clears(store):
    store.save("t1", 1, "Q1", "text", False)
    store.save("t1", 2, "Q1", "", False)
    assert store.saved_answers("alice") == {"Q1": ""}


# --- Sessions -----------------------------------------------------------------


def test_revoke_keeps_one_session(store):
    store.create_session("t2", "alice")
    store.create_session("t3", "bob")
    assert store.revoke_sessions("alice", "t2") == 1
    assert store.get_session("t1").revoked_at is not None
    assert store.get_session("t2").revoked_at is None
    assert store.get_session("t3").revoked_at is None
    assert store.revoke_sessions("alice", "t2") == 0


def test_unknown_and_repeated_tokens(store):
    assert store.get_session("nope") is None
    with pytest.raises(st.UnknownTokenError):
        store.save("nope", 1, "Q1", "x", False)
    with pytest.raises(st.TokenExistsError):
        store.create_session("t1", "mallory")
    assert store.get_session("t1").student_id == "alice"


def test_one_bad_call_does_not_fail_its_batch(db_path):
    store = AnswerStore(db_path, GROUP_COMMIT, max_batch=2)
    writer = BusyWriter(store)
    with ThreadPoolExecutor(2) as pool:
        good = pool.submit(store.create_session, "t1", "alice")
        bad = pool.submit(store.save, "nope", 1, "Q1", "x", False)
        writer.wait_for_queue(2)
        writer.release()
        assert good.result(10) is None
        with pytest.raises(st.UnknownTokenError):
            bad.result(10)
    assert store.stats()["batch_sizes"] == {1: 1, 2: 1}
    assert store.get_session("t1") is not None
    store.close()


# --- Submitting ---------------------------------------------------------------


def test_submit_is_idempotent(store, db_path):
    assert not store.is_submitted("alice")
    assert store.submit("t1", 1, False) is Result.STORED
    assert store.is_submitted("alice")
    before = query(db_path, "SELECT * FROM submissions")
    assert store.submit("t1", 1, False) is Result.DUPLICATE_OK
    # A second SUBMIT with a new number must not move the submission time.
    assert store.submit("t1", 2, False) is Result.STORED
    assert query(db_path, "SELECT * FROM submissions") == before


def test_late_flag_is_recorded(store, db_path):
    store.save("t1", 1, "Q1", "x", False)
    store.save("t1", 2, "Q1", "y", True)
    store.submit("t1", 3, True)
    rows = query(db_path, "SELECT seq, late FROM requests ORDER BY seq")
    assert rows == [(1, 0), (2, 1), (3, 1)]


def test_finalize_marks_only_students_without_a_submit(store, db_path):
    for token, student in [("t2", "bob"), ("t3", "carol")]:
        store.create_session(token, student)
    store.save("t1", 1, "Q1", "x", False)  # alice: answers, no SUBMIT
    store.save("t2", 1, "Q1", "x", False)  # bob: answers and SUBMIT
    store.submit("t2", 2, False)
    # carol: logged in, but saved nothing

    assert store.finalize_unsubmitted(12345) == 1
    rows = query(db_path, "SELECT student_id, auto FROM submissions ORDER BY 1")
    assert rows == [("alice", 1), ("bob", 0)]
    alice = query(
        db_path,
        "SELECT token, seq, submitted_at FROM submissions WHERE student_id = 'alice'",
    )
    assert alice == [(None, None, 12345)]
    assert store.is_submitted("alice") and not store.is_submitted("carol")
    assert store.finalize_unsubmitted(99999) == 0


# --- Zero-loss check ----------------------------------------------------------


def test_held_seqs_are_sorted_and_per_session(store):
    store.create_session("t2", "bob")
    for seq in (3, 1, 2, 10):
        store.save("t1", seq, "Q1", str(seq), False)
    store.submit("t1", 11, False)
    assert store.held_seqs("t1") == [1, 2, 3, 10, 11]
    assert store.held_seqs("t2") == []


def test_verify_no_loss_finds_a_deleted_row(store, db_path, caplog):
    for seq in range(1, 6):
        store.save("t1", seq, f"Q{seq}", "x", False)
    assert store.verify_no_loss("t1", 5) == []
    assert not [r for r in caplog.records if r.levelno >= logging.CRITICAL]

    query(db_path, "DELETE FROM requests WHERE token = 't1' AND seq = 3")
    assert store.verify_no_loss("t1", 5) == [3]
    assert [r for r in caplog.records if r.levelno == logging.CRITICAL]


@pytest.mark.parametrize(
    "held, last_seen, missing",
    [
        ([], 0, []),
        ([], 3, [1, 2, 3]),
        ([1, 2], 4, [3, 4]),
        ([2, 4], 5, [1, 3, 5]),
        ([1, 2, 9], 2, []),  # a gap above last_seen_seq is not a loss
        ([1, 9], 3, [2, 3]),
    ],
)
def test_verify_no_loss_cases(store, held, last_seen, missing):
    for seq in held:
        store.save("t1", seq, "Q1", str(seq), False)
    assert store.verify_no_loss("t1", last_seen) == missing


def test_verify_no_loss_is_bounded_for_a_false_claim(store):
    store.save("t1", 1, "Q1", "x", False)
    missing = store.verify_no_loss("t1", 2**53 - 1)
    assert missing == list(range(2, 2 + st.MAX_REPORTED_MISSING))


# --- Failures -----------------------------------------------------------------


def test_failed_commit_reports_nothing_as_stored(store):
    def fail():
        raise sqlite3.OperationalError("disk I/O error")

    real = store._write_conn
    store._write_conn = CommitHook(real, fail)
    with ThreadPoolExecutor(5) as pool:
        calls = [
            pool.submit(store.save, "t1", seq, f"Q{seq}", "x", False)
            for seq in range(1, 6)
        ]
        for call in calls:
            with pytest.raises(StoreError, match="disk I/O error"):
                call.result(10)
    with pytest.raises(StoreError):
        store.submit("t1", 6, False)

    assert not real.in_transaction  # rolled back at once, not at the next call
    assert store.held_seqs("t1") == []
    assert store.saved_answers("alice") == {}
    assert not store.is_submitted("alice")
    assert store.stats()["failed_commits"] >= 1

    # The disk works again: a retry is stored and is not taken for a duplicate.
    store._write_conn = real
    assert store.save("t1", 1, "Q1", "x", False) is Result.STORED


def test_full_disk_raises_store_error_and_the_store_recovers(store):
    """A real SQLite error: the database may not grow beyond its current size."""
    conn = store._write_conn
    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    conn.execute(f"PRAGMA max_page_count = {pages}")
    with pytest.raises(StoreError, match="full"):
        store.save("t1", 1, "Q1", "x" * 10_000, False)
    assert store.held_seqs("t1") == []

    conn.execute("PRAGMA max_page_count = 1000000")
    assert store.save("t1", 1, "Q1", "x" * 10_000, False) is Result.STORED


def test_closed_store_refuses_calls(db_path, policy):
    store = AnswerStore(db_path, policy)
    store.close()
    store.close()
    with pytest.raises(StoreError):
        store.create_session("t1", "alice")
    for _ in range(2):
        with pytest.raises(StoreError):
            store.held_seqs("t1")


def test_close_finishes_accepted_writes(db_path, policy):
    store = AnswerStore(db_path, policy, max_wait_ms=10_000)
    writer = BusyWriter(store)
    with ThreadPoolExecutor(6) as pool:
        calls = [pool.submit(store.create_session, f"t{i}", "a") for i in range(5)]
        writer.wait_for_queue(5)
        closing = pool.submit(store.close)
        writer.wait_for_queue(6)  # the stop signal is behind the five calls
        writer.release()
        for call in calls:
            assert call.result(5) is None
        closing.result(5)
    assert query(db_path, "SELECT count(*) FROM sessions") == [(6,)]


# --- Opening ------------------------------------------------------------------


@pytest.mark.parametrize(
    "path", ["/app/exam.db", "/app/data/exam.db", "/data/../app/exam.db"]
)
def test_path_under_app_is_refused(path):
    with pytest.raises(StoreError, match="/app"):
        AnswerStore(path)
    assert not Path(path).exists()


@pytest.mark.skipif(os.name == "nt", reason="symbolic links need extra rights")
def test_symbolic_link_to_app_is_refused(tmp_path):
    (tmp_path / "link").symlink_to("/app")
    with pytest.raises(StoreError, match="/app"):
        AnswerStore(str(tmp_path / "link" / "exam.db"))


def test_path_that_only_looks_like_app_is_allowed():
    assert st._check_path("/application/exam.db").name == "exam.db"


def test_every_connection_is_durable(store):
    conns = [store._write_conn, *list(store._readers.queue)]
    assert len(conns) == 1 + st.READER_CONNECTIONS
    for conn in conns:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert conn.execute("PRAGMA synchronous").fetchone() == (2,)  # 2 is FULL


def test_reopening_reports_rows_and_keeps_data(db_path, policy):
    store = AnswerStore(db_path, policy)
    assert store.row_counts == dict.fromkeys(st.TABLES, 0)
    store.create_session("t1", "alice")
    store.save("t1", 1, "Q1", "x", False)
    store.submit("t1", 2, False)
    store.close()

    store = AnswerStore(db_path, policy)
    assert store.row_counts == {
        "sessions": 1, "requests": 2, "answers": 1, "submissions": 1,
    }
    assert store.get_session("t1").student_id == "alice"
    assert store.save("t1", 1, "Q1", "x", False) is Result.DUPLICATE_OK
    store.close()


def test_damaged_database_is_refused(db_path):
    store = AnswerStore(db_path, PER_SAVE)
    store.create_session("t1", "alice")
    for seq in range(1, 200):
        store.save("t1", seq, f"Q{seq}", "x" * 200, False)
    store.close()
    data = bytearray(Path(db_path).read_bytes())
    data[8192:20480] = b"\xff" * 12288  # overwrite three pages
    Path(db_path).write_bytes(data)
    with pytest.raises(StoreError):
        AnswerStore(db_path, PER_SAVE)


def test_integrity_check_decides_whether_the_store_opens(db_path):
    """The file is readable and only integrity_check notices the bad row."""
    store = AnswerStore(db_path, PER_SAVE)
    store.create_session("t1", "alice")
    store.save("t1", 1, "Q1", "x", False)
    store.close()
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA ignore_check_constraints = ON")
    conn.execute("UPDATE requests SET late = 7")
    conn.commit()
    conn.close()
    with pytest.raises(StoreError, match="damaged"):
        AnswerStore(db_path, PER_SAVE)


@pytest.mark.parametrize(
    "options", [{"policy": "fast"}, {"max_batch": 0}, {"max_wait_ms": -1}]
)
def test_invalid_options_are_refused(db_path, options):
    with pytest.raises(ValueError):
        AnswerStore(db_path, **options)


# --- Load ---------------------------------------------------------------------


def save_many(store, threads=50, each=10):
    def client(number):
        token = f"load{number}"
        store.create_session(token, f"student{number}")
        for seq in range(1, each + 1):
            assert store.save(token, seq, f"Q{seq}", f"{number}-{seq}", False) is Result.STORED

    with ThreadPoolExecutor(threads) as pool:
        for call in [pool.submit(client, i) for i in range(threads)]:
            call.result(60)
    for number in range(threads):
        assert store.held_seqs(f"load{number}") == list(range(1, each + 1))
        assert store.saved_answers(f"student{number}") == {
            f"Q{seq}": f"{number}-{seq}" for seq in range(1, each + 1)
        }


def test_group_commit_batches_concurrent_calls(db_path):
    store = AnswerStore(db_path, GROUP_COMMIT)
    save_many(store)
    stats = store.stats()
    operations = 50 + 50 * 10  # one create_session and ten saves per client
    assert sum(size * n for size, n in stats["batch_sizes"].items()) == operations
    assert stats["commits"] < 500
    assert max(stats["batch_sizes"]) <= st.DEFAULT_MAX_BATCH
    assert len(stats["commit_seconds"]) == stats["commits"]
    store.close()


def test_per_save_commits_every_call(db_path):
    store = AnswerStore(db_path, PER_SAVE)
    save_many(store, threads=20, each=5)
    assert store.stats()["batch_sizes"] == {1: 20 + 20 * 5}
    store.close()


def test_lone_call_is_committed_without_waiting(db_path):
    """max_wait_ms is 5 s here, so any waiting would be obvious."""
    store = AnswerStore(db_path, GROUP_COMMIT, max_wait_ms=5000)
    started = time.monotonic()
    store.create_session("t1", "alice")
    store.save("t1", 1, "Q1", "x", False)
    assert time.monotonic() - started < 2
    assert store.stats()["batch_sizes"] == {1: 2}
    store.close()


def test_batch_waits_for_more_calls_until_max_wait(db_path):
    store = AnswerStore(db_path, GROUP_COMMIT, max_wait_ms=1000)
    writer = BusyWriter(store)
    with ThreadPoolExecutor(3) as pool:
        started = time.monotonic()
        calls = [pool.submit(store.create_session, f"t{i}", "a") for i in range(2)]
        writer.wait_for_queue(2)
        writer.release()
        writer.wait_for_queue(0)  # both are in the batch, which is still open
        calls.append(pool.submit(store.create_session, "t2", "a"))
        for call in calls:
            call.result(10)
        elapsed = time.monotonic() - started
    assert store.stats()["batch_sizes"] == {1: 1, 3: 1}
    assert 0.9 < elapsed < 3  # it waited, but not beyond the limit
    store.close()


def test_calls_are_served_in_order_of_arrival(store):
    """No caller may be overtaken, or some students would wait far longer."""
    entered, release = threading.Event(), threading.Event()

    def hook():
        entered.set()
        assert release.wait(5)

    store._write_conn = CommitHook(store._write_conn, hook)
    threads = []
    for seq in range(1, 21):
        thread = threading.Thread(
            target=store.save, args=("t1", seq, f"Q{seq}", "x", False)
        )
        thread.start()
        threads.append(thread)
        if seq == 1:
            assert entered.wait(5)
        else:
            wait_until(lambda: store.stats()["queue_length"] == seq - 1)
    release.set()
    for thread in threads:
        thread.join(5)
    rows = store._readers.queue[0].execute("SELECT seq FROM requests ORDER BY rowid")
    assert [seq for (seq,) in rows] == list(range(1, 21))


# --- Crash --------------------------------------------------------------------

# Eight threads save without end and print each number only after save() returned.
# os.write() sends each line in one piece, so lines cannot be mixed or held back
# in a buffer.
CRASH_CHILD = """
import itertools, os, sys, threading, time
from store import AnswerStore
store = AnswerStore(sys.argv[1], sys.argv[2])
store.create_session("t1", "alice")
commit_delay = float(sys.argv[3])
if commit_delay:
    class SlowCommit:
        def __init__(self, conn):
            self._conn = conn
        def execute(self, sql, *args):
            if sql == "COMMIT":
                time.sleep(commit_delay)
            return self._conn.execute(sql, *args)
        def __getattr__(self, name):
            return getattr(self._conn, name)
    store._write_conn = SlowCommit(store._write_conn)
numbers = itertools.count(1)
def client():
    for seq in numbers:
        store.save("t1", seq, f"Q{seq}", f"answer {seq}", False)
        os.write(1, f"{seq}\\n".encode())
for _ in range(8):
    threading.Thread(target=client).start()
"""


@pytest.mark.parametrize("commit_delay", [0, 0.03], ids=["normal", "slow_commit"])
@pytest.mark.parametrize("run", range(6))
def test_no_acknowledged_save_is_lost_when_the_process_is_killed(
    db_path, policy, run, commit_delay
):
    """SIGKILL gives the process no chance to clean up.

    A normal commit is so short that a random kill rarely lands inside it. The
    slow_commit runs wait 30 ms before each COMMIT, so most kills do. A store that
    acknowledged before committing would fail there.

    This covers a crash of the server, not a power cut: the operating system
    keeps running, so data that was written but not flushed would also survive.
    """
    rng = random.Random(f"{policy}-{run}")
    most_lines = 20 if commit_delay else 300
    child = subprocess.Popen(
        [sys.executable, "-c", CRASH_CHILD, db_path, policy, str(commit_delay)],
        stdout=subprocess.PIPE,
        env={**os.environ, "PYTHONPATH": str(REPO)},
    )
    try:
        lines = [child.stdout.readline() for _ in range(rng.randint(1, most_lines))]
        time.sleep(rng.uniform(0, 0.02))  # land at any point within a commit
        assert child.poll() is None, "the child ended before it was killed"
    finally:
        child.kill()
    lines += child.stdout.read().splitlines(keepends=True)
    child.stdout.close()
    child.wait(10)
    if os.name != "nt":
        assert child.returncode == -9
    acknowledged = {int(line) for line in lines if line.endswith(b"\n")}
    assert acknowledged

    store = AnswerStore(db_path, policy)
    assert acknowledged <= set(store.held_seqs("t1"))
    answers = store.saved_answers("alice")
    for seq in acknowledged:
        assert answers[f"Q{seq}"] == f"answer {seq}"
    store.close()
