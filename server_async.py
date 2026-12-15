"""Asyncio exam server: one thread, one event loop, one coroutine per client.

Owner: Member A
Status: STUB - not implemented.

Design
------
Exam clients are idle most of the time. A waiting coroutine costs far less
memory than a waiting thread, which is why this model is a candidate for 2,000
concurrent students. The cost is that any blocking call stalls every client,
so disk writes must not run directly on the event loop.

Only connection handling lives here. Framing, exam rules, storage, limits and
metrics come from the shared modules, which keeps the comparison with
server_threaded.py and server_pool.py fair.
"""

from __future__ import annotations

import asyncio


async def handle_client(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Serve one connection until it closes, times out or breaks protocol."""
    raise NotImplementedError("server_async.handle_client")


async def serve(host: str, port: int) -> None:
    """Listen on host:port and serve clients until cancelled."""
    raise NotImplementedError("server_async.serve")
