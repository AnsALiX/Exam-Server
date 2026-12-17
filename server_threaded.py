"""Threaded exam server (V1): one thread for each connection.

Owner: Member B
Specification: docs/PROTOCOL.md, sections 1, 2, 11 and 12.

    python -m server_threaded --config config/server.yaml

Design
------
One acceptor thread waits for new connections and starts a thread for each. That thread
does everything for its client, one step after the other: wait for data, decode, handle,
send. While it waits it is blocked, and the operating system runs other threads. This is
the simplest model to read, and the baseline for E1.

Only the way of waiting differs from server_async.py. Both use the same protocol, rules,
store, limits, metrics, settings and socket options, and both close connections in the
same way, so E1 compares concurrency models and nothing else.

Why one thread per client and not a reader plus a writer thread: two threads would double
the cost that E1 wants to measure. One is enough, because requests of one client are
handled in order anyway:

- Replies are in order, because there is only one thread to send them.
- Requests that arrive together are counted together, so a 9th one is refused.
- While a request is handled, the next ones wait in the kernel's receive buffer. When that
  is full, TCP stops the client: backpressure without any code.

There is one trap. A request that waited in the kernel is read late, and could then seem to
have missed the grace window although only the server was slow. The time spent on handling
the requests before it is therefore subtracted from its arrival time, see _receive(). This
cannot help data that did not fit into the receive buffer: that has not arrived yet. V3
reads while it handles, so it takes such data earlier. Only clients that send more than
about 64 KB ahead can notice.

Why poll() and not settimeout(): a socket timeout starts again with every call. A client
that takes one byte every 9 s would never hit a limit of 10 s. So the socket itself does not
block; the thread blocks in poll(), with the time that is left until a fixed deadline.

How threads act on each other's connections: only the thread that owns a connection uses its
socket. Closing it from another thread would be dangerous, because the number of the file
descriptor could be given to a new client at that moment. Other threads leave an order and
wake the owner with shutdown(SHUT_RD). On Linux this ends the owner's poll(), and nothing
is sent to the client.

Where this server should degrade. The measured numbers come from 1,000 clients on a laptop,
the others are estimates for 2,000 clients. E1 has to confirm them all:

- Memory: each thread touches only a small part of its stack. We measured 30 KB for each
  logged-in, idle client, and 9 KB in V3. That makes 60 MB for 2,000 clients, more if the
  clients are active. Much more address space is reserved but not used: thread_stack_bytes
  for each thread (1 GB), plus the arenas of malloc.
- GIL: Python runs one thread at a time, like V3. If many threads are ready, they queue for
  the GIL, and a thread may keep it for 5 ms (sys.getswitchinterval). Latency rises before
  the CPU is full.
- Context switches: if requests come one at a time, we measured one per request in both
  servers. Under load they should differ: V3 takes many requests each time it wakes up,
  while V1 wakes a thread for each. Compare "pidstat -w".
- Start burst: starting a thread costs perhaps 50 to 100 us, and V3 does not have that cost.
- Limits: one file descriptor per client, as in V3, but also one thread. "ulimit -u", the
  container's pids limit and kernel.threads-max can stop it first. The client is then reset,
  and the log says so.
"""

from __future__ import annotations

import errno
import logging
import math
import select
import signal
import socket
import struct
import sys
import threading
import time
from collections import deque

import protocol as p
from limits import ServerLimits
from metrics import Metrics, Sampler
from protocol import Direction, FrameDecoder, FrameError, WriteBuffer
from server_common import (
    ConfigError,
    ServerConfig,
    create_listener,
    is_late,
    load_config,
    read_socket_options,
    reply_code,
    set_socket_options,
    start_logging,
)
from session import ActionKind, ConnState, ExamService, HandlerResult, Rejection, system_clock
from store import AnswerStore, StoreError

log = logging.getLogger(__name__)

# SO_LINGER on, with a time of 0: close() sends a reset instead of a FIN.
_RESET_ON_CLOSE = struct.pack("ii", 1, 0)
# First byte of TCP_INFO while both sides are open.
_ESTABLISHED = 1
# Python's JSON parser follows nested brackets on the stack, up to 1,000 levels. With
# 128 KB, one such frame crashed the whole process in our test. 256 KB was enough.
MIN_STACK_BYTES = 256 * 1024
# accept() fails with these when the system is out of something.
_OUT_OF_RESOURCES = {errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM}

# The 8 requests of the maximum size that a client may have in progress.
_MAX_WAITING_BYTES = 8 * (p.HEADER_BYTES + p.MAX_CLIENT_BODY)

STOP_SIGNALS = {signal.SIGTERM, signal.SIGINT}

# Orders from other threads, see Connection._give_order().
_FINISH = "finish"
_REPLACE = "replace"
_RESET = "reset"


class Connection:
    """One client and its thread.

    reset(), replace(), finish() and pending_bytes() may be called by any thread.
    Everything else belongs to the connection's own thread.
    """

    def __init__(self, server: ThreadedServer, sock: socket.socket, peer: tuple) -> None:
        self._server = server
        self._socket = sock
        self._peer = {"ip": peer[0], "port": peer[1]}
        self.state = ConnState(peer[0], transport=self)
        self._decoder = FrameDecoder(Direction.CLIENT_TO_SERVER)
        self._out = WriteBuffer()
        # Requests as (message, arrival time, start time).
        self._queue: deque = deque()
        self._rejection: Rejection | None = None

        # Guards the two fields below and, with them, the socket's number: after
        # _closed is set, no other thread touches the socket.
        self._order_lock = threading.Lock()
        self._order: tuple | None = None  # (kind, details...)
        self._closed = False

        self._lost = False  # the client is gone, or we gave up on it
        self._last_read = False
        self._reason: str | None = None  # one of metrics.CLOSE_REASONS
        self._detail: str | None = None
        self._requests = 0

        # For TimeoutPolicy.next_deadline().
        self._opened_at = time.monotonic()
        self._last_frame_at: float | None = None
        self._frame_started_at: float | None = None
        self._close_at: float | None = None  # set after SUBMIT
        # How long the latest batch of requests took to handle, without sending.
        self._handling_s = 0.0
        self._read_delay_s = 0.0  # how long the latest data may have waited for us

    # --- Called by the acceptor -----------------------------------------------

    def open(self) -> None:
        """Check the limits, then start the thread."""
        server = self._server
        server.add(self)
        server.metrics.connection_opened()
        try:
            self._socket.setblocking(False)
            # Linux has copied them from the listener already; this is for other systems.
            set_socket_options(self._socket, server.config.socket)
            server.log_first_options(self._socket)
            # Here and not in the new thread, so that a flood of refused connections
            # cannot create more threads than max_close_wait allows.
            self._rejection = server.limits.connection_opened(self.state)
            if self._rejection is not None:
                self._set_reason("overload", self._rejection.code)
                if not server.limits.enter_close_wait(self.state):
                    self._reset_socket()
                    self._clean_up()
                    return
            else:
                log.info("connection opened", extra={"data": self._peer})
            # daemon: a thread that hangs must not keep the process alive.
            threading.Thread(target=self._run, name="connection", daemon=True).start()
        except (OSError, RuntimeError) as exc:
            # RuntimeError: the system allows no further thread. E1 looks for this.
            log.error("cannot serve a connection: %s", exc, extra={"data": self._peer})
            self._set_reason("error", str(exc))
            self._reset_socket()
            self._clean_up()

    # --- Called by any thread -------------------------------------------------

    def finish(self) -> None:
        """Answer what has arrived, then close."""
        self._give_order(_FINISH)

    def replace(self, message: p.Message) -> None:
        """A newer login took over: finish the replies, send message, then close."""
        self._give_order(_REPLACE, message)

    def reset(self, reason: str, detail: str) -> None:
        """Close with a reset (RST) as soon as the request in progress is done."""
        self._give_order(_RESET, reason, detail)

    def pending_bytes(self) -> int:
        """Bytes that the kernel has not taken yet."""
        return self._out.pending

    def _give_order(self, kind: str, *details: object) -> None:
        with self._order_lock:
            if self._closed or (self._order is not None and kind != _RESET):
                return
            self._order = (kind, *details)
            try:
                # Wakes the owner if it waits in poll(). recv() still returns what has
                # arrived, and then reports the end of the stream.
                self._socket.shutdown(socket.SHUT_RD)
            except OSError as exc:
                # ENOTCONN: the client has closed, so the owner is awake anyway.
                if exc.errno != errno.ENOTCONN:
                    raise

    def _ordered(self, *kinds: str) -> bool:
        order = self._order
        return order is not None and order[0] in kinds

    # --- The connection's thread ----------------------------------------------

    def _run(self) -> None:
        try:
            if self._rejection is not None:
                result = self._server.service.reject(self.state, self._rejection)
                if self._send(result.to_bytes()):
                    self._wait_for_client_to_close()
            else:
                self._serve()
        except OSError as exc:
            self._set_reason("error", str(exc))  # usually a reset by the client
        except Exception:
            # Broad on purpose: the client would otherwise wait for ever. No ACK was
            # sent, so nothing is lost.
            log.exception("connection handler failed", extra={"data": self._peer})
            self._set_reason("error", "internal error")
            self._reset_socket()
        finally:
            self._clean_up()

    def _serve(self) -> None:
        """Read, handle, send, until the connection must close."""
        while data := self._receive():
            error = self._decode(data)
            self._handling_s = 0.0
            was_busy = bool(self._queue)
            # A request already read is handled even if the client is gone. Every answer
            # stored now is one less to send again after RESUME.
            while self._queue:
                if not self._handle(*self._queue.popleft()):
                    return
            if error is not None:
                result = self._server.service.handle_frame_error(self.state, error)
                self._server.metrics.increment(f"replies.{p.BAD_FRAME}")
                self._send(result.to_bytes())
                self._close_after_error("error", f"{p.BAD_FRAME}: {error}")
                return
            if was_busy:
                # We did not listen meanwhile, so the client's time starts again.
                now = time.monotonic()
                if self._last_frame_at is not None:
                    self._last_frame_at = now
                if self._frame_started_at is not None:
                    self._frame_started_at = now
        self._end()

    def _end(self) -> None:
        """No more data: the client closed, or another thread gave an order."""
        order = self._order
        if order is None or order[0] == _FINISH:
            self._set_reason("normal")
        elif order[0] == _RESET:
            self._set_reason(order[1], order[2])
            self._reset_socket()
        else:
            self._send(p.encode(order[1]))
            self._close_after_error("error", "replaced by a newer login")

    # --- Receiving ------------------------------------------------------------

    def _receive(self) -> bytes:
        """Wait for data. Returns b"" if the connection must end."""
        if self._lost or self._ordered(_RESET, _REPLACE):
            return b""
        if self._ordered(_FINISH):
            # One more look at what has arrived. Not until the end of the stream: a
            # client that keeps sending would hold up the shutdown.
            if self._last_read:
                return b""
            self._last_read = True

        self._read_delay_s = 0.0
        if self._wait(select.POLLIN, 0):
            # It was already there. At most this long, it waited for us.
            self._read_delay_s = self._handling_s
            # All of it at once: what we left behind would look as if it arrived later.
            # 8 requests of the maximum size fit.
            return self._socket.recv(_MAX_WAITING_BYTES)
        else:
            when, kind = self._next_deadline()
            if not self._wait(select.POLLIN, when):
                if kind is not None:
                    self._server.metrics.increment(f"timeouts.{kind}")
                    reason = "idle" if kind == "idle" else "error"
                    self._set_reason(reason, f"{kind} timeout")
                    self._reset_socket()
                return b""
        return self._socket.recv(65_536)

    def _next_deadline(self) -> tuple[float, str | None]:
        when, kind = self._server.config.timeouts.next_deadline(
            self._opened_at, self._last_frame_at, self._frame_started_at
        )
        if self._close_at is not None and self._close_at < when:
            return self._close_at, None  # not a timeout: a normal end after SUBMIT
        return when, kind

    def _wait(self, events: int, deadline: float) -> int:
        """Block until one of events happens; return 0 if the deadline comes first."""
        poll = select.poll()
        poll.register(self._socket, events)
        left_ms = math.ceil((deadline - time.monotonic()) * 1000)
        ready = poll.poll(max(0, left_ms))
        return ready[0][1] if ready else 0

    def _decode(self, data: bytes) -> FrameError | None:
        """Put all complete requests into the queue. Returns the error, if any."""
        server = self._server
        server.metrics.increment("bytes_in", len(data))
        arrived_at = system_clock() - int(self._read_delay_s * 1000)
        started = time.perf_counter() - self._read_delay_s
        was_mid_frame = self._decoder.mid_frame
        error = None
        try:
            messages = self._decoder.feed(data)
        except FrameError as exc:
            # The messages before the corruption are valid and are answered first.
            messages, error = exc.messages, exc

        for message in messages:
            server.limits.request_arrived(self.state)
            server.metrics.request_started(message["type"])
            self._requests += 1
            self._queue.append((message, arrived_at, started))
            # Only LOGIN or RESUME ends the first-frame timeout.
            if self._last_frame_at is not None or message["type"] in (p.LOGIN, p.RESUME):
                self._last_frame_at = time.monotonic()

        if not self._decoder.mid_frame:
            self._frame_started_at = None
        elif messages or not was_mid_frame:
            self._frame_started_at = time.monotonic()
        # Otherwise these bytes belong to a frame that began earlier. Its time stays:
        # restarting it for each byte is exactly what a slowloris client hopes for.
        return error

    # --- Handling -------------------------------------------------------------

    def _handle(self, message: p.Message, arrived_at: int, started: float) -> bool:
        """Handle one request; return whether the connection goes on."""
        server = self._server
        kind = message["type"]
        code, late = None, False
        try:
            before = time.monotonic()
            result = server.service.handle(self.state, message, arrived_at)
            # Without sending: if the client reads slowly, that is not our delay.
            self._handling_s += time.monotonic() - before
            # Other connections first, as session.py demands.
            server.carry_out(result)
            reply = result.reply
            # No reply: another connection took over, and has ordered a reset.
            if reply is not None and self._send(result.to_bytes()):
                code = reply_code(reply)
                late = is_late(message, reply, arrived_at, server.config.exam)
            if kind == p.GET_PAPER and reply is not None and reply["type"] == p.ACK:
                server.service.paper_sent(self.state)
        finally:
            # In any case, or the request would count as in progress for ever.
            self._request_done(kind, code, time.perf_counter() - started, late)

        if any(action.kind is ActionKind.CLOSE_THIS for action in result.actions):
            self._close_after_error("error", reply["code"])
            return False
        if kind == p.SUBMIT and code in (p.ACK, p.DUPLICATE_OK) and self._close_at is None:
            self._close_at = time.monotonic() + server.config.server.after_submit_s
        return True

    def _request_done(
        self, kind: str, code: str | None, seconds: float = 0, late: bool = False
    ) -> None:
        self._server.limits.request_replied(self.state)
        self._server.metrics.request_finished(kind, code, seconds, late)

    # --- Sending --------------------------------------------------------------

    def _send(self, data: bytes) -> bool:
        """Send one reply; return whether the kernel has taken all of it."""
        if self._lost or self._ordered(_RESET):
            return False
        # One deadline for the whole reply, however many pieces it takes.
        deadline = time.monotonic() + self._server.config.timeouts.write
        # POLLRDHUP is what wakes us if another thread orders a reset.
        events = select.POLLOUT | select.POLLRDHUP
        try:
            self._out.append(data)
            self._server.metrics.increment("bytes_out", len(data))
            while not self._out.flush(self._socket):
                ready = self._wait(events, deadline)
                if self._ordered(_RESET):
                    self._lost = True
                    return False
                if not ready:
                    self._server.metrics.increment("timeouts.write")
                    self._set_reason("error", "write timeout")
                    self._reset_socket()
                    self._lost = True
                    return False
                if not ready & select.POLLOUT:
                    # The client has closed its side, or we are shutting down. Both last,
                    # so asking for it again would keep the CPU busy for nothing.
                    events = select.POLLOUT
        except OSError as exc:
            self._set_reason("error", str(exc))
            self._lost = True
            return False
        return True

    # --- Closing --------------------------------------------------------------

    def _set_reason(self, reason: str, detail: str | None = None) -> None:
        # The first reason is the cause; later ones are only its consequences.
        if self._reason is None:
            self._reason, self._detail = reason, detail

    def _reset_socket(self) -> None:
        """Make the close() in _clean_up() send a reset."""
        self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, _RESET_ON_CLOSE)

    def _close_after_error(self, reason: str, detail: str) -> None:
        """The error is sent. Give the client up to 1 s to close first."""
        self._set_reason(reason, detail)
        if self._lost:
            return
        if self._server.limits.enter_close_wait(self.state):
            self._wait_for_client_to_close()
        else:
            self._reset_socket()

    def _wait_for_client_to_close(self) -> None:
        """Throw away what still arrives. Unread data would turn our close into a reset,
        and the client could lose the error message."""
        deadline = time.monotonic() + self._server.config.timeouts.close_wait
        while (left := deadline - time.monotonic()) > 0:
            if self._order is None:
                if self._wait(select.POLLIN, deadline) and not self._socket.recv(65_536):
                    if self._order is None:
                        return  # the client has closed
                continue
            # After SHUT_RD, recv() always reports the end of the stream. Only the state
            # of the connection tells whether the client has closed.
            if self._socket.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 1)[0] != _ESTABLISHED:
                return
            self._socket.recv(65_536)
            time.sleep(min(left, 0.02))

    def _clean_up(self) -> None:
        """Close the socket and give everything back. Runs exactly once."""
        with self._order_lock:
            self._closed = True
            self._socket.close()
        while self._queue:  # arrived after the request that closed us
            self._request_done(self._queue.popleft()[0]["type"], None)
        server = self._server
        server.service.disconnected(self.state)
        server.limits.connection_closed(self.state)
        server.metrics.connection_closed(self._reason)
        log.info(
            "connection closed",
            extra={
                "data": {
                    **self._peer,
                    "student": self.state.student_id,
                    "reason": self._reason,
                    "detail": self._detail,
                    "requests": self._requests,
                    "seconds": round(time.monotonic() - self._opened_at, 3),
                }
            },
        )
        server.forget(self)


class ThreadedServer:
    """Owns the shared parts, the acceptor and the life of the process."""

    def __init__(self, config: ServerConfig) -> None:
        if config.server.thread_stack_bytes < MIN_STACK_BYTES:
            raise ValueError(f"thread_stack_bytes must be at least {MIN_STACK_BYTES}")
        self.config = config
        self._connections: set[Connection] = set()
        # Guards the set, and wakes the shutdown when it is empty.
        self._changed = threading.Condition()
        self._stop = threading.Event()
        self._options_logged = False

        # The socket first: if the port is taken, another server may be using this
        # database, and nothing has been touched yet.
        self._listener = create_listener(config.server, config.socket)
        self._store = AnswerStore(
            config.store.path,
            config.store.policy,
            config.store.max_batch,
            config.store.max_wait_ms,
        )
        self.metrics = Metrics()
        self.metrics.attach_store(self._store)
        self.limits = ServerLimits(config.limits, config.exam, self.metrics)
        self.service = ExamService(config.exam, self._store, self.limits)
        self.metrics.register_gauge("sessions", self.service.active_sessions)
        self.metrics.register_gauge("pending_write_bytes", self._pending_bytes)
        self._sampler = Sampler(self.metrics, config.metrics.path, config.metrics.interval_s)

    # --- Called by connections ------------------------------------------------

    def add(self, conn: Connection) -> None:
        with self._changed:
            self._connections.add(conn)

    def forget(self, conn: Connection) -> None:
        with self._changed:
            self._connections.discard(conn)
            if not self._connections:
                self._changed.notify_all()

    def log_first_options(self, sock: socket.socket) -> None:
        """Log the options of the first accepted socket, as proof that they apply."""
        if not self._options_logged:  # only the acceptor calls this
            self._options_logged = True
            options = read_socket_options(sock, self.config.socket)
            log.info("first accepted socket", extra={"data": {"socket_options": options}})

    def carry_out(self, result: HandlerResult) -> None:
        """Do what a result demands for other connections."""
        for action in result.actions:
            if action.kind is ActionKind.RST_OTHER:
                action.conn.transport.reset("rst_takeover", "session resumed elsewhere")
            elif action.kind is ActionKind.CLOSE_OTHER:
                action.conn.transport.replace(action.message)

    # --- Life of the process --------------------------------------------------

    def run(self) -> None:
        """Serve until SIGTERM or SIGINT, then shut down in order."""
        # For all threads started from now on. Only those of the connections matter.
        threading.stack_size(self.config.server.thread_stack_bytes)
        threading.Thread(target=self._finalize_at_grace_end, name="finalizer", daemon=True).start()
        acceptor = threading.Thread(target=self._accept_loop, name="acceptor", daemon=True)
        acceptor.start()
        log.info("ready")
        signal.sigwait(STOP_SIGNALS)
        self._stop.set()
        self._shut_down(acceptor)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                sock, peer = self._listener.accept()
            except OSError as exc:
                if self._stop.is_set():
                    return  # _shut_down() woke us
                log.error("accept failed: %s", exc)
                if exc.errno in _OUT_OF_RESOURCES:
                    # The connection stays in the backlog, so accept() would fail again
                    # at once. Wait for others to close.
                    self._stop.wait(1)
                continue
            Connection(self, sock, peer).open()

    def _pending_bytes(self) -> int:
        with self._changed:
            connections = list(self._connections)
        return sum(conn.pending_bytes() for conn in connections)

    def _finalize_at_grace_end(self) -> None:
        # In steps of at most 1 s, because the exam follows the wall clock, and that can
        # be corrected while we sleep.
        while (remaining := self.config.exam.grace_end - system_clock()) > 0:
            if self._stop.wait(min(remaining / 1000, 1)):
                return  # a restarted server finalizes
        while not self._stop.is_set():
            try:
                count = self.service.finalize()
            except StoreError as exc:
                log.critical("finalizing failed, trying again: %s", exc)
                self._stop.wait(1)
            else:
                log.info("exam finalized", extra={"data": {"automatic_submissions": count}})
                return

    def _shut_down(self, acceptor: threading.Thread) -> None:
        # Ends the accept() in progress. New clients are refused from here on.
        self._listener.shutdown(socket.SHUT_RDWR)
        acceptor.join()
        self._listener.close()

        with self._changed:
            connections = list(self._connections)
        log.info("shutting down", extra={"data": {"connections": len(connections)}})
        for conn in connections:
            conn.finish()
        with self._changed:
            done = self._changed.wait_for(
                lambda: not self._connections, self.config.server.shutdown_s
            )
            connections = list(self._connections)
        if not done:
            log.error("%d connection(s) did not finish in time", len(connections))
            for conn in connections:
                conn.reset("error", "server shutdown")
            time.sleep(0.1)  # let the resets happen

        # In this order: all requests are done before the store closes, and the last
        # sample still sees the store.
        self.service.close()
        final = self._sampler.stop()
        self.metrics.close()
        self._store.close()
        summary = final and {key: final[key] for key in ("uptime_s", "counters", "gauges")}
        log.info("stopped", extra={"data": {"metrics": summary}})


def main() -> int:
    # Blocked before any thread starts, because threads inherit this. run() then collects
    # the signal with sigwait(). A signal handler that sets an Event could deadlock: it
    # may interrupt the main thread inside Event.wait(), which holds the Event's lock.
    signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
    try:
        config = load_config("Threaded exam server (V1)")
        log_writer = start_logging(config.server.log_level)
    except (ConfigError, ValueError) as exc:  # ValueError: unknown log level
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    try:
        ThreadedServer(config).run()
        return 0
    except (OSError, ValueError, StoreError) as exc:
        # The port is taken, the paper is missing, the database is damaged, ...
        log.critical("cannot run: %s", exc)
        return 1
    finally:
        log_writer.stop()  # writes the lines that are still queued


if __name__ == "__main__":
    sys.exit(main())
