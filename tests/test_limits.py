"""Tests for limits.py with a fake clock."""

import asyncio
import heapq
import logging
import random
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import metrics as m
import protocol as p
from limits import LimitsConfig, RetryQueue, ServerLimits, TimeoutPolicy, TokenBucket
from metrics import Metrics
from session import ConnState, ExamConfig
from test_session import END, GRACE_END, START, Exam, FakeClock, assert_ack, assert_error

LAB = "10.0.0.1"  # the campus lab behind NAT


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Lab:
    """ServerLimits with a fake clock, and the calls that a server would make."""

    def __init__(self, **config):
        self.clock = Clock()
        self.wall_clock = FakeClock()  # just after the start of the exam
        self.metrics = Metrics()
        self.limits = ServerLimits(
            LimitsConfig(**config),
            ExamConfig(START, END),
            self.metrics,
            self.clock,
            self.wall_clock,
        )
        self._tokens = 0

    def connect(self, ip=LAB):
        conn = ConnState(ip)
        return conn, self.limits.connection_opened(conn)

    def request(self, conn, kind=p.SAVE, token=None):
        """One complete request. token is what session.py sets during a LOGIN."""
        self.limits.request_arrived(conn)
        rejection = self.limits.admit(conn, kind)
        if rejection is None:
            conn.token = token or conn.token
            self.limits.release(conn, kind)
        self.limits.request_replied(conn)
        return rejection

    def login(self, ip=LAB):
        conn, rejection = self.connect(ip)
        assert rejection is None
        self._tokens += 1
        assert self.request(conn, p.LOGIN, token=f"token-{self._tokens}") is None
        return conn

    def stat(self, name):
        return self.limits.stats()[name]

    def rejections(self):
        """All refusals recorded in the metrics, without the zeros."""
        counters = self.metrics.snapshot()["counters"]
        return {
            name.removeprefix("rejections."): count
            for name, count in counters.items()
            if name.startswith("rejections.") and count
        }


@pytest.fixture
def lab():
    lab = Lab()
    yield lab
    lab.metrics.close()


def fields(rejection):
    return rejection.code, rejection.close


# --- Settings -----------------------------------------------------------------


def test_defaults_are_those_of_the_spec():
    c = LimitsConfig()
    assert (c.max_connections, c.max_in_flight, c.max_close_wait) == (2500, 2000, 200)
    assert c.max_requests_per_connection == 8
    assert (c.ip_connections_per_second, c.ip_burst, c.ip_max_not_logged_in) == (100, 200, 200)
    assert (c.token_requests_per_second, c.token_burst) == (5, 20)
    t = TimeoutPolicy()
    assert (t.first_frame, t.read, t.idle, t.write, t.close_wait) == (10, 10, 45, 30, 1)


def test_bad_settings_are_refused():
    with pytest.raises(ValueError):
        LimitsConfig(max_connections=0)
    with pytest.raises(ValueError):
        LimitsConfig(overload_retry_ms=9000)
    with pytest.raises(ValueError):
        TimeoutPolicy(read=-1)


# --- Before login: one address for a whole lab --------------------------------


def test_1000_logins_from_one_address_in_10_s_are_all_accepted(lab):
    for _ in range(1000):
        lab.login()
        lab.clock.now += 0.01
    assert lab.rejections() == {}
    assert lab.stat("connections") == 1000


def test_1000_logins_in_1_s_are_spread_by_the_retry_times(lab):
    """Clients follow spec section 13: wait retry_after_ms plus a random time."""
    rng = random.Random(1)
    start = lab.clock.now
    # Logins take 1 s here, as on a busy server. If they were instant, none would be
    # refused, because each returns its token.
    events = [(start + i / 1000, i, 0, None) for i in range(1000)]
    first_waits, attempts_needed = [], []
    while events:
        at, client, attempt, conn = heapq.heappop(events)
        lab.clock.now = at
        if conn is not None:
            lab.request(conn, p.LOGIN, token=f"t{client}")
            attempts_needed.append(attempt)
            continue
        conn, rejection = lab.connect()
        if rejection is None:
            heapq.heappush(events, (at + 1, client, attempt, conn))
            continue
        assert fields(rejection) == (p.RATE_LIMITED, True)
        assert 1 <= rejection.retry_after_ms <= 5000
        if attempt == 0:
            first_waits.append(rejection.retry_after_ms)
        wait = rejection.retry_after_ms / 1000 + rng.uniform(0, min(30, 2 * 2**attempt))
        heapq.heappush(events, (at + wait, client, attempt + 1, None))

    # 200 connections may wait for their login at the same time.
    assert len(first_waits) == 800
    # The first is asked to come back soon, the others one after the other.
    assert first_waits[0] <= 10 and first_waits == sorted(first_waits)
    assert first_waits[-1] == 5000
    assert len(attempts_needed) == 1000
    assert max(attempts_needed) <= 10  # the client gives up after 10
    assert lab.stat("connections") == 1000
    # 200 at a time, each taking 1 s.
    assert 5 <= lab.clock.now - start < 30


def visit(lab):
    """Connect and leave without logging in."""
    conn, rejection = lab.connect()
    lab.limits.connection_closed(conn)
    return rejection


def test_coming_back_exactly_on_time_is_accepted(lab):
    assert all(visit(lab) is None for _ in range(200))
    for _ in range(50):
        rejection = visit(lab)
        lab.clock.now += rejection.retry_after_ms / 1000
        assert visit(lab) is None


def test_a_whole_lab_resumes_within_3_s_after_a_restart(tmp_path, lab):
    exam = Exam(tmp_path)
    tokens = [f"{i:032x}" for i in range(1000)]
    for i, token in enumerate(tokens):
        exam.store.create_session(token, f"S{i}")
    exam.limits = lab.limits
    exam.restart()

    start, took = lab.clock.now, 0.2  # from connecting to the end of RESUME
    events = [(start + i * 0.0028, i, None) for i in range(1000)]
    while events:
        lab.clock.now, i, conn = heapq.heappop(events)
        if conn is None:
            conn, rejection = lab.connect()
            assert rejection is None
            heapq.heappush(events, (lab.clock.now + took, i, conn))
        else:
            assert_ack(serve(lab, exam, conn, p.RESUME, token=tokens[i], last_seen_seq=0))
    exam.close()
    assert lab.clock.now - start <= 3
    assert lab.rejections() == {}
    assert lab.stat("connections") == 1000


@pytest.mark.parametrize("tries_to_log_in", [False, True], ids=["silent", "failed login"])
def test_connections_that_never_log_in_still_use_up_the_rate(lab, tries_to_log_in):
    accepted = 0
    for _ in range(10_000):  # 1,000 per second for 10 s
        conn, rejection = lab.connect()
        if rejection is None:
            accepted += 1
            if tries_to_log_in:
                lab.request(conn, p.LOGIN)  # session.py sets no token
        else:
            assert fields(rejection) == (p.RATE_LIMITED, True)
        lab.limits.connection_closed(conn)
        lab.clock.now += 0.001
    assert accepted == pytest.approx(200 + 100 * 10, abs=2)


def test_the_token_is_returned_only_once(lab):
    assert all(visit(lab) is None for _ in range(199))
    student = lab.login()  # takes the last token and returns it
    lab.request(student)
    lab.limits.connection_closed(student)
    assert visit(lab) is None
    assert visit(lab).code == p.RATE_LIMITED


# --- Near the deadline --------------------------------------------------------


@pytest.mark.parametrize(
    "now, longest",
    [
        (END - 60_001, 5000),
        (END - 60_000, 1000),
        (END, 1000),
        (GRACE_END - 1, 1000),
        (GRACE_END, 5000),
    ],
)
def test_waiting_times_are_short_near_the_deadline(now, longest):
    full, lab = Lab(max_connections=1), Lab()
    full.wall_clock.now = lab.wall_clock.now = now
    full.connect()
    overload = [full.connect()[1].retry_after_ms for _ in range(5000)]
    assert max(overload) == longest
    assert overload[0] == min(longest, 2001)

    waits = [r.retry_after_ms for _ in range(1000) if (r := visit(lab)) is not None]
    assert waits[0] == 10 and max(waits) == longest  # short ones stay as they are


def test_1000_logged_in_students_behind_one_address_are_unaffected(lab):
    students = []
    for _ in range(1000):
        students.append(lab.login())
        lab.clock.now += 0.01
    # Someone at the same address now uses up the login allowance.
    while lab.connect()[1] is None:
        pass
    assert all(lab.request(student) is None for student in students)
    assert lab.stat("connections") >= 1000


def test_at_most_200_connections_that_are_not_logged_in(lab):
    waiting = []
    for _ in range(200):
        conn, rejection = lab.connect()
        assert rejection is None
        waiting.append(conn)
        lab.clock.now += 0.1  # so slowly that the rate is not the reason
    _, rejection = lab.connect()
    assert fields(rejection) == (p.RATE_LIMITED, True)
    assert 0 < rejection.retry_after_ms <= 5000
    assert lab.rejections() == {"before_login.ip_connections": 1}
    assert lab.connect("10.0.0.2")[1] is None  # other addresses are unaffected

    # A login frees the place at once, and so does a closed connection.
    lab.request(waiting[0], p.LOGIN, token="t")
    assert lab.connect()[1] is None
    assert lab.connect()[1] is not None
    lab.limits.connection_closed(waiting[1])
    assert lab.connect()[1] is None


def test_a_failed_login_still_counts_for_the_address():
    lab = Lab(ip_max_not_logged_in=1)
    conn, _ = lab.connect()
    assert lab.request(conn, p.LOGIN) is None  # session.py sets no token
    assert lab.connect()[1] is not None


def test_a_closed_connection_frees_its_address_only_once():
    lab = Lab(ip_max_not_logged_in=1)
    for _ in range(3):
        lab.limits.connection_closed(lab.login())  # already freed by the login
    assert lab.connect()[1] is None
    assert lab.connect()[1] is not None


# --- After login: per token ---------------------------------------------------


def test_abusive_token_is_slowed_down_alone(lab):
    abuser, student = lab.login(), lab.login()
    accepted = 0
    for step in range(10_000):  # 1,000 requests per second for 10 s
        rejection = lab.request(abuser)
        if rejection is None:
            accepted += 1
        else:
            assert fields(rejection) == (p.RATE_LIMITED, False)
            assert 1 <= rejection.retry_after_ms <= 200
        if step % 250 == 0:
            assert lab.request(student) is None
        lab.clock.now += 0.001
    assert accepted == pytest.approx(20 + 5 * 10, abs=1)
    assert set(lab.rejections()) == {"after_login.token_rate"}


def test_reconnecting_does_not_refill_the_bucket(lab):
    old = lab.login()
    while lab.request(old) is None:
        pass
    new, _ = lab.connect()
    lab.request(new, p.RESUME, token=old.token)
    old.detached = True
    lab.limits.connection_closed(old)
    assert fields(lab.request(new)) == (p.RATE_LIMITED, False)
    assert lab.stat("token_entries") == 1


def test_resume_after_the_old_connection_ended(lab, caplog):
    old = lab.login()
    lab.limits.connection_closed(old)
    lab.request(lab.connect()[0], p.RESUME, token=old.token)
    assert "two active connections" not in caplog.text


def test_invalid_requests_count_towards_the_rate(lab):
    conn = lab.login()
    for _ in range(20):
        lab.limits.request_arrived(conn)
        lab.limits.count_rejected(conn)
        lab.limits.request_replied(conn)
    assert lab.request(conn).code == p.RATE_LIMITED
    assert lab.stat("in_flight") == 0


def test_two_active_connections_on_one_token_are_reported(lab, caplog):
    first, second = lab.login(), lab.connect()[0]
    with caplog.at_level(logging.CRITICAL):
        lab.request(second, p.RESUME, token=first.token)
    assert "two active connections" in caplog.text


# --- Requests waiting and in progress -----------------------------------------


def test_9th_waiting_request_is_refused_in_order(lab):
    conn = lab.login()
    for _ in range(9):
        lab.limits.request_arrived(conn)
    for _ in range(8):
        assert lab.limits.admit(conn, p.SAVE) is None
        lab.limits.release(conn, p.SAVE)
    rejection = lab.limits.admit(conn, p.SAVE)
    assert fields(rejection) == (p.RATE_LIMITED, False)
    assert rejection.retry_after_ms == 200
    assert lab.rejections() == {"after_login.connection_requests": 1}
    # Written replies make room again.
    for _ in range(9):
        lab.limits.request_replied(conn)
    assert lab.request(conn) is None
    assert lab.stat("in_flight") == 0


def test_before_login_too_many_waiting_requests_close_the_connection(lab):
    conn, _ = lab.connect()
    for _ in range(9):
        lab.limits.request_arrived(conn)
    for _ in range(8):
        lab.limits.admit(conn, p.LOGIN)
        lab.limits.release(conn, p.LOGIN)
    assert fields(lab.limits.admit(conn, p.LOGIN)) == (p.RATE_LIMITED, True)


def test_in_flight_limit_is_overloaded_and_stays_open():
    lab = Lab(max_in_flight=3)
    students = [lab.login() for _ in range(4)]
    for student in students:
        lab.limits.request_arrived(student)
    assert all(lab.limits.admit(s, p.SAVE) is None for s in students[:3])
    rejection = lab.limits.admit(students[3], p.SAVE)
    assert fields(rejection) == (p.OVERLOADED, False)
    assert 2000 <= rejection.retry_after_ms <= 5000
    assert lab.rejections() == {"after_login.in_flight": 1}
    lab.limits.request_replied(students[3])
    lab.limits.release(students[0], p.SAVE)
    assert lab.request(students[3]) is None


def test_connection_limit_is_overloaded_and_closes():
    lab = Lab(max_connections=3)
    conns = [lab.connect(f"10.0.1.{i}")[0] for i in range(3)]
    refused, rejection = lab.connect("10.0.1.9")
    assert fields(rejection) == (p.OVERLOADED, True)
    assert 2000 <= rejection.retry_after_ms <= 5000
    assert lab.rejections() == {"before_login.max_connections": 1}
    assert lab.stat("ip_entries") == 3  # a flood at the limit costs no memory
    lab.limits.connection_closed(refused)  # never had a place to give back
    assert lab.connect("10.0.1.9")[1] is not None
    lab.limits.connection_closed(conns[0])
    lab.limits.connection_closed(conns[0])  # a second call changes nothing
    assert lab.connect("10.0.1.9")[1] is None
    assert lab.connect("10.0.1.8")[1] is not None


def test_overload_asks_clients_to_return_one_after_the_other():
    lab = Lab(max_connections=1)
    lab.connect()
    waits = [lab.connect()[1].retry_after_ms for _ in range(5000)]
    assert waits[0] == pytest.approx(2001, abs=1)
    assert waits[1000] == pytest.approx(3001, abs=1)
    assert waits[-1] == 5000
    lab.clock.now += 10  # the rush is over
    assert lab.connect()[1].retry_after_ms == pytest.approx(2001, abs=1)


def test_closing_frees_requests_that_were_never_handled(lab):
    conn = lab.login()
    for _ in range(9):
        lab.limits.request_arrived(conn)
    assert lab.stat("in_flight") == 8
    lab.limits.connection_closed(conn)
    stats = lab.limits.stats()
    assert stats["in_flight"] == stats["connections"] == 0


def test_close_wait_limit(lab):
    conns = [ConnState(LAB) for _ in range(201)]
    assert all(lab.limits.enter_close_wait(conn) for conn in conns[:200])
    assert not lab.limits.enter_close_wait(conns[200])
    assert lab.metrics.snapshot()["counters"]["close_wait_full"] == 1
    lab.limits.connection_closed(conns[0])
    assert lab.limits.enter_close_wait(conns[200])


def test_forgotten_calls_of_a_server_are_noticed(lab, caplog):
    assert fields(lab.limits.admit(ConnState(LAB), p.SAVE)) == (p.OVERLOADED, True)
    assert "not registered" in caplog.text
    assert lab.limits.admit(lab.login(), p.SAVE) is not None
    assert "without request_arrived" in caplog.text
    assert lab.stat("in_flight") == 0


def test_every_refusal_is_counted_by_code(lab):
    while lab.connect()[1] is None:
        pass
    full = Lab(max_connections=1)
    full.connect()
    full.connect()
    assert lab.metrics.snapshot()["counters"]["rejected.RATE_LIMITED"] == 1
    assert full.metrics.snapshot()["counters"]["rejected.OVERLOADED"] == 1


# --- With the real ExamService ------------------------------------------------


@pytest.fixture
def exam(tmp_path, lab):
    exam = Exam(tmp_path, lab.limits)
    yield exam
    exam.close()


def serve(lab, exam, conn, kind, **values):
    lab.limits.request_arrived(conn)
    result = exam.send(conn, kind, **values)
    lab.limits.request_replied(conn)
    return result


def test_login_resume_and_limits_together(lab, exam, caplog):
    old, _ = lab.connect()
    assert_ack(serve(lab, exam, old, p.LOGIN, student_id="alice", credential="pw-a"))
    save = {"question_id": "Q1", "answer": "x"}
    for seq in range(1, 21):
        assert_ack(serve(lab, exam, old, p.SAVE, seq=seq, **save))
    assert_error(
        serve(lab, exam, old, p.SAVE, seq=21, **save), p.RATE_LIMITED, retry_after_ms=200
    )

    new, _ = lab.connect()
    assert_ack(serve(lab, exam, new, p.RESUME, token=old.token, last_seen_seq=20))
    assert old.detached
    lab.limits.connection_closed(old)
    lab.clock.now += 0.2
    assert_ack(serve(lab, exam, new, p.SAVE, seq=21, **save))
    assert "two active connections" not in caplog.text
    assert lab.limits.stats() == {
        "connections": 1, "close_wait": 0, "in_flight": 0, "ip_entries": 1, "token_entries": 1,
    }


def test_too_many_logins_do_not_get_the_address_token_back(tmp_path):
    lab = Lab(ip_burst=2, ip_connections_per_second=0.001)
    exam = Exam(tmp_path, lab.limits, max_logins=3)
    for expected in ("ACK", "ACK", "ACK", "ERROR", "ERROR"):
        conn, rejection = lab.connect()
        assert rejection is None
        login = {"student_id": "alice", "credential": "pw-a"}
        assert serve(lab, exam, conn, p.LOGIN, **login).reply["type"] == expected
        lab.limits.connection_closed(conn)
    assert lab.connect()[1].code == p.RATE_LIMITED
    exam.close()


def test_refused_connection_gets_a_closing_reply(exam):
    lab = Lab(max_connections=1)
    lab.connect()
    conn, rejection = lab.connect()
    assert_error(exam.service.reject(conn, rejection), p.OVERLOADED, close=True)


# --- Memory -------------------------------------------------------------------


def test_100000_addresses_do_not_fill_the_memory(lab):
    student = lab.login()
    for i in range(100_000):  # all at the same moment, so none can expire
        conn, rejection = lab.connect(f"10.{i >> 16}.{i >> 8 & 255}.{i & 255}")
        assert rejection is None
        lab.limits.connection_closed(conn)
        assert lab.stat("ip_entries") <= 10_000
    assert lab.stat("ip_entries") == 10_000
    assert lab.request(student) is None
    assert lab.login("192.168.0.1")  # new students still get in at the cap


def test_idle_entries_expire(lab):
    for i in range(1000):
        lab.limits.connection_closed(lab.login(f"10.1.{i >> 8}.{i & 255}"))
    assert (lab.stat("ip_entries"), lab.stat("token_entries")) == (1000, 1000)
    lab.clock.now += 60
    for _ in range(1000):
        lab.limits.connection_closed(lab.login())
        lab.clock.now += 0.1
    assert lab.stat("ip_entries") == 1
    assert lab.stat("token_entries") <= 41  # 4 s at ten logins per second


def test_an_entry_in_use_is_never_dropped():
    lab = Lab(max_idle_entries=5)
    conn, _ = lab.connect()
    lab.clock.now += 3600
    for i in range(100):
        other, _ = lab.connect(f"10.2.0.{i}")
        lab.limits.connection_closed(other)
    assert lab.stat("ip_entries") == 6
    lab.request(conn, p.LOGIN, token="t")
    lab.limits.connection_closed(conn)


# --- Timeouts -----------------------------------------------------------------


def test_receiving_deadlines():
    policy = TimeoutPolicy()
    assert policy.next_deadline(100, None, None) == (110, "first_frame")
    # The first frame counts from accept(), however late it begins.
    assert policy.next_deadline(100, None, 109) == (110, "first_frame")
    assert policy.next_deadline(100, 200, None) == (245, "idle")
    assert policy.next_deadline(100, 200, 220) == (230, "read")
    assert policy.next_deadline(100, 200, 244) == (245, "idle")
    assert {"first_frame", "read", "idle"} <= set(m.TIMEOUTS)


# --- Building blocks ----------------------------------------------------------


def test_token_bucket():
    bucket = TokenBucket(rate=10, burst=3, now=0)
    assert [bucket.take(0) for _ in range(3)] == [0, 0, 0]
    assert bucket.take(0) == pytest.approx(0.1)
    assert bucket.take(0.05) == pytest.approx(0.05)
    assert bucket.take(0.1) == 0
    assert bucket.take(0.05) > 0  # an older time from another thread
    assert bucket.take(1000) == bucket.take(999) == 0  # an older time costs nothing
    assert bucket.take(1000) == 0
    assert bucket.take(1000) > 0  # never above the burst

    for _ in range(5):
        bucket.refund()
    assert [bucket.take(1000) for _ in range(3)] == [0, 0, 0]
    assert bucket.take(1000) > 0  # returned tokens do not exceed it either


def test_retry_queue():
    queue = RetryQueue(rate=10, minimum=0, maximum=0.25)
    assert [queue.next(0) for _ in range(3)] == pytest.approx([0.1, 0.2, 0.25])
    assert queue.next(0.15) == pytest.approx(0.2)


# --- Many threads and tasks ---------------------------------------------------


def test_exact_accounting_with_threads_and_tasks():
    lab = Lab(token_burst=100, ip_burst=10_000, max_connections=10_000)

    def one_connection(i):
        """100 requests pass the bucket; the clock stands still."""
        conn = lab.login_as(i)
        refused = sum(lab.request(conn) is not None for _ in range(150))
        lab.limits.connection_closed(conn)
        return refused

    def login_as(i):
        conn, rejection = lab.connect(f"10.3.0.{i % 4}")
        assert rejection is None
        lab.request(conn, p.LOGIN, token=f"t{i}")
        return conn

    lab.login_as = login_as

    async def tasks():
        async def task(i):
            await asyncio.sleep(0)
            return one_connection(i)

        return sum(await asyncio.gather(*(task(i) for i in range(1000, 1050))))

    with ThreadPoolExecutor(17) as pool:
        calls = [pool.submit(one_connection, i) for i in range(200)]
        calls.append(pool.submit(asyncio.run, tasks()))
        refused = sum(call.result(60) for call in calls)
    assert refused == 250 * 50
    assert lab.rejections() == {"after_login.token_rate": refused}
    stats = lab.limits.stats()
    assert stats["connections"] == stats["in_flight"] == 0


def test_connection_limit_is_exact_with_threads():
    lab = Lab(max_connections=100, ip_burst=10_000, ip_max_not_logged_in=10_000)
    with ThreadPoolExecutor(16) as pool:
        results = list(pool.map(lambda _: lab.connect()[1], range(1000)))
    assert results.count(None) == 100
    assert lab.rejections() == {"before_login.max_connections": 900}


class SlowInt(int):
    """Lets other threads run inside "count += 1". See test_metrics.py."""

    def __add__(self, other):
        time.sleep(0.0005)
        return SlowInt(int(self) + other)

    def __sub__(self, other):
        time.sleep(0.0005)
        return SlowInt(int(self) - other)


class SlowFloat(float):
    def __sub__(self, other):
        time.sleep(0.0005)
        return SlowFloat(float(self) - other)


def test_no_update_is_lost_when_threads_switch_inside_it(lab):
    conns = [lab.login() for _ in range(8)]
    lab.limits._in_flight = SlowInt(0)

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda conn: [lab.request(conn) for _ in range(10)], conns))
    assert lab.stat("in_flight") == 0

    bucket = TokenBucket(rate=1, burst=SlowFloat(40), now=0)
    with ThreadPoolExecutor(8) as pool:
        waits = list(pool.map(lambda _: bucket.take(0), range(80)))
    assert waits.count(0) == 40


def test_connection_table_is_locked(lab):
    """The clock is read before the lock, so force the switch inside the table."""
    real, inside, overlaps = lab.limits._ips.get, [], []

    def slow_get(ip, now):
        inside.append(1)
        overlaps.append(len(inside))
        time.sleep(0.002)
        inside.pop()
        return real(ip, now)

    lab.limits._ips.get = slow_get
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _: lab.connect(), range(40)))
    assert max(overlaps) == 1
