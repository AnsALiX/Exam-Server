"""Asyncio exam server (V3): one thread and one event loop for all clients.

Owner: Member A
Specification: docs/PROTOCOL.md, sections 1, 2, 11 and 12.

    python -m server_async --config config/server.yaml

Design
------
The event loop asks the kernel (epoll) which sockets have news, and runs a short
callback for each. A client that says nothing costs a little memory and no thread,
which suits an exam: students are silent most of the time. The price is that one slow
callback delays everybody. So nothing here may wait, and everything that touches the
disk runs in the worker threads of ExamService.handle_async().

This file only moves bytes. Framing, exam rules, storage, limits, metrics, settings and
socket options come from shared modules, so E1 compares concurrency models and nothing
else.

Each connection has two halves, joined by a queue:

- data_received() decodes frames as soon as bytes arrive, notes the arrival time, and
  puts the requests into the queue. The grace window is judged by that time, so students
  lose nothing when the server is slow.
- _work(), one coroutine per connection, handles the queue in order: handle, send, next.
  One worker is what keeps the replies in order.

Why asyncio.Protocol and not streams: a StreamReader hides when bytes arrived and reads
ahead on its own. Here we need the arrival time and full control over reading.

Why the listening socket is made by hand: see server_common.py. One trap remains:
create_server() calls listen() again, with a backlog of 100 unless told otherwise.

Backpressure: a reply counts as sent once the kernel has taken all of it, and the next
request is handled only then, so at most one reply per client waits in our memory. We
also stop reading from a client while too many of its requests or bytes are waiting. The
kernel's receive buffer then fills, and TCP's flow control makes the client stop.

Closing: whoever closes first keeps the connection in TIME_WAIT for 60 s.

- Normal end: the client closes first, so TIME_WAIT is spread over the clients.
- After an error with close=true we wait up to 1 s for the client to close. Closing at
  once, with unread data in the socket, would send a reset, and the client could lose the
  error message.
- Timeouts and replaced connections are reset (RST), which leaves no TIME_WAIT. The peer
  is gone, or misbehaves, and nothing is lost: what has no ACK is sent again.

Where this server should reach its limit (E1 has to confirm it): everything on the loop
shares one CPU core, mainly JSON, system calls and accept(). The worker threads do not
help, because Python runs one thread at a time (GIL). Expect cpu_percent near 100 and
latency rising for all clients together, while memory stays low.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import socket
import struct
import sys
import time

import protocol as p
from limits import ServerLimits
from metrics import Metrics, Sampler
from protocol import Direction, FrameDecoder, FrameError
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
from session import ActionKind, ConnState, ExamService, HandlerResult, system_clock
from store import AnswerStore, StoreError

log = logging.getLogger(__name__)

# Tells a worker to close the connection once everything before it is done.
_FINISH = object()
# SO_LINGER on, with a time of 0: close() sends a reset instead of a FIN.
_RESET_ON_CLOSE = struct.pack("ii", 1, 0)


class Connection(asyncio.Protocol):
    """One client. All methods run on the event loop, so no locks are needed."""

    def __init__(self, server: AsyncServer) -> None:
        self._server = server
        self._loop = asyncio.get_running_loop()
        self._decoder = FrameDecoder(Direction.CLIENT_TO_SERVER)
        # Holds requests as (message, arrival time, start time), a FrameError, the bytes
        # of a last message, or _FINISH.
        self._queue: asyncio.Queue = asyncio.Queue()
        self._waiting = 0  # requests without a written reply
        self._worker: asyncio.Task | None = None

        self._discarding = False  # ignore everything that still arrives
        self._eof = False
        self._lost = False
        self._reading_paused = False
        self._flushed = asyncio.Event()  # the kernel has taken all our data
        self._flushed.set()

        self._reason: str | None = None  # one of metrics.CLOSE_REASONS
        self._detail: str | None = None
        self._requests = 0

        # For TimeoutPolicy.next_deadline().
        self._opened_at = self._loop.time()
        self._last_frame_at: float | None = None
        self._frame_started_at: float | None = None
        self._receive_timer: asyncio.TimerHandle | None = None
        self._close_timer: asyncio.TimerHandle | None = None

    # --- Called by asyncio ----------------------------------------------------

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        server = self._server
        self._transport = transport
        self._socket = transport.get_extra_info("socket")
        # None if the client is gone already.
        ip, port = transport.get_extra_info("peername") or ("unknown", 0)
        self.state = ConnState(ip, transport=self)
        self._peer = {"ip": ip, "port": port}
        # 0: asyncio tells us as soon as anything is left over, and again when all of
        # it is gone. That is how _send() knows that a reply is completely written.
        transport.set_write_buffer_limits(high=0)
        server.connections.add(self)
        server.metrics.connection_opened()

        try:
            # Linux has copied them from the listener already. Set again for other
            # systems, and because asyncio turns TCP_NODELAY on by itself for some
            # sockets, while E3 and E8 need it off.
            set_socket_options(self._socket, server.config.socket)
            server.log_first_options(self._socket)
        except OSError as exc:
            self.reset("error", f"socket options: {exc}")
            return
        rejection = server.limits.connection_opened(self.state)
        if rejection is not None:
            result = server.service.reject(self.state, rejection)
            self._write(result.to_bytes())
            self._close_after_error("overload", rejection.code)
            return
        log.info("connection opened", extra={"data": self._peer})
        self._worker = self._loop.create_task(self._work())
        self._arm_receive_timer()

    def data_received(self, data: bytes) -> None:
        server = self._server
        server.metrics.increment("bytes_in", len(data))
        if self._discarding:
            return
        arrived_at, started = system_clock(), time.perf_counter()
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
            self._waiting += 1
            self._requests += 1
            self._queue.put_nowait((message, arrived_at, started))
            # Only LOGIN or RESUME ends the first-frame timeout. After that, every
            # complete frame shows that the client is alive.
            if self._last_frame_at is not None or message["type"] in (p.LOGIN, p.RESUME):
                self._last_frame_at = self._loop.time()
        if error is not None:
            self._discarding = True
            self._queue.put_nowait(error)
            return

        if not self._decoder.mid_frame:
            self._frame_started_at = None
        elif messages or not was_mid_frame:
            self._frame_started_at = self._loop.time()
        # Otherwise these bytes belong to a frame that began earlier. Its time stays:
        # restarting it for each byte is exactly what a slowloris client hopes for.
        self._update_reading()
        self._arm_receive_timer()

    def eof_received(self) -> bool:
        """The client closed its side first, as it should."""
        self._eof = True
        self._set_reason("normal")
        if self._worker is None or self._worker.done():
            return False  # we were only waiting for this; asyncio closes the socket
        self.finish()
        return True  # keep our side open until the requests before it are done

    def connection_lost(self, exc: Exception | None) -> None:
        self._lost = True
        if exc is None:
            self._set_reason("normal")
        else:
            self._set_reason("error", str(exc))
        self._flushed.set()  # _send() must not wait for a client that is gone
        if self._worker is None or self._worker.done():
            self._clean_up()
        else:
            # Requests that arrived are still handled, although nobody gets the reply.
            # Every answer stored now is one less to send again after RESUME.
            self.finish()

    def pause_writing(self) -> None:
        self._flushed.clear()

    def resume_writing(self) -> None:
        self._flushed.set()
        self._update_reading()

    # --- Handling requests ----------------------------------------------------

    async def _work(self) -> None:
        """Handle the queue in order, until the connection must close."""
        try:
            while True:
                item = await self._queue.get()
                if item is _FINISH:
                    self._transport.close()
                    return
                if isinstance(item, bytes):  # from replace()
                    await self._send(item)
                    self._close_after_error("error", "replaced by a newer login")
                    return
                if isinstance(item, FrameError):
                    result = self._server.service.handle_frame_error(self.state, item)
                    self._server.metrics.increment(f"replies.{p.BAD_FRAME}")
                    await self._send(result.to_bytes())
                    self._close_after_error("error", f"{p.BAD_FRAME}: {item}")
                    return
                if not await self._handle(*item):
                    return
        except Exception:
            # Broad on purpose: asyncio keeps quiet about an error in a task, and the
            # client would wait for ever. No ACK was sent, so nothing is lost.
            log.exception("connection handler failed", extra={"data": self._peer})
            self.reset("error", "internal error")
        finally:
            if self._lost:
                self._clean_up()

    async def _handle(self, message: p.Message, arrived_at: int, started: float) -> bool:
        """Handle one request; return whether the connection goes on."""
        server = self._server
        kind = message["type"]
        code, late = None, False
        try:
            result = await server.service.handle_async(self.state, message, arrived_at)
            # Other connections first. After RESUME the old one must be gone before the
            # client hears that the new one is ready.
            server.carry_out(result)
            reply = result.reply
            # No reply: another connection took over, and will reset this one.
            if reply is not None and await self._send(result.to_bytes()):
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
        if kind == p.SUBMIT and code in (p.ACK, p.DUPLICATE_OK) and not self._close_timer:
            self._close_timer = self._loop.call_later(
                server.config.server.after_submit_s, self.finish
            )
        return True

    def _request_done(
        self, kind: str, code: str | None, seconds: float = 0, late: bool = False
    ) -> None:
        self._waiting -= 1
        if not self._waiting and self._last_frame_at is not None:
            # Until now the client waited for us. That must not count as idle time.
            self._last_frame_at = self._loop.time()
        self._server.limits.request_replied(self.state)
        self._server.metrics.request_finished(kind, code, seconds, late)
        self._update_reading()

    # --- Writing --------------------------------------------------------------

    def _write(self, data: bytes) -> None:
        self._transport.write(data)
        self._server.metrics.increment("bytes_out", len(data))

    async def _send(self, data: bytes) -> bool:
        """Write one reply; return whether the kernel has taken all of it."""
        if self._lost or self._transport.is_closing():
            return False
        self._write(data)
        if not self._flushed.is_set():  # it did not fit into the socket's buffer
            self._update_reading()
            timeout = self._server.config.timeouts.write
            try:
                await asyncio.wait_for(self._flushed.wait(), timeout)
            except asyncio.TimeoutError:
                self._server.metrics.increment("timeouts.write")
                self.reset("error", "write timeout")
                return False
        return not self._lost

    def pending_bytes(self) -> int:
        """Bytes that the kernel has not taken yet."""
        return self._transport.get_write_buffer_size()

    # --- Reading: backpressure and timeouts -----------------------------------

    def _update_reading(self) -> None:
        """Stop or continue reading from this client."""
        if self._lost or self._eof:
            return
        config = self._server.config
        # While discarding we must read, or we would not notice that the client closes.
        too_much = not self._discarding and (
            self._waiting > config.limits.max_requests_per_connection
            or self.pending_bytes() > config.server.read_pause_bytes
        )
        if too_much and not self._reading_paused:
            self._reading_paused = True
            self._transport.pause_reading()
        elif not too_much and self._reading_paused:
            self._reading_paused = False
            # We did not listen meanwhile, so the client's time starts again.
            now = self._loop.time()
            if self._last_frame_at is not None:
                self._last_frame_at = now
            if self._frame_started_at is not None:
                self._frame_started_at = now
            self._transport.resume_reading()
            self._arm_receive_timer()

    def _arm_receive_timer(self) -> None:
        """Make sure that a timer fires at the next deadline or earlier."""
        if self._discarding or self._reading_paused:
            return
        when, _ = self._next_deadline()
        # Deadlines mostly move further away. The old timer then fires too early, looks
        # again, and starts a new one. That is cheaper than a new timer for every frame.
        if self._receive_timer is None or when < self._receive_timer.when():
            if self._receive_timer is not None:
                self._receive_timer.cancel()
            self._receive_timer = self._loop.call_at(when, self._receive_timer_fired)

    def _next_deadline(self) -> tuple[float, str]:
        return self._server.config.timeouts.next_deadline(
            self._opened_at, self._last_frame_at, self._frame_started_at
        )

    def _receive_timer_fired(self) -> None:
        self._receive_timer = None
        if self._discarding or self._reading_paused:
            return
        when, kind = self._next_deadline()
        now = self._loop.time()
        if kind == "idle" and self._waiting:
            # The client is waiting for us, not the other way round.
            self._last_frame_at = now
        elif when <= now:
            self._server.metrics.increment(f"timeouts.{kind}")
            self.reset("idle" if kind == "idle" else "error", f"{kind} timeout")
            return
        self._arm_receive_timer()

    # --- Closing --------------------------------------------------------------

    def _set_reason(self, reason: str, detail: str | None = None) -> None:
        # The first reason is the cause; later ones are only its consequences.
        if self._reason is None:
            self._reason, self._detail = reason, detail

    def finish(self) -> None:
        """Answer what has arrived, then close."""
        self._discarding = True
        self._queue.put_nowait(_FINISH)

    def replace(self, message: p.Message) -> None:
        """A newer login took over: finish the replies, send message, then close."""
        self._discarding = True
        self._queue.put_nowait(p.encode(message))

    def reset(self, reason: str, detail: str | None = None) -> None:
        """Close at once with a reset (RST)."""
        self._discarding = True
        self._set_reason(reason, detail)
        if not self._lost:
            self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, _RESET_ON_CLOSE)
            self._transport.abort()

    def _close_after_error(self, reason: str, detail: str) -> None:
        """The error is sent. Give the client up to 1 s to close first."""
        self._discarding = True
        self._set_reason(reason, detail)
        if self._lost:
            return
        if self._eof:
            self._transport.close()
        elif self._server.limits.enter_close_wait(self.state):
            self._update_reading()
            if self._close_timer is not None:
                self._close_timer.cancel()
            self._close_timer = self._loop.call_later(
                self._server.config.timeouts.close_wait, self._close_wait_over
            )
        else:
            self.reset(reason)

    def _close_wait_over(self) -> None:
        if self.pending_bytes():
            # It does not even read the error. close() would wait for it for ever.
            self.reset("error")
        else:
            self._transport.close()

    def _clean_up(self) -> None:
        """The socket is closed and the last request is done. Runs exactly once."""
        for timer in (self._receive_timer, self._close_timer):
            if timer is not None:
                timer.cancel()
        while not self._queue.empty():  # arrived after the request that closed us
            item = self._queue.get_nowait()
            if isinstance(item, tuple):
                self._request_done(item[0]["type"], None)
        server = self._server
        server.service.disconnected(self.state)
        server.limits.connection_closed(self.state)
        server.metrics.connection_closed(self._reason)
        server.forget(self)
        log.info(
            "connection closed",
            extra={
                "data": {
                    **self._peer,
                    "student": self.state.student_id,
                    "reason": self._reason,
                    "detail": self._detail,
                    "requests": self._requests,
                    "seconds": round(self._loop.time() - self._opened_at, 3),
                }
            },
        )


class AsyncServer:
    """Owns the shared parts and the life of the process."""

    def __init__(self, config: ServerConfig) -> None:
        self.config = config
        self.connections: set[Connection] = set()
        self._all_closed = asyncio.Event()
        self._stop = asyncio.Event()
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

    def log_first_options(self, sock: socket.socket) -> None:
        """Log the options of the first accepted socket, as proof that they apply."""
        if not self._options_logged:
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

    def forget(self, conn: Connection) -> None:
        self.connections.discard(conn)
        if not self.connections:
            self._all_closed.set()

    # --- Life of the process --------------------------------------------------

    async def run(self) -> None:
        """Serve until SIGTERM or SIGINT, then shut down in order."""
        loop = asyncio.get_running_loop()
        for number in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(number, self._stop.set)
        finalizer = loop.create_task(self._finalize_at_grace_end())
        # backlog again: create_server() calls listen() a second time, with 100 by
        # default.
        acceptor = await loop.create_server(
            lambda: Connection(self), sock=self._listener, backlog=self.config.server.backlog
        )
        log.info("ready")
        await self._stop.wait()
        await self._shut_down(acceptor, finalizer)

    def _pending_bytes(self) -> int:
        # Runs in the sampler's thread. list() copies the set in one step, so the loop
        # cannot change it meanwhile.
        return sum(conn.pending_bytes() for conn in list(self.connections))

    async def _finalize_at_grace_end(self) -> None:
        # In steps of at most 1 s, because the exam follows the wall clock, and that can
        # be corrected while we sleep.
        while (remaining := self.config.exam.grace_end - system_clock()) > 0:
            await asyncio.sleep(min(remaining / 1000, 1))
        while True:
            try:
                # It waits for requests in progress, so it must not run on the loop.
                count = await asyncio.to_thread(self.service.finalize)
            except StoreError as exc:
                log.critical("finalizing failed, trying again: %s", exc)
                await asyncio.sleep(1)
            else:
                log.info("exam finalized", extra={"data": {"automatic_submissions": count}})
                return

    async def _shut_down(self, acceptor: asyncio.Server, finalizer: asyncio.Task) -> None:
        log.info("shutting down", extra={"data": {"connections": len(self.connections)}})
        acceptor.close()  # no new connections; the existing ones are not touched
        finalizer.cancel()  # a restarted server finalizes again

        for conn in list(self.connections):
            conn.finish()
        if self.connections:
            self._all_closed.clear()
            try:
                await asyncio.wait_for(self._all_closed.wait(), self.config.server.shutdown_s)
            except asyncio.TimeoutError:
                log.error("%d connection(s) did not finish in time", len(self.connections))
                for conn in list(self.connections):
                    conn.reset("error", "server shutdown")
                await asyncio.sleep(0.1)  # let the resets happen

        # In this order: all workers are done before the store closes, and the last
        # sample still sees the store.
        await asyncio.to_thread(self.service.close)
        final = self._sampler.stop()
        self.metrics.close()
        self._store.close()
        summary = final and {key: final[key] for key in ("uptime_s", "counters", "gauges")}
        log.info("stopped", extra={"data": {"metrics": summary}})


async def _main(config: ServerConfig) -> None:
    await AsyncServer(config).run()


def main() -> int:
    try:
        config = load_config("Asyncio exam server (V3)")
        log_writer = start_logging(config.server.log_level)
    except (ConfigError, ValueError) as exc:  # ValueError: unknown log level
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    try:
        asyncio.run(_main(config))
        return 0
    except (OSError, ValueError, StoreError) as exc:
        # The port is taken, the paper is missing, the database is damaged, ...
        log.critical("cannot run: %s", exc)
        return 1
    finally:
        log_writer.stop()  # writes the lines that are still queued


if __name__ == "__main__":
    sys.exit(main())
