# Viva notes: protocol.py (Member A)

Code: [protocol.py](../../protocol.py). Tests:
[test_protocol.py](../../tests/test_protocol.py). Rules:
[PROTOCOL.md](../PROTOCOL.md), sections 2 to 5.

The code and these notes were generated with Claude Code, as recorded in
[AI_DECLARATION.md](../../AI_DECLARATION.md). Say so if asked. Read the code next to
these notes, and practise the answers in your own words.

## The idea in one minute

TCP delivers a stream of bytes and does not keep message boundaries. We put a
4-byte length in front of every JSON message, so the receiver knows how many bytes
to wait for. `protocol.py` does three jobs: it builds and splits frames, checks the
fields of requests, and builds replies. It never opens or reads a socket, so all
three servers and the load generator use the same code.

## How one request passes through

1. The server calls `recv()` and gives the bytes to `FrameDecoder.feed()`.
2. `feed()` returns the complete messages, or raises `FrameError`. The server then
   replies `BAD_FRAME` and closes.
3. `validate_request()` checks the fields, or raises `RequestError`. The server then
   replies `BAD_REQUEST` and stays connected.
4. The session and store do the work.
5. `make_ack()` or `make_error()` builds the reply, and `encode()` turns it into a
   frame.
6. The threaded server sends it with `WriteBuffer`. The asyncio server uses its own
   transport.

## Walkthrough

### `encode(message, max_body=None)`

Turns a dict into JSON, then UTF-8 bytes, then adds the length.

- **The length counts bytes, not characters.** One Urdu letter is one character but
  two bytes. Counting characters would make the receiver stop too early.
- **`ensure_ascii=False`** sends text as plain UTF-8. Python's default writes
  `\uXXXX`, which is 6 bytes per Urdu letter and 12 per emoji. 10,000 emoji would
  then need 120,000 bytes, above the 65,536 limit.
- **The limit follows from the message type:** requests get the client limit, ACK and
  ERROR the server limit.
- **`EncodeError` is separate from `FrameError`,** because it means our own message
  is wrong, not the peer's.

### `to_json(value)` and `encode_with_json_field(message, name, value_json)`

`to_json()` is the JSON step of `encode()`. `encode_with_json_field()` inserts a value that is
already JSON. The exam paper uses it, so that it is encoded once and not for every student.

### `FrameDecoder.feed(data)`

Alternates between reading a header (4 bytes) and reading a body (N bytes).
`_missing` holds how many bytes the current part still needs.

Example: the bytes of a 50-byte frame arrive as 3, then 51.

| Call | Bytes | State afterwards | Returns |
|------|-------|------------------|---------|
| 1 | 3 | Header incomplete, 1 byte missing | `[]` |
| 2 | 51 | Header completed (N = 50), then the body completed | `[message]` |

- **It takes only what the current part needs.** A body byte is therefore never stored
  before the length has been checked.
- **After an error it refuses to continue**, because the position in the stream is
  lost.
- **`FrameError.messages`** holds valid messages that arrived just before the bad
  frame. Without it, a good SAVE in the same chunk would be dropped without a reply.

### `_check_length(header)`

Rejects 0 and anything above the limit. A 4-byte number can claim almost 4 GiB, so
this must happen before any memory is used for the body.

### `_parse_body(body)`

Checks in order: UTF-8, JSON, object, known `type`. Three checks are easy to miss:

- **`NaN`** is accepted by Python but is not valid JSON, so it is rejected.
- **Deep nesting**, such as 60,000 `[` characters, raises `RecursionError`, which is
  not a `ValueError`. If it were not caught, one client could crash its handler.
- **Direction:** a server does not accept `ACK`, and a client does not accept `LOGIN`.

### `validate_request(message, paper_question_ids)`

Looks up the required fields for the message type in a table, then checks each one
with `_check_string()` or `_check_integer()`.

- **`true` is not a number.** In Python `bool` is a kind of `int`, so `seq: true`
  would pass as 1 without the extra check.
- **Error texts never contain the value**, so a password cannot reach a log.
- **Control characters** are forbidden in answers, apart from tab, newline and
  carriage return. U+200C, which Urdu uses, is not a control character and is allowed.
- **Half of a surrogate pair** (`"\ud800"`) is legal in JSON but cannot be stored as
  UTF-8, so it is rejected here instead of failing later in the database.
- **Passing `None`** skips the question check. Section 7 of the spec checks the token
  and limits first, and `check_question_id()` then does the last step.

### `make_ack()` and `make_error()`

Build replies with the standard fields, plus extra ones such as `token`.

- `remaining_ms` is never below 0, even during the grace window.
- `make_error()` refuses `DUPLICATE_OK`, because that is a success and belongs in an
  ACK.
- Extra fields cannot replace standard ones such as `type`.

### `WriteBuffer`

`send()` may accept only part of the data. `WriteBuffer` removes the bytes that were
accepted and keeps the rest.

- **`BlockingIOError` is normal.** It means that the kernel's send buffer is full,
  usually because the peer reads slowly. This is TCP flow control.
- `flush()` returns `False` in that case. The server waits until the socket is
  writable and calls it again.
- **It has a limit**, `MAX_WRITE_BUFFER`: the largest reply plus 8 small ones. A
  client that keeps sending requests but never reads the replies would otherwise
  fill the server's memory. `append()` then raises `WriteBufferFull`, and the server
  closes the connection.
- It is not thread-safe. Only the thread that owns the connection may use it.

## Rejected alternatives

| Alternative | Why we did not choose it |
|-------------|--------------------------|
| Newline after each message | Every byte must be searched, and the size is unknown until the end arrives |
| Fixed-size messages | A heartbeat would be as large as the longest answer |
| Length written as text, as in HTTP | Needs its own parsing and its own delimiter |
| 2-byte length | Largest value is 65,535, too small for the 2.5 MiB paper reply |
| Binary format or Protocol Buffers | Smaller, but harder to read in Wireshark and needs extra tools |
| `recv_exactly(n)` helper | Blocks a thread, so asyncio could not share it |
| `sendall()` | With a non-blocking socket it can fail after sending an unknown part of the data |
| Close on every error | One bad answer would disconnect the student |
| Skip a bad frame and continue | After a wrong length, the start of the next frame is unknown |

## Likely questions

**1. Why do you need framing? TCP is reliable.**
Reliable means that the bytes arrive, in order. It does not mean that one `send()`
matches one `recv()`. TCP may split or join our messages, so we mark the boundaries
ourselves.

**2. What happens if only 2 of the 4 length bytes arrive?**
`feed()` stores them and returns an empty list. `_missing` is 2. The next call
continues from there. A test sends a frame one byte at a time to prove it.

**3. Why big-endian?**
It is network byte order, the convention in Internet protocols. What matters is that
both sides agree. Stating it explicitly means the result does not depend on the CPU.

**4. A client sends the length 4,294,967,295. What happens?**
The decoder compares it with 65,536 as soon as the 4 bytes arrive and raises
`FrameError`. No body is stored. The server replies `BAD_FRAME` and closes.

**5. Does this stop a slowloris attack?**
Only partly. It limits the memory per connection to one incomplete frame. A client can
still send one byte at a time and hold the connection open. The server's 10-second
read timeout and the connection limits handle that.

**6. Why does `BAD_FRAME` close the connection when `BAD_REQUEST` does not?**
After a wrong length we do not know where the next frame starts. With a bad field we
do, so we can continue. Invalid JSON with a correct length is a middle case: we could
skip it, but it means that the client is faulty, and one simple rule is safer.

**7. Where did the numbers 65,536 and 2.5 MiB come from?**
The longest answer is 10,000 characters, at most 40,000 bytes in UTF-8, so 64 KiB
leaves room for the other fields. The largest reply is a 512 KiB paper plus 40 such
answers, about 2.1 MB. Both are defaults that can be changed.

**8. How do you know that it works?**
The tests split frames at every position, use random chunk sizes, and check each limit
on both sides. They also compare the code with the examples in the spec. One test
sends a 2 MB reply through a real socket. They do not show speed: E1 and E8 will
measure that.

## Practise before the viva

- Draw the states of `FrameDecoder`, and follow three frames arriving in one chunk.
- Remove the `length > self._max_body` check, run the tests, and explain which ones
  fail. Then put it back.
- Capture one SAVE in Wireshark and find the 4 length bytes.
