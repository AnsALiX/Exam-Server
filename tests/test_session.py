"""Tests for session.py with a fake clock and a real store."""

import asyncio
import csv
import json
import logging
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import protocol as p
import session as ss
from session import ActionKind, ConnState, ExamConfig, ExamService, Rejection
from store import AnswerStore
from test_store import CommitHook, wait_until

REPO = Path(__file__).parent.parent
START = 1_000_000_000
END = START + 3_600_000
GRACE_END = END + 15_000
TOKEN_END = GRACE_END + 600_000
STUDENTS = {"alice": "pw-a", "bob": "pw-b", "carol": "pw-c"}
UNKNOWN_TOKEN = "0" * 32


class FakeClock:
    def __init__(self):
        self.now = START + 1000

    def __call__(self):
        return self.now


class Exam:
    """A service over a real store, with short helpers for requests."""

    def __init__(self, folder, limits=None, **settings):
        self.folder = folder
        # Most tests log in often while the fake clock stands still. The real limit
        # has tests of its own.
        self.settings = {"max_logins": 1000, **settings}
        self.limits = limits
        self.clock = FakeClock()
        records = {
            student: {"salt": "ab" * 16, "hash": ss.hash_credential(b"\xab" * 16, pw).hex()}
            for student, pw in STUDENTS.items()
        }
        (folder / "credentials.json").write_text(json.dumps({"students": records}))
        questions = [{"question_id": f"Q{i}", "text": "?"} for i in range(1, 11)]
        (folder / "paper.json").write_text(json.dumps({"questions": questions}))
        self.open()

    def open(self):
        self.store = AnswerStore(str(self.folder / "exam.db"))
        config = ExamConfig(
            START,
            END,
            paper_path=str(self.folder / "paper.json"),
            credentials_path=str(self.folder / "credentials.json"),
            **self.settings,
        )
        self.service = ExamService(config, self.store, self.limits, self.clock)

    def close(self):
        self.service.close()
        self.store.close()

    def restart(self):
        self.close()
        self.open()

    def send(self, conn, type, **fields):
        if type not in (p.LOGIN, p.RESUME):
            fields.setdefault("token", conn.token or UNKNOWN_TOKEN)
        return self.service.handle(conn, {"type": type, **fields})

    def login(self, student="alice", ip="10.0.0.1"):
        conn = ConnState(ip)
        result = self.send(conn, p.LOGIN, student_id=student, credential=STUDENTS[student])
        assert result.reply["type"] == "ACK"
        return conn

    def save(self, conn, seq, answer="x", question="Q1"):
        return self.send(conn, p.SAVE, seq=seq, question_id=question, answer=answer)

    def resume(self, token, last_seen_seq=0, ip="10.0.0.2"):
        conn = ConnState(ip)
        return conn, self.send(conn, p.RESUME, token=token, last_seen_seq=last_seen_seq)


@pytest.fixture
def exam(tmp_path):
    exam = Exam(tmp_path)
    yield exam
    exam.close()


def kinds(result):
    return [action.kind for action in result.actions]


def assert_error(result, code, close=False, **fields):
    reply = result.reply
    assert (reply["type"], reply["code"], reply["close"]) == ("ERROR", code, close)
    assert (ActionKind.CLOSE_THIS in kinds(result)) == close
    for name, value in fields.items():
        assert reply[name] == value
    assert result.to_bytes() == p.encode(reply)  # every reply must be sendable


def assert_ack(result, **fields):
    assert result.reply["type"] == "ACK", result.reply
    for name, value in fields.items():
        assert result.reply[name] == value
    assert result.to_bytes() == p.encode(result.reply)


class HeldCommit:
    """Keeps the store's writer inside one COMMIT until release()."""

    def __init__(self, store):
        self._entered, self._release = threading.Event(), threading.Event()
        store._write_conn = CommitHook(store._write_conn, self._hook)

    def _hook(self):
        self._entered.set()
        assert self._release.wait(10)

    def wait(self):
        assert self._entered.wait(10)

    def release(self):
        self._release.set()


def break_store(exam):
    def fail():
        raise sqlite3.OperationalError("disk I/O error")

    real = exam.store._write_conn
    exam.store._write_conn = CommitHook(real, fail)
    return lambda: setattr(exam.store, "_write_conn", real)


# --- Normal exam --------------------------------------------------------------


def test_normal_exam(exam):
    conn = ConnState("10.0.0.1")
    result = exam.send(conn, p.LOGIN, student_id="alice", credential="pw-a")
    assert_ack(result, request="LOGIN", seq=None, exam_end=END, remaining_ms=END - START - 1000)
    assert len(result.reply["token"]) == 32 and result.actions == ()

    result = exam.send(conn, p.GET_PAPER)
    assert_ack(result, saved_answers={})
    assert len(result.reply["paper"]["questions"]) == 10
    assert_ack(exam.save(conn, 1, "ایک"), request="SAVE", seq=1)
    exam.clock.now += 5000
    assert_ack(exam.send(conn, p.HEARTBEAT), remaining_ms=END - START - 6000, seq=None)
    assert_ack(exam.send(conn, p.SUBMIT, seq=2), request="SUBMIT", seq=2)

    assert exam.store.is_submitted("alice")
    assert exam.store.saved_answers("alice") == {"Q1": "ایک"}


def test_tokens_are_random_and_128_bits(exam):
    tokens = {exam.login().token for _ in range(20)}
    assert len(tokens) == 20
    assert all(len(bytes.fromhex(token)) == 16 for token in tokens)


# --- Error table (spec section 5) ---------------------------------------------


def test_bad_frame_closes(exam):
    conn = exam.login()
    result = exam.service.handle_frame_error(conn, p.FrameError("frame length is 0"))
    assert_error(result, "BAD_FRAME", close=True, request=None, seq=None)
    assert result.actions[0].conn is conn


@pytest.mark.parametrize(
    "fields, seq",
    [
        ({"seq": 1, "question_id": "Q1", "answer": "x" * 10_001}, 1),
        ({"seq": 1, "question_id": "Q99", "answer": "x"}, 1),
        ({"seq": 0, "question_id": "Q1", "answer": "x"}, None),
        ({"seq": {"big": "object"}, "question_id": "Q1", "answer": "x"}, None),
        ({"seq": True, "question_id": "Q1", "answer": "x"}, None),
        ({"question_id": "Q1", "answer": "x"}, None),
    ],
)
def test_bad_request_stays_open_and_does_not_echo_bad_values(exam, fields, seq):
    conn = exam.login()
    assert_error(exam.send(conn, p.SAVE, **fields), "BAD_REQUEST", request="SAVE", seq=seq)
    assert_ack(exam.save(conn, 1))


def test_auth_failed_does_not_reveal_whether_the_id_exists(exam):
    wrong_password = exam.send(ConnState("a"), p.LOGIN, student_id="alice", credential="no")
    unknown_id = exam.send(ConnState("a"), p.LOGIN, student_id="nobody", credential="no")
    assert_error(wrong_password, "AUTH_FAILED")
    assert wrong_password == unknown_id


def test_third_failure_closes(exam):
    conn = ConnState("a")
    bad_login = {"student_id": "alice", "credential": "no"}
    assert_error(exam.send(conn, p.LOGIN, **bad_login), "AUTH_FAILED")
    # Both codes share one counter.
    assert_error(exam.send(conn, p.HEARTBEAT), "INVALID_TOKEN")
    assert_error(exam.send(conn, p.LOGIN, **bad_login), "AUTH_FAILED", close=True)


def test_login_still_works_after_two_failures(exam):
    conn = ConnState("a")
    for _ in range(2):
        exam.send(conn, p.LOGIN, student_id="alice", credential="no")
    assert_ack(exam.send(conn, p.LOGIN, student_id="alice", credential="pw-a"))


@pytest.mark.parametrize("type", [p.GET_PAPER, p.SAVE, p.HEARTBEAT, p.SUBMIT])
def test_login_or_resume_must_come_first(exam, type):
    valid_token = exam.login().token
    fields = {
        p.SAVE: {"seq": 1, "question_id": "Q1", "answer": "x"},
        p.SUBMIT: {"seq": 1},
    }.get(type, {})
    # Even a valid token does not help on a connection that has no session.
    result = exam.send(ConnState("b"), type, token=valid_token, **fields)
    assert_error(result, "INVALID_TOKEN", request=type)


def test_token_of_another_session_is_refused(exam):
    alice, bob = exam.login("alice"), exam.login("bob")
    result = exam.send(alice, p.SAVE, token=bob.token, seq=1, question_id="Q1", answer="x")
    assert_error(result, "INVALID_TOKEN")
    assert exam.store.saved_answers("bob") == {}


def test_second_login_or_resume_on_one_connection_is_refused(exam):
    conn = exam.login()
    result = exam.send(conn, p.LOGIN, student_id="bob", credential="pw-b")
    assert_error(result, "BAD_REQUEST")
    assert_error(exam.send(conn, p.RESUME, token=conn.token, last_seen_seq=0), "BAD_REQUEST")
    assert_ack(exam.send(conn, p.HEARTBEAT))


def test_seq_conflict_is_a_bad_request(exam):
    conn = exam.login()
    exam.save(conn, 1, "first")
    assert_error(exam.save(conn, 1, "second"), "BAD_REQUEST", seq=1)
    assert exam.store.saved_answers("alice") == {"Q1": "first"}


def test_duplicate_is_an_ack(exam):
    conn = exam.login()
    assert "code" not in exam.save(conn, 1).reply
    assert_ack(exam.save(conn, 1), code="DUPLICATE_OK", seq=1)


@pytest.mark.parametrize("type", [p.SAVE, p.SUBMIT])
def test_store_error_becomes_overloaded_and_a_retry_works(exam, type):
    conn = exam.login()
    fields = {"question_id": "Q1", "answer": "x"} if type == p.SAVE else {}
    repair = break_store(exam)
    result = exam.send(conn, type, seq=1, **fields)
    assert_error(result, "OVERLOADED", seq=1, retry_after_ms=1000)
    assert not exam.store.is_submitted("alice")
    repair()
    result = exam.send(conn, type, seq=1, **fields)
    assert_ack(result)
    assert "code" not in result.reply


def test_store_error_during_login_leaves_the_old_session_usable(exam):
    old = exam.login()
    repair = break_store(exam)
    conn = ConnState("b")
    result = exam.send(conn, p.LOGIN, student_id="alice", credential="pw-a")
    assert_error(result, "OVERLOADED")
    # The old connection was already detached, so it must be reset and not
    # forgotten. Its token still works.
    assert [(a.kind, a.conn) for a in result.actions] == [(ActionKind.RST_OTHER, old)]
    assert conn.token is None
    repair()
    _, result = exam.resume(old.token)
    assert_ack(result)


# --- Exam times ---------------------------------------------------------------


def test_before_the_start(exam):
    exam.clock.now = START - 5000
    conn = exam.login()  # allowed early
    for result in (
        exam.send(conn, p.GET_PAPER),
        exam.save(conn, 1),
        exam.send(conn, p.SUBMIT, seq=1),
    ):
        assert_error(result, "EXAM_CLOSED", reason="NOT_STARTED", retry_after_ms=5000)
    assert_ack(exam.send(conn, p.HEARTBEAT))
    exam.clock.now = START
    assert_ack(exam.save(conn, 1))


def test_late_saves_are_flagged_and_logged(exam, tmp_path, caplog):
    conn = exam.login()
    for seq, now in [(1, END - 1), (2, END), (3, GRACE_END - 1)]:
        exam.clock.now = now
        assert_ack(exam.save(conn, seq), remaining_ms=max(0, END - now))
    exam.clock.now = GRACE_END
    assert_error(exam.save(conn, 4), "EXAM_CLOSED", reason="ENDED")

    db = sqlite3.connect(tmp_path / "exam.db")
    assert db.execute("SELECT seq, late FROM requests").fetchall() == [(1, 0), (2, 1), (3, 1)]
    db.close()
    late = [r.getMessage() for r in caplog.records if "late SAVE" in r.getMessage()]
    assert len(late) == 2 and "14999 ms" in late[1]


def test_arrival_time_decides_and_not_processing_time(exam):
    conn = exam.login()
    exam.clock.now = GRACE_END + 500  # the server was slow
    message = {"type": "SAVE", "token": conn.token, "seq": 1, "question_id": "Q1", "answer": "x"}
    assert_ack(exam.service.handle(conn, message, arrived_at=GRACE_END - 1))


def test_after_the_end(exam):
    conn = exam.login()
    exam.clock.now = GRACE_END
    for result in (
        exam.send(conn, p.GET_PAPER),
        exam.save(conn, 1),
        exam.send(conn, p.SUBMIT, seq=1),
        exam.send(ConnState("b"), p.LOGIN, student_id="bob", credential="pw-b"),
    ):
        assert_error(result, "EXAM_CLOSED", reason="ENDED")


def test_duplicate_after_the_end_is_confirmed(exam):
    conn = exam.login()
    exam.save(conn, 1, "x")
    exam.clock.now = GRACE_END + 1
    assert_ack(exam.save(conn, 1, "x"), code="DUPLICATE_OK")
    assert_error(exam.save(conn, 1, "changed"), "BAD_REQUEST")
    assert_error(exam.save(conn, 2, "x"), "EXAM_CLOSED", reason="ENDED")
    assert exam.store.held_seqs(conn.token) == [1]


def test_after_submitting(exam):
    conn = exam.login()
    exam.save(conn, 1)
    exam.send(conn, p.SUBMIT, seq=2)
    assert_ack(exam.send(conn, p.SUBMIT, seq=2), code="DUPLICATE_OK")
    assert_ack(exam.save(conn, 1), code="DUPLICATE_OK")
    for result in (
        exam.send(conn, p.SUBMIT, seq=3),
        exam.save(conn, 3),
        exam.send(conn, p.GET_PAPER),
        exam.send(ConnState("b"), p.LOGIN, student_id="alice", credential="pw-a"),
    ):
        assert_error(result, "EXAM_CLOSED", reason="SUBMITTED")
        assert result.actions == ()  # a refused login must not disturb conn
    assert_ack(exam.send(conn, p.HEARTBEAT))


def test_token_expires_ten_minutes_after_the_grace_window(exam):
    conn = exam.login()
    exam.save(conn, 1)
    exam.clock.now = TOKEN_END - 1
    conn, result = exam.resume(conn.token, 1)
    assert_ack(result, held_seqs=[1])
    exam.clock.now = TOKEN_END
    assert_error(exam.send(conn, p.HEARTBEAT), "INVALID_TOKEN")
    assert_error(exam.resume(conn.token)[1], "INVALID_TOKEN")


# --- Second login -------------------------------------------------------------


def test_second_login_replaces_the_first(exam, caplog):
    old = exam.login(ip="10.0.0.1")
    exam.save(old, 1, "kept")
    new = ConnState("10.0.0.9")
    result = exam.send(new, p.LOGIN, student_id="alice", credential="pw-a")

    assert_ack(result, token=new.token)
    (action,) = result.actions
    assert action.kind is ActionKind.CLOSE_OTHER and action.conn is old
    assert (action.message["code"], action.message["close"]) == ("INVALID_TOKEN", True)

    assert exam.save(old, 2).reply is None  # nothing more is accepted from it
    assert_error(exam.resume(old.token)[1], "INVALID_TOKEN")
    assert_ack(exam.send(new, p.GET_PAPER), saved_answers={"Q1": "kept"})
    text = " ".join(r.getMessage() for r in caplog.records if "second login" in r.getMessage())
    assert "alice" in text and "10.0.0.1" in text and "10.0.0.9" in text
    assert old.token not in caplog.text and new.token not in caplog.text


def test_concurrent_logins_leave_exactly_one_valid_session(exam):
    for _ in range(15):
        barrier = threading.Barrier(6)

        def login():
            barrier.wait()
            return exam.login()

        with ThreadPoolExecutor(6) as pool:
            conns = [call.result(20) for call in [pool.submit(login) for _ in range(6)]]
        valid = [c for c in conns if exam.store.get_session(c.token).revoked_at is None]
        assert len(valid) == 1
        assert [c for c in conns if not c.detached] == valid
        assert_ack(exam.send(valid[0], p.HEARTBEAT))


# --- RESUME -------------------------------------------------------------------


def test_resume_example_from_the_spec(exam):
    """Section 10: ACKs for 1 to 3 arrived, 5 was stored, 4 and 6 were not."""
    conn = exam.login()
    for seq in (1, 2, 3, 5):
        exam.save(conn, seq, str(seq), f"Q{seq}")
    conn, result = exam.resume(conn.token, last_seen_seq=3)
    assert_ack(result, held_seqs=[1, 2, 3, 5], submitted=False, exam_end=END, seq=None)

    unacknowledged = [4, 5, 6]
    to_resend = [seq for seq in unacknowledged if seq not in result.reply["held_seqs"]]
    assert to_resend == [4, 6]
    for seq in to_resend:
        result = exam.save(conn, seq, str(seq), f"Q{seq}")
        assert_ack(result)
        assert "code" not in result.reply
    assert exam.store.held_seqs(conn.token) == [1, 2, 3, 4, 5, 6]


def test_resume_resets_the_old_connection(exam):
    old = exam.login()
    new, result = exam.resume(old.token)
    assert [(a.kind, a.conn, a.message) for a in result.actions] == [
        (ActionKind.RST_OTHER, old, None)
    ]
    assert exam.save(old, 1).reply is None
    assert exam.store.held_seqs(old.token) == []
    # The server reports the end of the old one late; the new one must stay.
    exam.service.disconnected(old)
    _, result = exam.resume(old.token)
    assert result.actions[0].conn is new


def test_resume_after_a_normal_disconnect_has_no_actions(exam):
    old = exam.login()
    exam.service.disconnected(old)
    _, result = exam.resume(old.token)
    assert_ack(result)
    assert result.actions == ()


def test_resume_after_a_restart(exam):
    conn = exam.login()
    exam.save(conn, 1, "before the crash")
    exam.restart()
    conn, result = exam.resume(conn.token, 1)
    assert_ack(result, held_seqs=[1], submitted=False)
    assert_ack(exam.send(conn, p.GET_PAPER), saved_answers={"Q1": "before the crash"})
    exam.send(conn, p.SUBMIT, seq=2)
    exam.restart()
    conn, result = exam.resume(conn.token, 2)
    assert_ack(result, held_seqs=[1, 2], submitted=True)
    assert_error(exam.save(conn, 3), "EXAM_CLOSED", reason="SUBMITTED")


def test_resume_with_unknown_token(exam):
    assert_error(exam.resume(UNKNOWN_TOKEN)[1], "INVALID_TOKEN")


def test_resume_reports_a_lost_answer_as_critical(exam, caplog):
    conn = exam.login()
    exam.save(conn, 1)
    _, result = exam.resume(conn.token, last_seen_seq=2)  # 2 was never stored
    assert_ack(result, held_seqs=[1])
    assert [r for r in caplog.records if r.levelno == logging.CRITICAL]


def test_resume_waits_for_a_save_in_progress(exam):
    """The save is inside COMMIT when RESUME arrives. It must be in held_seqs."""
    old = exam.login()
    held = HeldCommit(exam.store)
    with ThreadPoolExecutor(2) as pool:
        save = pool.submit(exam.save, old, 1)
        held.wait()
        resume = pool.submit(exam.resume, old.token)
        wait_until(lambda: old.detached)
        time.sleep(0.05)
        assert not resume.done()
        held.release()
        assert_ack(save.result(10))
        assert_ack(resume.result(10)[1], held_seqs=[1])


def test_takeover_just_before_a_save_is_stored(limited):
    """RESUME wins the race after the save was accepted but before it is stored.

    The limits hook runs at exactly that point. The save must be dropped, because
    the client has already been told what is held.
    """
    old = limited.login()
    resumed = []

    def admit(conn, request_type):
        if request_type == p.SAVE and not resumed:
            resumed.append(limited.resume(old.token)[1])

    limited.limits.admit = admit
    assert limited.save(old, 1).reply is None
    assert_ack(resumed[0], held_seqs=[])
    assert limited.store.held_seqs(old.token) == []


def test_login_while_a_submit_is_being_stored(exam):
    """LOGIN starts before the SUBMIT is durable, so it must check again."""
    old = exam.login()
    held = HeldCommit(exam.store)
    with ThreadPoolExecutor(2) as pool:
        submit = pool.submit(exam.send, old, p.SUBMIT, seq=1)
        held.wait()
        new = ConnState("b")
        login = pool.submit(exam.send, new, p.LOGIN, student_id="alice", credential="pw-a")
        wait_until(lambda: old.detached)
        held.release()
        assert_ack(submit.result(10))
        result = login.result(10)
    assert_error(result, "EXAM_CLOSED", reason="SUBMITTED")
    assert new.token is None
    # The old client can still confirm its submission.
    assert_ack(exam.resume(old.token, 1)[1], submitted=True)


def test_takeovers_from_both_sides_do_not_deadlock(exam):
    token = exam.login().token

    def client(number):
        for round in range(20):
            conn, result = exam.resume(token)
            assert_ack(result)
            # Reply None means that another thread took over, which is expected.
            result = exam.save(conn, number * 1000 + round + 1, "x")
            assert result.reply is None or result.reply["type"] == "ACK"

    with ThreadPoolExecutor(6) as pool:
        for call in [pool.submit(client, i) for i in range(6)]:
            call.result(60)


def test_a_connection_that_died_during_login_is_not_kept(exam):
    conn = ConnState("a")
    held = HeldCommit(exam.store)
    with ThreadPoolExecutor(1) as pool:
        login = pool.submit(exam.send, conn, p.LOGIN, student_id="alice", credential="pw-a")
        held.wait()
        exam.service.disconnected(conn)
        held.release()
        login.result(10)
    assert exam.service._active == {}


# --- Paper --------------------------------------------------------------------


def test_one_paper_at_a_time(exam):
    conn = exam.login()
    assert_ack(exam.send(conn, p.GET_PAPER))
    assert_error(exam.send(conn, p.GET_PAPER), "RATE_LIMITED", retry_after_ms=1000)
    exam.service.paper_sent(conn)
    assert_ack(exam.send(conn, p.GET_PAPER))


def test_cached_paper_gives_the_same_bytes(tmp_path):
    exam = Exam(tmp_path)
    questions = [
        {"question_id": f"Q{i}", "text": 'ٹی سی پی "quoted" \\ \n \U0001f600', "marks": i / 2}
        for i in range(1, 4)
    ]
    paper = {"title": "ایک", "questions": questions, "extra": [None, True, {}]}
    (tmp_path / "paper.json").write_text(json.dumps(paper), encoding="utf-8")
    exam.restart()
    for answers in ({}, {"Q1": 'ہے "x" \\ \n', "Q3": ""}):
        conn = exam.login()
        for seq, (question, answer) in enumerate(answers.items(), 1):
            exam.save(conn, seq, answer, question)
        result = exam.send(conn, p.GET_PAPER)

        uncached = p.make_ack(
            "GET_PAPER",
            None,
            result.reply["remaining_ms"],
            result.reply["server_time"],
            saved_answers=answers,
            paper=paper,
        )
        assert result.frame is not None
        assert result.to_bytes() == p.encode(uncached)
        decoder = p.FrameDecoder(p.Direction.SERVER_TO_CLIENT)
        assert decoder.feed(result.to_bytes()) == [uncached] == [result.reply]
    exam.close()


def test_paper_is_not_encoded_again_for_each_student(exam, monkeypatch):
    conn = exam.login()
    encoded = []
    real = p.to_json
    monkeypatch.setattr(p, "to_json", lambda value: encoded.append(value) or real(value))
    exam.send(conn, p.GET_PAPER)
    assert encoded and not any("paper" in v for v in encoded if isinstance(v, dict))


def test_paper_that_does_not_fit_a_frame_is_refused(tmp_path):
    path = tmp_path / "paper.json"
    # 60 longest answers of 40,000 bytes fit, 70 do not.
    for count, fits in [(60, True), (70, False)]:
        questions = [{"question_id": f"Q{i}", "text": ""} for i in range(count)]
        path.write_text(json.dumps({"questions": questions}))
        if fits:
            assert len(ss.load_paper(str(path))[1]) == count
        else:
            with pytest.raises(ValueError, match="do not fit"):
                ss.load_paper(str(path))


@pytest.mark.parametrize("ids", [[], ["Q1", "Q1"], [""], ["x" * 33], [5]])
def test_paper_with_bad_question_ids_is_refused(tmp_path, ids):
    path = tmp_path / "paper.json"
    path.write_text(json.dumps({"questions": [{"question_id": i} for i in ids]}))
    with pytest.raises(ValueError):
        ss.load_paper(str(path))


# --- Too many logins ----------------------------------------------------------


@pytest.fixture
def strict(tmp_path):
    exam = Exam(tmp_path, max_logins=ExamConfig(START, END).max_logins)
    yield exam
    exam.close()


def try_login(exam, student="alice", password=None):
    conn = ConnState("10.0.0.1")
    password = password or STUDENTS[student]
    return conn, exam.send(conn, p.LOGIN, student_id=student, credential=password)


def test_at_most_3_logins_per_student_in_60_s(strict):
    conns = []
    for _ in range(3):
        conns.append(strict.login())
        strict.clock.now += 10_000
    refused, result = try_login(strict)
    assert_error(result, "RATE_LIMITED", close=True, retry_after_ms=30_000)
    assert refused.token is None  # so limits.py gives nothing back

    # The current session is not disturbed, and can still move by RESUME.
    assert_ack(strict.save(conns[2], 1))
    assert not conns[2].detached
    assert_ack(strict.resume(conns[2].token, 1)[1], held_seqs=[1])
    strict.login("bob")  # other students are unaffected

    strict.clock.now += 29_999
    assert_error(try_login(strict)[1], "RATE_LIMITED", close=True, retry_after_ms=1)
    strict.clock.now += 1
    strict.login()  # refused attempts did not extend the wait
    assert_error(try_login(strict)[1], "RATE_LIMITED", close=True, retry_after_ms=10_000)


@pytest.mark.parametrize(
    "now, wait",
    [
        (END - 60_001, 60_000),
        (END - 60_000, 5_000),
        (END, 5_000),
        (GRACE_END - 1, 5_000),
    ],
)
def test_login_wait_is_short_near_the_deadline(strict, now, wait):
    strict.clock.now = now
    for _ in range(3):
        strict.login()
    assert_error(try_login(strict)[1], "RATE_LIMITED", close=True, retry_after_ms=wait)


def test_short_login_waits_stay_short_near_the_deadline(strict):
    strict.clock.now = END - 58_000
    for _ in range(3):
        strict.login()
    strict.clock.now += 59_000
    assert_error(try_login(strict)[1], "RATE_LIMITED", close=True, retry_after_ms=1_000)
    strict.clock.now += 1_000
    strict.login()  # the limit itself is the same as always


def test_failed_logins_do_not_count(strict):
    for _ in range(10):
        assert_error(try_login(strict, password="wrong")[1], "AUTH_FAILED")
    for _ in range(3):
        strict.login()
    # A stranger cannot find out that the student has been logging in.
    assert_error(try_login(strict, password="wrong")[1], "AUTH_FAILED")


def test_login_limit_survives_a_clock_that_is_set_back(strict):
    for _ in range(3):
        strict.login()
    strict.clock.now -= 500
    strict.login()


def test_login_limit_is_exact_with_threads(strict):
    with ThreadPoolExecutor(10) as pool:
        replies = list(pool.map(lambda _: try_login(strict)[1].reply["type"], range(10)))
    assert replies.count("ACK") == 3


# --- Too many invalid requests ------------------------------------------------


def test_after_20_bad_requests_the_connection_is_closed(exam):
    conn, other = exam.login(), exam.login("bob")
    assert_ack(exam.save(conn, 1, "first"))
    causes = [
        lambda: exam.save(conn, 0),  # invalid field
        lambda: exam.save(conn, 2, question="Q99"),  # not in the paper
        lambda: exam.save(conn, 1, "changed"),  # seq used with other content
        lambda: exam.send(conn, p.RESUME, token=conn.token, last_seen_seq=0),
    ]
    for i in range(20):
        assert_error(causes[i % 4](), "BAD_REQUEST")
        assert_ack(exam.send(conn, p.HEARTBEAT))  # valid ones do not reset the count
    result = exam.save(conn, 1, "changed")
    assert_error(result, "BAD_FRAME", close=True, request="SAVE", seq=1)
    assert_error(exam.save(other, 0), "BAD_REQUEST")  # counted per connection

    # The session is still good on a new connection.
    new, result = exam.resume(conn.token, 1)
    assert_ack(result, held_seqs=[1])
    assert_error(exam.save(new, 0), "BAD_REQUEST")


def test_limit_of_bad_requests_applies_before_login_and_after_the_end(exam):
    stranger, student = ConnState("10.0.0.9"), exam.login()
    assert_ack(exam.save(student, 1, "first"))
    exam.clock.now = GRACE_END
    for send in (
        lambda: exam.send(stranger, p.LOGIN, student_id=""),
        lambda: exam.save(student, 1, "changed"),
    ):
        for _ in range(20):
            assert_error(send(), "BAD_REQUEST")
        assert_error(send(), "BAD_FRAME", close=True)


# --- Limits hook --------------------------------------------------------------


class RecordingLimits:
    def __init__(self):
        self.rejection = None
        self.events = []

    def admit(self, conn, request_type):
        self.events.append(("admit", request_type))
        return self.rejection

    def release(self, conn, request_type):
        self.events.append(("release", request_type))

    def count_rejected(self, conn):
        self.events.append(("rejected",))


@pytest.fixture
def limited(tmp_path):
    exam = Exam(tmp_path, RecordingLimits())
    yield exam
    exam.close()


def test_limits_can_refuse_a_request(limited):
    conn = limited.login()
    limited.save(conn, 1)
    limited.limits.rejection = Rejection(p.RATE_LIMITED, 700, close=False)
    # Limits come before the duplicate check.
    assert_error(limited.save(conn, 1), "RATE_LIMITED", seq=1, retry_after_ms=700)
    limited.limits.rejection = Rejection(p.OVERLOADED, 2000, close=True)
    result = limited.send(ConnState("b"), p.LOGIN, student_id="bob", credential="pw-b")
    assert_error(result, "OVERLOADED", close=True, retry_after_ms=2000)


def test_every_admitted_request_is_released(limited):
    conn = limited.login()
    break_store(limited)
    limited.save(conn, 1)  # fails in the store
    limited.save(conn, 1, question="Q99")  # refused after admit()
    events = limited.limits.events
    assert events.count(("admit", "SAVE")) == events.count(("release", "SAVE")) == 2


def test_requests_refused_before_the_limits_are_counted(limited):
    conn = limited.login()
    limited.limits.events.clear()
    limited.save(conn, 0)
    limited.send(conn, p.HEARTBEAT, token=UNKNOWN_TOKEN)
    assert limited.limits.events == [("rejected",), ("rejected",)]


# --- Finalizing ---------------------------------------------------------------


def test_finalize(exam):
    alice, bob, _ = exam.login("alice"), exam.login("bob"), exam.login("carol")
    exam.save(alice, 1)
    exam.save(bob, 1)
    exam.send(bob, p.SUBMIT, seq=2)
    with pytest.raises(ValueError):
        exam.service.finalize()
    exam.clock.now = GRACE_END
    assert exam.service.finalize() == 1
    assert exam.store.is_submitted("alice") and not exam.store.is_submitted("carol")
    assert_ack(exam.save(alice, 1), code="DUPLICATE_OK")
    assert exam.service.finalize() == 0


class SlowSave:
    """Holds store.save() before it reaches the store's queue."""

    def __init__(self, store):
        self._real = store.save
        self.entered, self.release = threading.Event(), threading.Event()
        store.save = self

    def __call__(self, *args):
        self.entered.set()
        assert self.release.wait(10)
        return self._real(*args)


def save_message(conn, seq=1):
    return {"type": "SAVE", "token": conn.token, "seq": seq, "question_id": "Q1", "answer": "x"}


@pytest.mark.parametrize("delay", [HeldCommit, SlowSave], ids=["in commit", "before queue"])
def test_save_just_before_grace_end_is_stored_and_acknowledged(exam, delay):
    alice, bob = exam.login("alice"), exam.login("bob")
    held = delay(exam.store)
    entered, release = (
        (held.entered.wait, held.release.set) if delay is SlowSave else (held.wait, held.release)
    )
    exam.clock.now = GRACE_END - 1
    with ThreadPoolExecutor(2) as pool:
        save = pool.submit(exam.save, alice, 1)
        entered()
        exam.clock.now = GRACE_END
        finalize = pool.submit(exam.service.finalize)
        time.sleep(0.1)
        assert not finalize.done()
        # What arrives now is too late, whether or not the drain has finished.
        assert_error(exam.save(bob, 1), "EXAM_CLOSED", reason="ENDED")
        release()
        assert_ack(save.result(10), seq=1)
        assert finalize.result(10) == 1
    assert exam.store.saved_answers("alice") == {"Q1": "x"}
    assert exam.store.is_submitted("alice") and not exam.store.is_submitted("bob")


@pytest.mark.parametrize("type", [p.SAVE, p.SUBMIT])
def test_request_in_time_is_accepted_even_after_finalizing(exam, type):
    """The server received it in time but passed it on only now."""
    conn = exam.login()
    exam.clock.now = GRACE_END
    assert exam.service.finalize() == 0
    message = save_message(conn)
    if type == p.SUBMIT:
        message = {"type": "SUBMIT", "token": conn.token, "seq": 1}
    assert_ack(exam.service.handle(conn, message, arrived_at=GRACE_END - 1))
    assert exam.store.held_seqs(conn.token) == [1]
    assert exam.store.is_submitted("alice")


def test_drain_timeout_is_critical_and_loses_nothing(tmp_path, caplog):
    exam = Exam(tmp_path, drain_timeout_ms=50)
    conn = exam.login()
    slow = SlowSave(exam.store)
    exam.clock.now = GRACE_END - 1
    with ThreadPoolExecutor(1) as pool:
        save = pool.submit(exam.save, conn, 1)
        assert slow.entered.wait(10)
        exam.clock.now = GRACE_END
        assert exam.service.finalize() == 0
        assert [r for r in caplog.records if r.levelno == logging.CRITICAL]
        assert not exam.store.is_submitted("alice")
        slow.release.set()
        assert_ack(save.result(10))
    assert exam.store.is_submitted("alice")
    exam.close()


def test_requests_after_grace_end_do_not_hold_up_the_drain(limited):
    """Otherwise clients that keep sending could delay the end of the exam."""
    conn = limited.login()
    entered, release = threading.Event(), threading.Event()

    def admit(conn, request_type):
        entered.set()
        assert release.wait(10)

    limited.limits.admit = admit
    limited.clock.now = GRACE_END
    with ThreadPoolExecutor(1) as pool:
        late = pool.submit(limited.save, conn, 1)
        assert entered.wait(10)
        started = time.monotonic()
        limited.service.finalize()
        assert time.monotonic() - started < 5
        release.set()
        assert_error(late.result(10), "EXAM_CLOSED", reason="ENDED")


def test_failed_requests_do_not_block_the_drain(exam):
    conn = exam.login()
    repair = break_store(exam)
    assert_error(exam.save(conn, 1), "OVERLOADED")
    assert_error(exam.save(conn, 0), "BAD_REQUEST")
    repair()
    exam.clock.now = GRACE_END
    started = time.monotonic()
    exam.service.finalize()
    assert time.monotonic() - started < 5  # the limit is 30 s


# --- Asyncio ------------------------------------------------------------------


def test_async_handler_does_not_block_the_event_loop(exam):
    alice, bob = exam.login("alice"), exam.login("bob")
    held = HeldCommit(exam.store)

    async def scenario():
        message = {
            "type": "SAVE", "token": alice.token, "seq": 1, "question_id": "Q1", "answer": "x",
        }
        save = asyncio.create_task(exam.service.handle_async(alice, message))
        await asyncio.to_thread(held.wait)
        # The save is stuck on the disk, but other clients are still served.
        heartbeat = {"type": "HEARTBEAT", "token": bob.token}
        result = await asyncio.wait_for(exam.service.handle_async(bob, heartbeat), 5)
        assert_ack(result)
        assert not save.done()
        held.release()
        assert_ack(await asyncio.wait_for(save, 10), seq=1)

    asyncio.run(scenario())


def test_finalize_waits_for_requests_that_have_no_worker_yet(tmp_path):
    """One worker is busy, so the second save is only waiting in the executor."""
    exam = Exam(tmp_path, workers=1)
    alice, bob = exam.login("alice"), exam.login("bob")
    slow = SlowSave(exam.store)
    exam.clock.now = GRACE_END - 1

    async def scenario():
        saves = [
            asyncio.create_task(exam.service.handle_async(conn, save_message(conn)))
            for conn in (alice, bob)
        ]
        await asyncio.to_thread(slow.entered.wait, 10)
        exam.clock.now = GRACE_END
        finalize = asyncio.create_task(asyncio.to_thread(exam.service.finalize))
        await asyncio.sleep(0.1)
        assert not finalize.done()
        # The client of the waiting save disconnects. It is processed anyway.
        saves[1].cancel()
        slow.release.set()
        assert_ack(await saves[0])
        assert await finalize == 2

    asyncio.run(scenario())
    assert exam.store.held_seqs(bob.token) == [1]
    exam.close()


# --- Generators and credentials -----------------------------------------------


def run_script(name, *args):
    return subprocess.run(
        [sys.executable, str(REPO / "scripts" / name), *map(str, args)],
        capture_output=True,
        text=True,
    )


def test_2000_generated_credentials_verify_quickly(tmp_path):
    result = run_script("gen_credentials.py", 2000, "--out", tmp_path)
    assert result.returncode == 0, result.stderr
    with open(tmp_path / "credentials.csv", encoding="utf-8") as file:
        rows = list(csv.DictReader(file))
    assert [rows[0]["student_id"], rows[-1]["student_id"], len(rows)] == ["S0001", "S2000", 2000]
    hashed = (tmp_path / "credentials.db.json").read_text()
    assert not any(row["password"] in hashed for row in rows)

    credentials = ss.Credentials(str(tmp_path / "credentials.db.json"))
    started = time.process_time()
    assert all(credentials.verify(r["student_id"], r["password"]) for r in rows)
    seconds = time.process_time() - started
    print(f"2,000 verifications: {seconds * 1000:.1f} ms CPU")
    assert seconds < 1  # the burst in E2 lasts 10 s
    assert not credentials.verify("S0001", rows[1]["password"])


def test_existing_credentials_are_not_replaced_by_accident(tmp_path):
    run_script("gen_credentials.py", 1, "--out", tmp_path)
    before = (tmp_path / "credentials.csv").read_text()
    assert run_script("gen_credentials.py", 1, "--out", tmp_path).returncode != 0
    assert (tmp_path / "credentials.csv").read_text() == before
    assert run_script("gen_credentials.py", 1, "--out", tmp_path, "--force").returncode == 0
    assert (tmp_path / "credentials.csv").read_text() != before


def test_generated_papers_load_and_are_reproducible(tmp_path):
    for folder in ("a", "b"):
        result = run_script("gen_paper.py", "--out", tmp_path / folder)
        assert result.returncode == 0, result.stderr
    for name, questions, size in [
        ("paper_small.json", 10, 20 * 1024),
        ("paper_large.json", 40, 512 * 1024),
    ]:
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes()
        paper, ids = ss.load_paper(str(tmp_path / "a" / name))
        assert len(ids) == questions
        assert len(json.dumps(paper, separators=(",", ":"))) == size
