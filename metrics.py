"""Server-side counters and latency measurements.

Owner: Member B
Status: STUB - not implemented.

Design
------
All three servers record through this module, so their numbers have the same
meaning and can be compared. Recording must be cheap, because it runs on every
request and would otherwise distort the measurements.

Latency is reported as percentiles, not only an average: an average hides the
small group of students who had a very slow response.
"""

from __future__ import annotations

from typing import Any


class Metrics:
    """Thread-safe collection of named counters and timings."""

    def increment(self, name: str, amount: int = 1) -> None:
        """Add amount to the counter called name."""
        raise NotImplementedError("metrics.Metrics.increment")

    def observe(self, name: str, seconds: float) -> None:
        """Record one duration, in seconds, under name."""
        raise NotImplementedError("metrics.Metrics.observe")

    def snapshot(self) -> dict[str, Any]:
        """Return a consistent copy of all metrics for export."""
        raise NotImplementedError("metrics.Metrics.snapshot")
