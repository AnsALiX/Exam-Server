"""Thread-pool exam server: a fixed number of worker threads.

Owner: Member B
Status: STUB - not implemented.

Design
------
A fixed pool bounds memory and thread count whatever the number of clients.
The trade-off is that if a worker is held for a whole connection, clients
beyond the pool size wait even when every connected client is idle.

Only connection handling lives here. Framing, exam rules, storage, limits and
metrics come from the shared modules, which keeps the comparison with
server_async.py and server_threaded.py fair.

Open decisions (Member B)
-------------------------
- Whether a worker is held per connection or per request.
- Pool size, and what happens to clients when the queue is full.
"""

from __future__ import annotations

import socket


def handle_client(conn: socket.socket, address: tuple[str, int]) -> None:
    """Serve one connection on a pool worker."""
    raise NotImplementedError("server_pool.handle_client")


def serve(host: str, port: int, workers: int) -> None:
    """Listen on host:port, serving clients with a fixed set of workers."""
    raise NotImplementedError("server_pool.serve")
