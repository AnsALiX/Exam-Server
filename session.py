"""Per-student exam session: what each message means and when it is allowed.

Owner: Member A
Status: STUB - not implemented.

Design
------
A session takes one decoded message and returns one reply. It knows nothing
about sockets, threads or the event loop, so all three servers run the same
exam logic and the rules can be tested without a network.

Key invariant: an acknowledgement is returned only after the store reports the
answer as durable. Acknowledging earlier would allow a crash to lose an answer
the student was told is safe.

Open decisions (Member A)
-------------------------
- Session states and the legal transitions between them.
- How a student reconnects and resumes after a dropped connection.
"""

from __future__ import annotations

from protocol import Message
from store import AnswerStore


class Session:
    """State for one connected student."""

    def __init__(self, store: AnswerStore) -> None:
        self._store = store

    def handle(self, message: Message) -> Message:
        """Apply one client message and return the reply to send."""
        raise NotImplementedError("session.Session.handle")
