"""Durable answer storage: the source of the zero-loss guarantee.

Owner: Member A
Status: STUB - not implemented.

Design
------
The project promises that no acknowledged answer is lost. This module supplies
the half of that promise that concerns disk: save_answer() returns only once
the answer would survive a server crash. session.py supplies the other half by
acknowledging only after save_answer() returns.

Saving must also be idempotent. If an acknowledgement is lost in transit the
client retries, and the retry must not create a second answer or replace a
newer one.

Open decisions (Member A)
-------------------------
- Storage engine and its sync settings (what "durable" means in practice).
- Whether writes are batched to keep up with 2,000 students.
- How blocking disk writes are kept off the asyncio event loop.
"""

from __future__ import annotations


class AnswerStore:
    """Answers keyed by student and question; must be safe across threads."""

    def __init__(self, path: str) -> None:
        self._path = path

    def save_answer(
        self, student_id: str, question_id: str, answer: str, seq: int
    ) -> None:
        """Persist an answer, returning only when it is durable.

        seq is the client's sequence number; it identifies retries and stale
        updates. Raises on failure, in which case no acknowledgement may be
        sent.
        """
        raise NotImplementedError("store.AnswerStore.save_answer")

    def get_answers(self, student_id: str) -> dict[str, str]:
        """Return the student's latest answers as {question_id: answer}."""
        raise NotImplementedError("store.AnswerStore.get_answers")

    def close(self) -> None:
        """Flush pending work and release the underlying file."""
        raise NotImplementedError("store.AnswerStore.close")
