"""Asynchronous event subscription: LISTEN for wake-ups, read the outbox for data.

Each subscription holds one autocommit connection. It starts listening before
it replays, so an event committed during replay still wakes it, and it reads
``seq > last`` after every wake-up. Delivery is therefore committed-only, in
``seq`` order and gap-free across reconnects that resume from the last ``seq``,
except across pruned events: a subscriber resuming below the pruned range, or
overtaken by pruning, first receives a ``Truncated`` marker and then continues
after the gap.
"""

from collections.abc import AsyncGenerator

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from weaver.db.conn import AsyncConn
from weaver.events.outbox import CHANNEL, Event, Truncated


class EventFeed:
    def __init__(self, url: str, *, batch_size: int = 500) -> None:
        self.url = url
        self.batch_size = batch_size

    async def follow(
        self, after_seq: int | None, *, idle_timeout: float
    ) -> AsyncGenerator[Event | Truncated | None]:
        """Yield events after ``after_seq`` (None: only new ones), forever.

        Yields ``Truncated`` before the first event after a pruned gap, and
        ``None`` whenever ``idle_timeout`` seconds pass without a
        notification, so callers can send keep-alives or check for disconnects.
        Closing the iterator closes the connection.
        """
        conn: AsyncConn = await psycopg.AsyncConnection.connect(
            self.url, autocommit=True, row_factory=dict_row
        )
        # Closed without first awaiting a rollback: a cancelled subscriber (a
        # dropped client) must still release its connection at once.
        try:
            await conn.execute(sql.SQL("LISTEN {}").format(sql.Identifier(CHANNEL)))
            last = await self._head(conn) if after_seq is None else after_seq
            pruned = await self._pruned_through(conn)
            if last < pruned:
                yield Truncated(last, pruned)
                last = pruned
            while True:
                while True:
                    events = await self._read(conn, last)
                    for event in events:
                        if event.seq != last + 1:
                            # Pruned while this subscriber was behind.
                            yield Truncated(last, event.seq - 1)
                        yield event
                        last = event.seq
                    if len(events) < self.batch_size:
                        break
                woke = False
                async for _ in conn.notifies(timeout=idle_timeout, stop_after=1):
                    woke = True
                if not woke:
                    yield None
        finally:
            await conn.close()

    async def _head(self, conn: AsyncConn) -> int:
        cursor = await conn.execute("SELECT last_seq FROM outbox_sequence")
        row = await cursor.fetchone()
        assert row is not None
        return int(row["last_seq"])

    async def _pruned_through(self, conn: AsyncConn) -> int:
        cursor = await conn.execute("SELECT pruned_through FROM outbox_sequence")
        row = await cursor.fetchone()
        assert row is not None
        return int(row["pruned_through"])

    async def _read(self, conn: AsyncConn, after_seq: int) -> list[Event]:
        cursor = await conn.execute(
            "SELECT seq, topic, subject_id, payload, created_at FROM outbox_event"
            " WHERE seq > %s ORDER BY seq LIMIT %s",
            (after_seq, self.batch_size),
        )
        return [Event(**row) for row in await cursor.fetchall()]
