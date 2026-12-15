"""Wire protocol: turning messages into bytes and back.

Owner: Member A
Status: STUB - not implemented.

Design
------
TCP is a byte stream, not a message stream: one recv() may return half a
message or several at once. This module owns the framing that restores message
boundaries, and the validation of what is inside each frame.

It does no socket I/O. That lets the asyncio, threaded and pool servers (and
the load generator) share one implementation, so a performance difference
between servers cannot come from a difference in parsing.

Open decisions (Member A)
-------------------------
- Framing (length prefix or delimiter) and payload encoding.
- Maximum frame size. One is required: without it a client can make the server
  buffer unlimited data.
- The set of message types and their fields.
"""

from __future__ import annotations

from typing import Any

Message = dict[str, Any]


class ProtocolError(Exception):
    """The peer sent bytes that violate the protocol."""


def encode(message: Message) -> bytes:
    """Return the complete frame for one message, ready to send."""
    raise NotImplementedError("protocol.encode")


class FrameDecoder:
    """Incremental decoder; use one instance per connection."""

    def feed(self, data: bytes) -> list[Message]:
        """Add received bytes and return every message completed by them.

        Incomplete trailing bytes are kept for the next call. Raises
        ProtocolError if the stream is malformed or a frame is too large.
        """
        raise NotImplementedError("protocol.FrameDecoder.feed")
