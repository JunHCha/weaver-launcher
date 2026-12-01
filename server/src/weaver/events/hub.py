"""One shared LISTEN connection that wakes every phone change stream.

The phone streams (``/mobile/v1/events``) carry no event data, only "read
``/changes`` now", so they do not need a subscription of their own: one
``ChangeHub`` per api process listens on the outbox channel and wakes every
subscriber. Subscribers wait on an in-memory signal and hold no database
connection. The api process therefore keeps at most one connection outside
its pool for all phones together (the web UI's ``/api/events`` keeps one per
browser subscription, ``weaver.web.MAX_SUBSCRIBERS``).

What wakes the subscribers:

- a committed outbox event whose topic is one of ``topics``. After each
  ``NOTIFY`` the hub reads only ``max(seq)`` and whether any new row has such a
  topic; it never reads payloads.
- ``poke()``, called from any thread: this process committed a change the
  outbox does not announce (``weaver.api.app`` installs it on store writes).
- every (re)connection of the LISTEN connection: a change committed while the
  hub was not listening (before its first connection, or while the database
  connection was lost) was never seen, so every subscriber is told to read
  again. A subscription that joins while the hub is already listening is
  woken at once, so a first wake-up always means "listening now".

The connection exists only while someone is subscribed: the first subscriber
starts it, the last one leaving closes it. A lost connection is retried every
``retry_seconds`` while subscribers remain.

Places are limited (``capacity``) and keyed: a new subscription under a key
that is already subscribed closes the older one (one stream per phone), and a
subscription beyond ``capacity`` is refused. A subscription older than
``abandoned_after_seconds`` is taken back when someone joins: a stream ends
by its lifetime and gives its place back however it ends, so an older one was
left behind by a request that never started streaming. All bookkeeping runs
on the event loop of the streams; only ``poke`` may be called from other
threads.

Any failure of the LISTEN connection, expected or not, is logged (its class
name only) and retried while subscribers remain: a listener that stopped
would leave open streams with keep-alives and no signal.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from weaver.db.conn import AsyncConn
from weaver.events.outbox import CHANNEL

logger = logging.getLogger("weaver.events")

Connect = Callable[[str], Awaitable[AsyncConn]]
#: ``application_name`` of the hub's connection (visible in ``pg_stat_activity``).
APPLICATION_NAME = "weaver-phone-events"
#: How long one connection attempt may take before it fails and is retried.
CONNECT_TIMEOUT_SECONDS = 10


async def connect(url: str) -> AsyncConn:
    conn: AsyncConn = await psycopg.AsyncConnection.connect(
        url,
        autocommit=True,
        row_factory=dict_row,
        application_name=APPLICATION_NAME,
        connect_timeout=CONNECT_TIMEOUT_SECONDS,
    )
    return conn


class Subscription:
    """One subscriber's wake-up signal; ``closed`` once replaced or left."""

    def __init__(self, key: str) -> None:
        self.key = key
        self.closed = False
        self.joined = time.monotonic()
        self._signal = asyncio.Event()

    def wake(self) -> None:
        self._signal.set()

    def close(self) -> None:
        self.closed = True
        self._signal.set()

    @property
    def woken(self) -> bool:
        return self._signal.is_set()

    def clear(self) -> None:
        """Forget wake-ups so far (they are about to be answered)."""
        self._signal.clear()

    async def wait(self, timeout: float) -> bool:
        """Whether a wake-up (or ``close``) came within ``timeout`` seconds.

        The signal stays set until ``clear``.
        """
        if self._signal.is_set():
            return True
        try:
            await asyncio.wait_for(self._signal.wait(), timeout)
        except TimeoutError:
            return False
        return True


class ChangeHub:
    def __init__(
        self,
        url: str,
        *,
        topics: Iterable[str],
        capacity: int,
        idle_seconds: float = 15.0,
        retry_seconds: float = 1.0,
        abandoned_after_seconds: float | None = None,
        connect: Connect = connect,
    ) -> None:
        self.url = url
        self.topics = sorted(set(topics))
        self.capacity = capacity
        self.idle_seconds = idle_seconds
        self.retry_seconds = retry_seconds
        self.abandoned_after_seconds = abandoned_after_seconds
        self._connect = connect
        self._subscribers: dict[str, Subscription] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[None] | None = None
        self._stopped: asyncio.Task[None] | None = None
        #: Whether the LISTEN connection is open now (for tests and status).
        self.listening = False
        #: How many times the LISTEN connection was opened.
        self.connections = 0

    @property
    def subscribed(self) -> int:
        return len(self._subscribers)

    def join(self, key: str) -> Subscription | None:
        """A new subscription for ``key``; None when every place is taken.

        An open subscription under the same key is closed and its place reused,
        and so is any subscription older than ``abandoned_after_seconds``.
        """
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            # Streams of one process share one loop; a new loop (tests) starts over.
            self._subscribers.clear()
            self._task = self._stopped = None
            self.listening = False
            self._loop = loop
        self._take_back_abandoned()
        older = self._subscribers.pop(key, None)
        if older is not None:
            older.close()
        if len(self._subscribers) >= self.capacity:
            return None
        subscription = Subscription(key)
        if self.listening:
            subscription.wake()
        self._subscribers[key] = subscription
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._listen(self._stopped))
            self._stopped = None
        return subscription

    def _take_back_abandoned(self) -> None:
        if self.abandoned_after_seconds is None:
            return
        oldest = time.monotonic() - self.abandoned_after_seconds
        for key, subscription in list(self._subscribers.items()):
            if subscription.joined < oldest:
                del self._subscribers[key]
                subscription.close()
                logger.warning("phone change hub: took back an abandoned place")

    def leave(self, subscription: Subscription) -> None:
        """Give the place back (a replaced subscription has none left)."""
        subscription.closed = True
        if self._subscribers.get(subscription.key) is subscription:
            del self._subscribers[subscription.key]
        if not self._subscribers and self._task is not None:
            self._task.cancel()
            # A new listener waits for this one to close its connection first.
            self._stopped, self._task = self._task, None

    def poke(self) -> None:
        """Wake every subscriber; safe from any thread, a no-op without one."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._wake_all)
        except RuntimeError:
            pass  # the loop closed meanwhile: nobody is listening any more

    def _wake_all(self) -> None:
        for subscription in self._subscribers.values():
            subscription.wake()

    async def _listen(self, previous: "asyncio.Task[None] | None") -> None:
        if previous is not None:
            await asyncio.gather(previous, return_exceptions=True)
        while self._subscribers:
            try:
                await self._follow()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # retried, never fatal
                logger.warning("phone change hub: %s", type(error).__name__)
            self.listening = False
            if self._subscribers:
                await asyncio.sleep(self.retry_seconds)

    async def _follow(self) -> None:
        conn = await self._connect(self.url)
        try:
            await conn.execute(sql.SQL("LISTEN {}").format(sql.Identifier(CHANNEL)))
            last = await self._head(conn)
            self.connections += 1
            self.listening = True
            # Changes committed while nobody listened were never seen.
            self._wake_all()
            while True:
                async for _ in conn.notifies(timeout=self.idle_seconds, stop_after=1):
                    pass
                # Also after an idle period: the read notices a lost connection.
                last, relevant = await self._since(conn, last)
                if relevant:
                    self._wake_all()
        finally:
            self.listening = False
            await conn.close()

    async def _head(self, conn: AsyncConn) -> int:
        cursor = await conn.execute("SELECT last_seq FROM outbox_sequence")
        row: Any = await cursor.fetchone()
        assert row is not None
        return int(row["last_seq"])

    async def _since(self, conn: AsyncConn, last: int) -> tuple[int, bool]:
        """The newest ``seq`` and whether any event after ``last`` matters."""
        cursor = await conn.execute(
            "SELECT max(seq) AS head, coalesce(bool_or(topic = ANY(%s)), false)"
            " AS relevant FROM outbox_event WHERE seq > %s",
            (self.topics, last),
        )
        row: Any = await cursor.fetchone()
        if row is None or row["head"] is None:
            return last, False
        return int(row["head"]), bool(row["relevant"])
