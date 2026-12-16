"""Tests for protocol.py against docs/PROTOCOL.md, sections 2 to 5."""

import json
import random
import re
import socket
import sys
from pathlib import Path

import pytest

import protocol as p
from protocol import Direction, EncodeError, FrameDecoder, FrameError, RequestError

TOKEN = "9f2c4e6a8b0d1f3e5a7c9b2d4f6e8a0c"
QUESTIONS = {"Q1", "Q2"}
# Includes U+200C, an invisible joiner that Urdu text uses.
URDU = "ٹی سی پی ایک قابلِ اعتماد پروٹوکول ہے۔\nیہ‌ہے"

REQUESTS = {
    "LOGIN": {"type": "LOGIN", "student_id": "S1001", "credential": "pass"},
    "GET_PAPER": {"type": "GET_PAPER", "token": TOKEN},
    "SAVE": {
        "type": "SAVE",
        "token": TOKEN,
        "seq": 1,
        "question_id": "Q1",
        "answer": URDU,
    },
    "HEARTBEAT": {"type": "HEARTBEAT", "token": TOKEN},
    "SUBMIT": {"type": "SUBMIT", "token": TOKEN, "seq": 2},
    "RESUME": {"type": "RESUME", "token": TOKEN, "last_seen_seq": 0},
}
REPLIES = {
    "ACK": p.make_ack("GET_PAPER", None, 1000, 2000, saved_answers={"Q1": URDU}),
    "ERROR": p.make_error("SAVE", 3, 1000, 2000, p.BAD_REQUEST, "bad", False),
}

SPEC = (Path(__file__).parent.parent / "docs" / "PROTOCOL.md").read_text("utf-8")
SPEC_EXAMPLES = [
    json.loads(block) for block in re.findall(r"```json\n(.*?)```", SPEC, re.S)
]


def server_decoder(**kwargs):
    """The decoder a server uses: it reads requests."""
    return FrameDecoder(Direction.CLIENT_TO_SERVER, **kwargs)


def client_decoder(**kwargs):
    """The decoder a client uses: it reads replies."""
    return FrameDecoder(Direction.SERVER_TO_CLIENT, **kwargs)


def header(length):
    return length.to_bytes(4, "big")


def frame(body):
    """Frame raw bytes without encode(), so that bad bodies can be built."""
    return header(len(body)) + body


def padded_heartbeat(size):
    """A valid request of exactly size bytes; JSON allows trailing spaces."""
    return json.dumps(REQUESTS["HEARTBEAT"]).encode().ljust(size)


# --- Round trips and framing --------------------------------------------------


@pytest.mark.parametrize("message", REQUESTS.values(), ids=REQUESTS.keys())
def test_request_round_trip(message):
    assert server_decoder().feed(p.encode(message)) == [message]


@pytest.mark.parametrize("message", REPLIES.values(), ids=REPLIES.keys())
def test_reply_round_trip(message):
    assert client_decoder().feed(p.encode(message)) == [message]


def test_wire_format_is_exact():
    body = '{"type":"LOGIN","student_id":"طالب","credential":"x"}'.encode("utf-8")
    message = {"type": "LOGIN", "student_id": "طالب", "credential": "x"}
    # The prefix counts bytes, not characters, and excludes itself.
    assert p.encode(message) == header(len(body)) + body


def test_one_byte_at_a_time():
    decoder = server_decoder()
    data = p.encode(REQUESTS["SAVE"])
    for i in range(len(data) - 1):
        assert decoder.feed(data[i : i + 1]) == []
    assert decoder.feed(data[-1:]) == [REQUESTS["SAVE"]]


def test_empty_feed_returns_nothing():
    assert server_decoder().feed(b"") == []


def test_three_frames_in_one_chunk():
    messages = [REQUESTS["SAVE"], REQUESTS["HEARTBEAT"], REQUESTS["SUBMIT"]]
    data = b"".join(p.encode(m) for m in messages)
    assert server_decoder().feed(data) == messages


def test_frame_split_at_every_position():
    first, second = REQUESTS["SAVE"], REQUESTS["HEARTBEAT"]
    data = p.encode(first) + p.encode(second)
    for cut in range(len(data) + 1):
        decoder = server_decoder()
        assert decoder.feed(data[:cut]) + decoder.feed(data[cut:]) == [first, second]


def test_random_chunk_sizes():
    rng = random.Random(1)
    messages = [rng.choice(list(REQUESTS.values())) for _ in range(200)]
    data = b"".join(p.encode(m) for m in messages)
    decoder, received = server_decoder(), []
    while data:
        size = rng.randint(1, 300)
        received += decoder.feed(data[:size])
        data = data[size:]
    assert received == messages


def test_mid_frame_tells_whether_a_frame_is_incomplete():
    frame = p.encode({"type": "HEARTBEAT", "token": "0" * 32})
    decoder = FrameDecoder(Direction.CLIENT_TO_SERVER)
    assert not decoder.mid_frame
    for cut in (1, 4, 5, len(frame) - 1):  # inside and after the header, in the body
        decoder.feed(frame[:cut])
        assert decoder.mid_frame
        decoder.feed(frame[cut:])
        assert not decoder.mid_frame


# --- Size limits --------------------------------------------------------------


def test_limits_match_spec():
    assert p.MAX_CLIENT_BODY == 65_536
    assert p.MAX_SERVER_BODY == 2_621_440


def test_zero_length_is_rejected():
    with pytest.raises(FrameError):
        server_decoder().feed(header(0))


def test_maximum_length_is_accepted():
    body = padded_heartbeat(p.MAX_CLIENT_BODY)
    assert server_decoder().feed(frame(body)) == [REQUESTS["HEARTBEAT"]]


@pytest.mark.parametrize(
    "make_decoder, limit",
    [(server_decoder, p.MAX_CLIENT_BODY), (client_decoder, p.MAX_SERVER_BODY)],
)
def test_length_above_maximum_is_rejected_from_header_alone(make_decoder, limit):
    make_decoder().feed(header(limit))  # exactly the limit is allowed
    with pytest.raises(FrameError):
        make_decoder().feed(header(limit + 1))


def test_body_of_oversized_frame_is_never_buffered():
    decoder = server_decoder()
    with pytest.raises(FrameError):
        decoder.feed(header(p.MAX_CLIENT_BODY + 1) + b"x" * 5000)
    assert len(decoder._buffer) == 0


def test_limit_is_configurable():
    with pytest.raises(FrameError):
        server_decoder(max_body=10).feed(header(11))
    with pytest.raises(EncodeError):
        p.encode(REQUESTS["HEARTBEAT"], max_body=10)


# --- Corrupted streams --------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b'{"type": "LOGIN", "x": "\xff"}', id="invalid UTF-8"),
        pytest.param('{"type": "LOGIN"}'.encode("utf-16"), id="UTF-16"),
        pytest.param(b'{"type": "LOGIN"', id="invalid JSON"),
        pytest.param(b'{"type": "LOGIN", "x": NaN}', id="NaN"),
        pytest.param(b"[" * 60_000, id="deep nesting"),
        pytest.param(b'["LOGIN"]', id="array body"),
        pytest.param(b'"LOGIN"', id="string body"),
        pytest.param(b'{"token": "x"}', id="missing type"),
        pytest.param(b'{"type": "DELETE"}', id="unknown type"),
        pytest.param(b'{"type": ["LOGIN"]}', id="type is a list"),
        pytest.param(b'{"type": null}', id="type is null"),
        pytest.param(b'{"type": "ACK"}', id="reply sent to server"),
    ],
)
def test_bad_body_raises_frame_error(body):
    with pytest.raises(FrameError) as caught:
        server_decoder().feed(frame(body))
    assert caught.value.code == "BAD_FRAME"


def test_client_rejects_a_request():
    with pytest.raises(FrameError):
        client_decoder().feed(p.encode(REQUESTS["LOGIN"]))


def test_decoder_is_unusable_after_an_error():
    decoder = server_decoder()
    with pytest.raises(FrameError):
        decoder.feed(header(0))
    with pytest.raises(FrameError):
        decoder.feed(p.encode(REQUESTS["HEARTBEAT"]))


def test_messages_before_a_bad_frame_are_not_lost():
    with pytest.raises(FrameError) as caught:
        server_decoder().feed(p.encode(REQUESTS["SAVE"]) + header(0))
    assert caught.value.messages == [REQUESTS["SAVE"]]


# --- encode() -----------------------------------------------------------------


def test_encode_refuses_a_body_over_the_limit_for_its_direction():
    text = "x" * p.MAX_CLIENT_BODY
    with pytest.raises(EncodeError):
        p.encode({**REQUESTS["SAVE"], "answer": text})
    # The same text fits in a reply, which has a larger limit.
    p.encode(p.make_ack("GET_PAPER", None, 0, 0, paper=text))
    with pytest.raises(EncodeError):
        p.encode(p.make_ack("GET_PAPER", None, 0, 0, paper="x" * p.MAX_SERVER_BODY))


@pytest.mark.parametrize("character", ["\U0001f600", "\n", '"', "ہ"])
def test_longest_valid_answer_always_fits(character):
    message = {
        **REQUESTS["SAVE"],
        "seq": p.MAX_SEQ,
        "answer": character * p.MAX_ANSWER_CHARS,
    }
    p.validate_request(message, QUESTIONS)
    assert server_decoder().feed(p.encode(message)) == [message]


@pytest.mark.parametrize(
    "message",
    [
        {"type": "DELETE"},
        {},
        {"type": "ACK", "x": float("nan")},
        {"type": "ACK", "x": "\ud800"},
    ],
    ids=["unknown type", "no type", "NaN", "lone surrogate"],
)
def test_encode_refuses_messages_that_cannot_be_sent(message):
    with pytest.raises(EncodeError):
        p.encode(message)


def test_encode_with_json_field():
    paper = {"title": URDU, "n": [1, None]}
    ack = p.make_ack("GET_PAPER", None, 1, 2, saved_answers={"Q1": URDU})
    frame_bytes = p.encode_with_json_field(ack, "paper", p.to_json(paper))
    assert frame_bytes == p.encode({**ack, "paper": paper})
    with pytest.raises(EncodeError):
        p.encode_with_json_field(ack, "saved_answers", b"{}")
    with pytest.raises(EncodeError):  # the limit includes the inserted bytes
        p.encode_with_json_field(ack, "paper", b"1" * p.MAX_SERVER_BODY)


# --- validate_request() -------------------------------------------------------


@pytest.mark.parametrize("message", REQUESTS.values(), ids=REQUESTS.keys())
def test_valid_requests_pass(message):
    p.validate_request(message, QUESTIONS)


def test_unknown_extra_fields_are_ignored():
    p.validate_request({**REQUESTS["HEARTBEAT"], "future": 1}, QUESTIONS)


FIELDS = [
    (name, field)
    for name, message in REQUESTS.items()
    for field in message
    if field != "type"
]


@pytest.mark.parametrize("name, field", FIELDS)
def test_missing_field_is_rejected(name, field):
    message = {k: v for k, v in REQUESTS[name].items() if k != field}
    with pytest.raises(RequestError, match=field) as caught:
        p.validate_request(message, QUESTIONS)
    assert caught.value.code == "BAD_REQUEST"


@pytest.mark.parametrize("wrong", [None, True, 1.0, [], {}])
@pytest.mark.parametrize("name, field", FIELDS)
def test_wrong_type_is_rejected(name, field, wrong):
    with pytest.raises(RequestError, match=field):
        p.validate_request({**REQUESTS[name], field: wrong}, QUESTIONS)


def test_numbers_and_strings_are_not_interchangeable():
    with pytest.raises(RequestError, match="seq"):
        p.validate_request({**REQUESTS["SAVE"], "seq": "1"}, QUESTIONS)
    with pytest.raises(RequestError, match="answer"):
        p.validate_request({**REQUESTS["SAVE"], "answer": 1}, QUESTIONS)


def short_id(value):
    """Name for a test case. pytest puts it into an environment variable, which Windows
    limits to 32,767 characters. 10,000 escaped Urdu letters are longer than that."""
    text = str(value)
    return text if len(text) <= 40 else f"{text[:5]}...{len(text)} characters"


ACCEPTED = [
    ("LOGIN", "student_id", "x"),
    ("LOGIN", "student_id", "x" * 32),
    ("LOGIN", "credential", "x"),
    ("LOGIN", "credential", "x" * 128),
    ("SAVE", "seq", 1),
    ("SAVE", "seq", 2**53 - 1),
    ("SUBMIT", "seq", 2**53 - 1),
    ("RESUME", "last_seen_seq", 0),
    ("RESUME", "last_seen_seq", 2**53 - 1),
    ("SAVE", "answer", ""),
    ("SAVE", "answer", "x" * 10_000),
    ("SAVE", "answer", "ہ" * 10_000),
    ("SAVE", "answer", "tab\t newline\n return\r"),
]
REJECTED = [
    ("LOGIN", "student_id", ""),
    ("LOGIN", "student_id", "x" * 33),
    ("LOGIN", "credential", ""),
    ("LOGIN", "credential", "x" * 129),
    ("HEARTBEAT", "token", "a" * 31),
    ("HEARTBEAT", "token", "a" * 33),
    ("HEARTBEAT", "token", "g" * 32),
    ("HEARTBEAT", "token", "a" * 31 + "\n"),
    ("SAVE", "seq", 0),
    ("SAVE", "seq", -1),
    ("SAVE", "seq", 2**53),
    ("SUBMIT", "seq", 0),
    ("SUBMIT", "seq", 2**53),
    ("RESUME", "last_seen_seq", -1),
    ("RESUME", "last_seen_seq", 2**53),
    ("SAVE", "question_id", ""),
    ("SAVE", "question_id", "x" * 33),
    ("SAVE", "question_id", "Q99"),
    ("SAVE", "answer", "x" * 10_001),
    ("SAVE", "answer", "ہ" * 10_001),
    ("SAVE", "answer", "lone surrogate \ud800"),
]


@pytest.mark.parametrize("name, field, value", ACCEPTED, ids=short_id)
def test_values_at_the_limits_are_accepted(name, field, value):
    p.validate_request({**REQUESTS[name], field: value}, QUESTIONS)


@pytest.mark.parametrize(
    "name, field, value", REJECTED, ids=[f"{n}-{f}-{i}" for i, (n, f, _) in enumerate(REJECTED)]
)
def test_values_outside_the_limits_are_rejected(name, field, value):
    with pytest.raises(RequestError, match=field):
        p.validate_request({**REQUESTS[name], field: value}, QUESTIONS)


@pytest.mark.parametrize("length", [1, 32])
def test_question_id_length_limits(length):
    question = "x" * length
    p.validate_request({**REQUESTS["SAVE"], "question_id": question}, {question})


def test_every_control_character_except_three_is_rejected():
    allowed = {"\t", "\n", "\r"}
    for code in [*range(0x00, 0x20), *range(0x7F, 0xA0)]:
        message = {**REQUESTS["SAVE"], "answer": f"a{chr(code)}b"}
        if chr(code) in allowed:
            p.validate_request(message, QUESTIONS)
        else:
            with pytest.raises(RequestError, match="control"):
                p.validate_request(message, QUESTIONS)


def test_question_check_can_be_done_separately():
    message = {**REQUESTS["SAVE"], "question_id": "Q99"}
    p.validate_request(message, None)
    with pytest.raises(RequestError, match="question_id"):
        p.check_question_id(message, QUESTIONS)
    p.check_question_id(REQUESTS["HEARTBEAT"], QUESTIONS)


def test_error_text_does_not_reveal_the_value():
    secret = "my-secret" * 20
    with pytest.raises(RequestError) as caught:
        p.validate_request({**REQUESTS["LOGIN"], "credential": secret}, QUESTIONS)
    assert "my-secret" not in str(caught.value)


# --- Replies ------------------------------------------------------------------

COMMON = {"type", "request", "seq", "remaining_ms", "server_time"}


def test_spec_examples_cover_every_message():
    assert {m["type"] for m in SPEC_EXAMPLES} == p.REQUEST_TYPES | p.REPLY_TYPES


@pytest.mark.parametrize(
    "example", [m for m in SPEC_EXAMPLES if m["type"] in p.REQUEST_TYPES],
    ids=lambda m: m["type"],
)
def test_spec_request_examples_are_valid(example):
    p.validate_request(example, QUESTIONS)


@pytest.mark.parametrize(
    "example", [m for m in SPEC_EXAMPLES if m["type"] in p.REPLY_TYPES],
    ids=lambda m: f"{m['type']}-{m['request']}",
)
def test_builders_reproduce_spec_reply_examples(example):
    arguments = {k: v for k, v in example.items() if k != "type"}
    builder = p.make_ack if example["type"] == "ACK" else p.make_error
    assert builder(**arguments) == example


def test_ack_fields():
    assert p.make_ack("SAVE", 1, 5, 6).keys() == COMMON
    duplicate = p.make_ack("SAVE", 1, 5, 6, code=p.DUPLICATE_OK)
    assert duplicate.keys() == COMMON | {"code"}


def test_error_fields():
    error = p.make_error(None, None, 5, 6, p.BAD_FRAME, "bad length", True)
    assert error.keys() == COMMON | {"code", "message", "close"}
    assert error["request"] is None and error["close"] is True


def test_remaining_time_is_never_negative():
    assert p.make_ack("SAVE", 1, -1, 0)["remaining_ms"] == 0
    assert p.make_error(None, None, -1, 0, p.BAD_FRAME, "", True)["remaining_ms"] == 0


def test_codes_match_spec():
    table = SPEC.split("## 5. Codes")[1].split("## 6.")[0]
    codes = set(re.findall(r"^\| `([A-Z_]+)` \|", table, re.M))
    assert codes == p.ERROR_CODES | {p.DUPLICATE_OK}


@pytest.mark.parametrize("code", [p.DUPLICATE_OK, "NO_SUCH_CODE"])
def test_make_error_rejects_codes_that_are_not_errors(code):
    with pytest.raises(ValueError):
        p.make_error("SAVE", 1, 0, 0, code, "", False)


def test_extra_fields_cannot_replace_standard_ones():
    with pytest.raises(ValueError):
        p.make_ack("SAVE", 1, 0, 0, type="ERROR")


# --- WriteBuffer --------------------------------------------------------------


class FakeSocket:
    """Accepts at most limit bytes per send and blocks on the chosen calls."""

    def __init__(self, limit, block_on=()):
        self.limit = limit
        self.block_on = set(block_on)
        self.calls = 0
        self.received = b""

    def send(self, data):
        self.calls += 1
        if self.calls in self.block_on:
            raise BlockingIOError
        accepted = bytes(data[: self.limit])
        self.received += accepted
        return len(accepted)


def test_write_buffer_handles_partial_sends():
    buffer, sock = p.WriteBuffer(), FakeSocket(limit=3)
    buffer.append(b"hello ")
    buffer.append(b"world")
    assert buffer.flush(sock) is True
    assert sock.received == b"hello world"
    assert sock.calls == 4
    assert buffer.pending == 0


def test_write_buffer_keeps_the_rest_when_the_socket_blocks():
    buffer, sock = p.WriteBuffer(), FakeSocket(limit=3, block_on={2})
    buffer.append(b"abcdefgh")
    assert buffer.flush(sock) is False
    assert sock.received == b"abc"
    assert buffer.pending == 5
    # Data queued while blocked must come after the data already waiting.
    buffer.append(b"ij")
    assert buffer.flush(sock) is True
    assert sock.received == b"abcdefghij"


def test_write_buffer_passes_on_connection_errors():
    class BrokenSocket:
        def send(self, data):
            raise ConnectionResetError

    buffer = p.WriteBuffer()
    buffer.append(b"x")
    with pytest.raises(ConnectionResetError):
        buffer.flush(BrokenSocket())


def test_flushing_an_empty_buffer_sends_nothing():
    sock = FakeSocket(limit=3)
    assert p.WriteBuffer().flush(sock) is True
    assert sock.calls == 0


def test_write_buffer_limit():
    buffer = p.WriteBuffer(max_bytes=10)
    buffer.append(b"x" * 10)  # exactly the limit is allowed
    with pytest.raises(p.WriteBufferFull):
        buffer.append(b"y")
    # Nothing of the refused data was queued.
    assert buffer.pending == 10
    # Once the peer has read something, there is room again.
    sock = FakeSocket(limit=4, block_on={2})
    assert buffer.flush(sock) is False
    buffer.append(b"z" * 4)
    assert buffer.flush(sock) is True
    assert sock.received == b"x" * 10 + b"z" * 4


def test_default_write_buffer_holds_the_largest_reply_and_eight_small_ones():
    buffer = p.WriteBuffer()
    buffer.append(b"x" * (p.HEADER_BYTES + p.MAX_SERVER_BODY))
    # A RESUME reply for a one-hour exam, the longest of the small replies.
    resume = p.make_ack(
        "RESUME", None, 1, 2, exam_end=3, held_seqs=list(range(1, 121)), submitted=False
    )
    for _ in range(8):
        buffer.append(p.encode(resume))
    with pytest.raises(p.WriteBufferFull):
        buffer.append(b"x" * 8 * 1024)


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows accepts a whole non-blocking send() at once, however large, so the "
    "send buffer never fills up",
)
def test_large_reply_over_a_real_socket():
    """The kernel's send buffer fills up, so the writer really blocks."""
    message = p.make_ack("GET_PAPER", None, 0, 0, paper="ہ" * 1_000_000)
    writer, reader = socket.socketpair()
    with writer, reader:
        writer.setblocking(False)
        reader.settimeout(5)
        buffer, decoder = p.WriteBuffer(), client_decoder()
        buffer.append(p.encode(message))
        assert buffer.flush(writer) is False
        received = []
        while not received:
            received = decoder.feed(reader.recv(65_536))
            buffer.flush(writer)
        assert received == [message]
        assert buffer.pending == 0
