"""Connection pool and Unit of Work.

A Unit of Work is one PostgreSQL transaction on one pooled connection. Domain
stores, job registration and outbox events written inside it commit together or
not at all::

    with database.uow() as uow:
        SomeStore(uow.conn).save(...)
        uow.jobs.enqueue("wiki.compile", lane="wiki", dedupe_key="wiki")
        uow.publish("review.approved", subject_id=review_id, payload={...})

Stores take ``uow.conn`` (rows are dicts) and must not commit or roll back
themselves. Events are written when the block finishes without an exception,
just before COMMIT, so the outbox order lock is held as briefly as possible;
their ``NOTIFY`` is delivered by PostgreSQL only if the transaction commits.
"""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from types import TracebackType
from typing import Self

import psycopg
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

from weaver.db.clock import Clock, system_clock
from weaver.db.conn import Conn
from weaver.events.outbox import NewEvent, append_events
from weaver.jobs.queue import JobQueue

__all__ = ["Conn", "Database", "UnitOfWork"]

# Like SQLite's busy timeout: a writer waits this long for a store lock, then
# gives up (StoreBusy) instead of holding a pooled connection indefinitely.
LOCK_TIMEOUT_SECONDS = 30.0


class UnitOfWork:
    """Handle for the open transaction; valid only inside ``Database.uow()``."""

    def __init__(
        self, conn: Conn, clock: Clock, *, lock_timeout: float = LOCK_TIMEOUT_SECONDS
    ) -> None:
        self.conn = conn
        self.clock = clock
        self.lock_timeout = lock_timeout
        self.jobs = JobQueue(conn, clock)
        self._events: list[NewEvent] = []

    def publish(
        self,
        topic: str,
        subject_id: str | None = None,
        payload: Mapping[str, object] | None = None,
    ) -> None:
        """Queue an outbox event that becomes visible only if this work commits."""
        self._events.append(NewEvent(topic, subject_id, dict(payload or {})))

    def _flush(self) -> None:
        if self._events:
            append_events(self.conn, self._events, self.clock())
            self._events.clear()


class Database:
    """Pooled connections to one Weaver database (autocommit outside a UoW)."""

    def __init__(
        self,
        url: str,
        *,
        clock: Clock = system_clock,
        min_size: int = 1,
        max_size: int = 4,
        timeout: float = 10.0,
        lock_timeout: float = LOCK_TIMEOUT_SECONDS,
    ) -> None:
        self.url = url
        self.clock = clock
        #: Seconds a store write waits for its store lock (see weaver.db.store).
        self.lock_timeout = lock_timeout
        self.pool: ConnectionPool[Conn] = ConnectionPool(
            url,
            min_size=min_size,
            max_size=max_size,
            timeout=timeout,
            open=False,
            connection_class=psycopg.Connection[DictRow],
            kwargs={"autocommit": True, "row_factory": dict_row},
            check=ConnectionPool.check_connection,
            name="weaver",
        )
        # Fail at startup, not at the first request, when the server is absent.
        try:
            self.pool.open(wait=True, timeout=timeout)
        except BaseException:
            self.pool.close()
            raise

    def close(self) -> None:
        self.pool.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    @contextmanager
    def connection(self) -> Iterator[Conn]:
        """An autocommit connection for reads that need no transaction."""
        with self.pool.connection() as conn:
            yield conn

    @contextmanager
    def uow(self) -> Iterator[UnitOfWork]:
        """Commit on normal exit; roll back everything on any exception."""
        with self.pool.connection() as conn, conn.transaction():
            work = UnitOfWork(conn, self.clock, lock_timeout=self.lock_timeout)
            yield work
            work._flush()
