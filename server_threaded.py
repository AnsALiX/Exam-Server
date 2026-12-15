"""Thread-per-connection exam server.

Owner: Member B
Status: STUB - not implemented.

Design
------
Each accepted connection gets its own thread running ordinary blocking code.
It is the simplest model to reason about, and it serves as the baseline: the
cost to measure is the memory and context switching of one thread per student.

Only connection handling lives here. Framing, exam rules, storage, limits and
metrics come from the shared modules, which keeps the comparison with
server_async.py and server_pool.py fair.
"""

from __future__ import annotations

import socket


def handle_client(conn: socket.socket, address: tuple[str, int]) -> None:
    """Serve one connection until it closes, times out or breaks protocol."""
    raise NotImplementedError("server_threaded.handle_client")


def serve(host: str, port: int) -> None:
    """Listen on host:port, starting one thread per accepted connection."""
    raise NotImplementedError("server_threaded.serve")
