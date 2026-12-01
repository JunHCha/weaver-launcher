"""How many request threads and pooled connections ``weaver api`` uses.

Synchronous request work runs on worker threads, and each thread holds at most
one pooled connection at a time (the nested Unit of Work guards enforce it).
Two budgets keep the pool from running dry:

- ``WRITE_SLOTS`` threads for writes (``run_write``). A write holds its
  connection while it waits up to 30 s for its store locks, so writes queued
  behind a busy store must not take every connection.
- ``READ_THREADS`` for everything else (anyio's default limiter: read routes,
  the per-request token and device lookups of authentication, static and
  capture file I/O).

``READ_THREADS + WRITE_SLOTS`` stays below ``POOL_SIZE``: the rest is spare
for the start-up recovery of pending Action results and the pool's own
reconnects. With writes queued behind a held lock, reads still get both a
thread and a connection.

Event streams wait on the event loop, not on threads, and use connections
outside the pool: one LISTEN connection per web UI subscription
(``weaver.web.MAX_SUBSCRIBERS``, 8) and one shared by every phone stream
(``weaver.events.hub.ChangeHub``; at most ``PhoneStreams.capacity`` phones,
4). The api process therefore opens at most ``POOL_SIZE + 8 + 1`` connections.
"""

import asyncio
import weakref
from collections.abc import Callable
from typing import Any

import anyio
import anyio.to_thread

POOL_SIZE = 16
WRITE_SLOTS = 6
READ_THREADS = 8
assert READ_THREADS + WRITE_SLOTS < POOL_SIZE

_writers: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, anyio.CapacityLimiter]"
_writers = weakref.WeakKeyDictionary()


def write_limiter() -> anyio.CapacityLimiter:
    """The write budget of the running event loop."""
    loop = asyncio.get_running_loop()
    limiter = _writers.get(loop)
    if limiter is None:
        limiter = _writers[loop] = anyio.CapacityLimiter(WRITE_SLOTS)
    return limiter


async def run_write(function: Callable[..., Any], *args: Any) -> Any:
    """Run a write (a Unit of Work) on a thread from the write budget."""
    return await anyio.to_thread.run_sync(function, *args, limiter=write_limiter())


def limit_read_threads(threads: int = READ_THREADS) -> None:
    """Cap the running loop's default thread budget (call inside the loop)."""
    anyio.to_thread.current_default_thread_limiter().total_tokens = threads
