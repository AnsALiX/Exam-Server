"""Wire protocol: turning messages into bytes and back.

Owner: Member A
Specification: docs/PROTOCOL.md, sections 2 to 5.

Design
------
TCP is a byte stream, not a message stream: one recv() may return half a
message or several at once. This module restores the message boundaries and
checks what is inside each message.

It never opens or reads a socket. The asyncio, threaded and pool servers and the
load generator all share it, so a performance difference between the servers
cannot come from a difference in parsing.

Why a length prefix: the receiver knows exactly how many bytes to wait for. A
delimiter such as a newline would have to be searched for in every byte, and
escaped whenever it appears inside an answer.

Why reject before allocating: the length comes from the peer, and 4 bytes can
claim almost 4 GiB. The limit is checked as soon as those 4 bytes arrive, so a
false length costs the server nothing.

Why BAD_FRAME closes the connection but BAD_REQUEST does not: after a framing
error the stream cannot be trusted, and there may be no way to tell where the
next frame starts. A bad field leaves the boundaries intact, so the next frame
is still readable and one bad answer need not disconnect the student.
FrameError and RequestError keep the two cases apart.
"""

from __future__ import annotations

import json
import re
import socket
from collections.abc import Collection
from enum import Enum
from typing import Any

Message = dict[str, Any]

# --- Limits (spec sections 2 and 3) ------------------------------------------

HEADER_BYTES = 4
# Defaults. FrameDecoder and encode() accept max_body to override them.
MAX_CLIENT_BODY = 65_536  # client -> server, 64 KiB
MAX_SERVER_BODY = 2_621_440  # server -> client, 2.5 MiB

# WriteBuffer default: the largest reply, plus a small reply (ACK or ERROR, well
# under 1 KiB) for each of the 8 requests a client may have waiting.
MAX_WRITE_BUFFER = HEADER_BYTES + MAX_SERVER_BODY + 8 * 1024

MAX_ANSWER_CHARS = 10_000
# Larger integers lose precision in parsers that store numbers as doubles.
MAX_SEQ = 2**53 - 1

# --- Message types -----------------------------------------------------------

LOGIN = "LOGIN"
GET_PAPER = "GET_PAPER"
SAVE = "SAVE"
HEARTBEAT = "HEARTBEAT"
SUBMIT = "SUBMIT"
RESUME = "RESUME"
ACK = "ACK"
ERROR = "ERROR"

REQUEST_TYPES = frozenset({LOGIN, GET_PAPER, SAVE, HEARTBEAT, SUBMIT, RESUME})
REPLY_TYPES = frozenset({ACK, ERROR})

# --- Codes (spec section 5) --------------------------------------------------

BAD_FRAME = "BAD_FRAME"
BAD_REQUEST = "BAD_REQUEST"
AUTH_FAILED = "AUTH_FAILED"
INVALID_TOKEN = "INVALID_TOKEN"
RATE_LIMITED = "RATE_LIMITED"
OVERLOADED = "OVERLOADED"
EXAM_CLOSED = "EXAM_CLOSED"

ERROR_CODES = frozenset(
    {
        BAD_FRAME,
        BAD_REQUEST,
        AUTH_FAILED,
        INVALID_TOKEN,
        RATE_LIMITED,
        OVERLOADED,
        EXAM_CLOSED,
    }
)

# Not in ERROR_CODES: it reports a success and is sent in an ACK.
DUPLICATE_OK = "DUPLICATE_OK"

# Values of the "reason" field of EXAM_CLOSED.
NOT_STARTED = "NOT_STARTED"
ENDED = "ENDED"
SUBMITTED = "SUBMITTED"


class Direction(Enum):
    """Which way messages travel; decides the size limit and valid types."""

    CLIENT_TO_SERVER = "client to server"
    SERVER_TO_CLIENT = "server to client"


# --- Errors ------------------------------------------------------------------


class ProtocolError(Exception):
    """The peer violated the protocol. code is the error code to reply with."""

    code: str


class FrameError(ProtocolError):
    """The byte stream is corrupted: reply BAD_FRAME, then close.

    messages holds the valid messages that came before the bad frame in the
    same feed() call. They should be processed first, because each of them is
    owed a reply.
    """

    code = BAD_FRAME

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.messages: list[Message] = []


class RequestError(ProtocolError):
    """A field is not acceptable: reply BAD_REQUEST and stay connected."""

    code = BAD_REQUEST


class EncodeError(ValueError):
    """Our own message cannot be sent. A local problem, not the peer's."""


class WriteBufferFull(Exception):
    """The peer reads too slowly: close the connection.

    No error reply is possible, because it would have to wait behind the data
    that the peer is not reading.
    """


# --- Framing (spec section 2) ------------------------------------------------


def _default_max_body(direction: Direction) -> int:
    if direction is Direction.CLIENT_TO_SERVER:
        return MAX_CLIENT_BODY
    return MAX_SERVER_BODY


def to_json(value: Any) -> bytes:
    """Return value as it appears inside a frame: compact JSON in UTF-8."""
    try:
        # ensure_ascii=False: \uXXXX escapes would triple the size of Urdu text,
        # and a 10,000-character answer of emoji would no longer fit.
        # allow_nan=False: NaN and Infinity are not valid JSON.
        return json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
    except ValueError as exc:
        raise EncodeError(f"message cannot be encoded: {exc}") from exc


def encode(message: Message, max_body: int | None = None) -> bytes:
    """Return the complete frame for one message, ready to send.

    The direction, and so the default size limit, follows from the message
    type. Raises EncodeError if the message cannot be sent.
    """
    return _frame(to_json(message), message.get("type"), max_body)


def encode_with_json_field(
    message: Message, name: str, value_json: bytes, max_body: int | None = None
) -> bytes:
    """Like encode({**message, name: value}), with value already as JSON.

    The exam paper is the same for everyone and can be 512 KB. Encoding it once
    and inserting the bytes saves that work for every student. value_json must
    come from to_json(); it is not checked here. The frame is byte for byte the
    same as that of encode().
    """
    if name in message:
        raise EncodeError(f"field {name!r} would appear twice")
    body = to_json(message)
    # Open the object again before its closing brace. message always has a type,
    # so a comma is always right.
    body = b"".join((body[:-1], b",", to_json(name), b":", value_json, b"}"))
    return _frame(body, message.get("type"), max_body)


def _frame(body: bytes, message_type: Any, max_body: int | None) -> bytes:
    if message_type in REQUEST_TYPES:
        direction = Direction.CLIENT_TO_SERVER
    elif message_type in REPLY_TYPES:
        direction = Direction.SERVER_TO_CLIENT
    else:
        raise EncodeError(f"unknown message type: {message_type!r}")
    if max_body is None:
        max_body = _default_max_body(direction)
    if len(body) > max_body:
        raise EncodeError(f"body is {len(body)} bytes, the limit is {max_body}")
    return len(body).to_bytes(HEADER_BYTES, "big") + body


def _reject_constant(name: str) -> None:
    raise ValueError(f"{name} is not valid JSON")


class FrameDecoder:
    """Incremental decoder; use one instance per connection.

    It alternates between two states, reading a header and reading a body, and
    always knows how many bytes the current part still needs. It therefore
    never holds more than one incomplete frame.
    """

    def __init__(self, direction: Direction, max_body: int | None = None) -> None:
        self._max_body = (
            _default_max_body(direction) if max_body is None else max_body
        )
        # A server must not accept ACK, nor a client LOGIN.
        self._valid_types = (
            REQUEST_TYPES
            if direction is Direction.CLIENT_TO_SERVER
            else REPLY_TYPES
        )
        self._buffer = bytearray()
        self._reading_header = True
        self._missing = HEADER_BYTES
        self._failed = False

    @property
    def mid_frame(self) -> bool:
        """Whether part of a frame has arrived; the read timeout then applies."""
        return bool(self._buffer) or not self._reading_header

    def feed(self, data: bytes) -> list[Message]:
        """Add received bytes and return every message completed by them.

        Incomplete trailing bytes are kept for the next call. Raises FrameError
        if the stream is corrupted; the decoder cannot be used after that.
        """
        if self._failed:
            raise FrameError("the stream position was lost by an earlier error")

        messages: list[Message] = []
        # A memoryview slice does not copy the rest of the data each time.
        view = memoryview(data)
        try:
            while view:
                # Take only what the current part needs. Body bytes are never
                # stored before the header has been checked.
                part = view[: self._missing]
                view = view[len(part) :]
                self._buffer += part
                self._missing -= len(part)
                if self._missing:
                    break

                complete = bytes(self._buffer)
                self._buffer.clear()
                if self._reading_header:
                    self._missing = self._check_length(complete)
                else:
                    messages.append(self._parse_body(complete))
                    self._missing = HEADER_BYTES
                self._reading_header = not self._reading_header
        except FrameError as exc:
            self._failed = True
            exc.messages = messages
            raise
        return messages

    def _check_length(self, header: bytes) -> int:
        length = int.from_bytes(header, "big")
        if length == 0:
            raise FrameError("frame length is 0")
        if length > self._max_body:
            raise FrameError(
                f"frame length {length} is above the limit of {self._max_body}"
            )
        return length

    def _parse_body(self, body: bytes) -> Message:
        try:
            # Decode explicitly: given bytes, json.loads() would also accept
            # UTF-16 and UTF-32, which the spec does not allow.
            message = json.loads(
                body.decode("utf-8"), parse_constant=_reject_constant
            )
        except UnicodeDecodeError as exc:
            raise FrameError("body is not valid UTF-8") from exc
        except (ValueError, RecursionError) as exc:
            # RecursionError: thousands of nested "[" fit in one frame, and
            # would otherwise crash the connection handler.
            raise FrameError("body is not valid JSON") from exc

        if not isinstance(message, dict):
            raise FrameError("body is not a JSON object")
        message_type = message.get("type")
        # The isinstance check comes first because a list or object cannot be
        # looked up in a set.
        if not isinstance(message_type, str) or message_type not in self._valid_types:
            raise FrameError("type is missing or unknown")
        return message


# --- Request validation (spec sections 2 and 3) ------------------------------

_REQUIRED_FIELDS = {
    LOGIN: ("student_id", "credential"),
    GET_PAPER: ("token",),
    SAVE: ("token", "seq", "question_id", "answer"),
    HEARTBEAT: ("token",),
    SUBMIT: ("token", "seq"),
    RESUME: ("token", "last_seen_seq"),
}

# field: (shortest, longest), in characters
_STRING_LIMITS = {
    "student_id": (1, 32),
    "credential": (1, 128),
    "token": (32, 32),
    "question_id": (1, 32),
    "answer": (0, MAX_ANSWER_CHARS),
}

# field: smallest value; MAX_SEQ is the largest for both
_INTEGER_MINIMUMS = {"seq": 1, "last_seen_seq": 0}

_HEX = re.compile(r"[0-9a-fA-F]+")
# Every control character except tab (09), newline (0a) and carriage return
# (0d). Invisible joiners such as U+200C are not control characters and stay
# allowed, because Urdu text needs them.
_FORBIDDEN_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def validate_request(
    message: Message, paper_question_ids: Collection[str] | None
) -> None:
    """Raise RequestError if a decoded request breaks a field rule.

    message must come from a CLIENT_TO_SERVER FrameDecoder, which has already
    checked its type. Unknown extra fields are ignored, so that fields can be
    added later.

    Spec section 7 checks the token and the limits between the fields and the
    question_id. To follow that order, pass None here and call
    check_question_id() afterwards.

    Reuse of a seq with different content is not checked here: that needs the
    stored answers, so it belongs to session.py.
    """
    for field in _REQUIRED_FIELDS[message["type"]]:
        if field not in message:
            raise RequestError(f"{field} is missing")
        if field in _STRING_LIMITS:
            _check_string(field, message[field])
        else:
            _check_integer(field, message[field])

    if paper_question_ids is not None:
        check_question_id(message, paper_question_ids)


def check_question_id(
    message: Message, paper_question_ids: Collection[str]
) -> None:
    """Raise RequestError if a SAVE names a question that is not in the paper.

    Other requests have no question_id and always pass.
    """
    if message["type"] == SAVE and message["question_id"] not in paper_question_ids:
        raise RequestError("question_id is not in the paper")


def _check_string(field: str, value: Any) -> None:
    # Error texts name the field but never repeat its value, so credentials and
    # tokens cannot end up in a log.
    if not isinstance(value, str):
        raise RequestError(f"{field} must be a string")
    shortest, longest = _STRING_LIMITS[field]
    if not shortest <= len(value) <= longest:
        raise RequestError(f"{field} must have {shortest} to {longest} characters")
    if field == "token" and not _HEX.fullmatch(value):
        raise RequestError("token must be hexadecimal")
    if field == "answer" and _FORBIDDEN_CONTROL.search(value):
        raise RequestError("answer contains a forbidden control character")
    try:
        # JSON can carry half of a surrogate pair ("\ud800"). It is not a real
        # character and cannot be stored or sent back as UTF-8.
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise RequestError(f"{field} contains an invalid character") from exc


def _check_integer(field: str, value: Any) -> None:
    # bool is a subclass of int in Python, so true would otherwise pass as 1.
    if not isinstance(value, int) or isinstance(value, bool):
        raise RequestError(f"{field} must be an integer")
    smallest = _INTEGER_MINIMUMS[field]
    if not smallest <= value <= MAX_SEQ:
        raise RequestError(f"{field} must be from {smallest} to {MAX_SEQ}")


# --- Replies (spec section 4) ------------------------------------------------


def _make_reply(
    reply_type: str,
    request: str | None,
    seq: int | None,
    remaining_ms: int,
    server_time: int,
    extra: Message,
) -> Message:
    reply = {
        "type": reply_type,
        "request": request,
        "seq": seq,
        # During the grace window the difference is negative; the spec says 0.
        "remaining_ms": max(0, remaining_ms),
        "server_time": server_time,
    }
    overlap = reply.keys() & extra.keys()
    if overlap:
        raise ValueError(f"extra fields would replace {sorted(overlap)}")
    return {**reply, **extra}


def make_ack(
    request: str,
    seq: int | None,
    remaining_ms: int,
    server_time: int,
    **extra: Any,
) -> Message:
    """Build an ACK. extra holds the fields specific to the request type.

    For SAVE and SUBMIT, call this only once the data is durable: the client
    stops retrying when it receives the ACK.
    """
    return _make_reply(ACK, request, seq, remaining_ms, server_time, extra)


def make_error(
    request: str | None,
    seq: int | None,
    remaining_ms: int,
    server_time: int,
    code: str,
    message: str,
    close: bool,
    **extra: Any,
) -> Message:
    """Build an ERROR. extra holds fields such as retry_after_ms or reason.

    request is None if the request could not be read. close tells the client
    whether the server is about to close the connection.
    """
    if code not in ERROR_CODES:
        # Catches DUPLICATE_OK in particular, which must be sent in an ACK.
        raise ValueError(f"not an error code: {code!r}")
    return _make_reply(
        ERROR,
        request,
        seq,
        remaining_ms,
        server_time,
        {"code": code, "message": message, "close": close, **extra},
    )


# --- Writing -----------------------------------------------------------------


class WriteBuffer:
    """Outgoing bytes that a non-blocking socket has not accepted yet.

    send() may accept only part of the data, or none when the peer reads
    slowly. This class keeps the rest and continues from the right byte.

    It is for the threaded server (V1), and not thread-safe: only the thread
    that owns the connection may use it. The asyncio server (V3) does not need
    it, because asyncio's transport already buffers partial writes; there,
    call writer.write() and then await writer.drain().

    max_bytes limits the memory that one client can use by not reading.
    """

    def __init__(self, max_bytes: int = MAX_WRITE_BUFFER) -> None:
        self._max_bytes = max_bytes
        self._buffer = bytearray()

    @property
    def pending(self) -> int:
        """Number of bytes still waiting to be sent."""
        return len(self._buffer)

    def append(self, data: bytes) -> None:
        """Queue bytes behind those already waiting.

        Raises WriteBufferFull, and queues nothing, if they do not fit.
        """
        # Checked before adding: queuing part of a frame would break the framing.
        if len(self._buffer) + len(data) > self._max_bytes:
            raise WriteBufferFull(
                f"{len(self._buffer)} bytes are waiting and {len(data)} more "
                f"would pass the limit of {self._max_bytes}"
            )
        self._buffer += data

    def flush(self, sock: socket.socket) -> bool:
        """Send as much as the socket accepts now; return True if all is sent.

        On False, wait until the socket is writable (for example with select)
        and call flush() again. Connection errors are passed to the caller.
        """
        while self._buffer:
            try:
                sent = sock.send(self._buffer)
            except BlockingIOError:
                # The kernel's send buffer is full. This is normal flow control
                # and not a failure.
                return False
            # Remove only what was accepted: resending it would duplicate bytes
            # and break the framing for the receiver.
            del self._buffer[:sent]
        return True
