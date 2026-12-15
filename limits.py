"""Connection limits: the server's application-level hardening.

Owner: Member B
Status: STUB - not implemented.

Design
------
A slowloris client holds connections open while sending almost nothing. Limits
on how many connections exist, and how long a silent one may stay, keep such a
client from using up the server.

These limits apply only to connections the kernel has already accepted. A SYN
flood fills the kernel's queue before accept() returns, so it has to be
handled in the operating system or network, not here.

Open decisions (Member B)
-------------------------
- Values for the total limit, per-address limit and timeouts. Many students may
  share one address behind campus NAT, so a low per-address limit would lock
  out real students.
"""

from __future__ import annotations


class ConnectionLimiter:
    """Counts open connections in total and per address; thread-safe."""

    def __init__(self, max_total: int, max_per_ip: int) -> None:
        self._max_total = max_total
        self._max_per_ip = max_per_ip

    def try_acquire(self, ip: str) -> bool:
        """Reserve a slot for ip; return False if a limit is reached."""
        raise NotImplementedError("limits.ConnectionLimiter.try_acquire")

    def release(self, ip: str) -> None:
        """Give back a slot; call exactly once per successful acquire."""
        raise NotImplementedError("limits.ConnectionLimiter.release")
