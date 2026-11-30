"""Base for domain stores ported from per-file SQLite (ADR-054 stage 2).

A store is constructed from a ``Database`` (each public call is its own
transaction, like the SQLite stores were) or from an open connection, in which
case every call joins that connection's transaction as a savepoint. The second
form lets a Unit of Work include store writes::

    with database.uow() as uow:
        ActionOutbox(uow.conn, clock=uow.clock).finish(...)

``_write`` takes the store's transaction-scoped advisory lock first. It stands
in for SQLite's ``BEGIN IMMEDIATE``: writers of one store are serialized, so
read-then-write sequences and commit-ordered counters behave as they did on a
single SQLite file. Readers never take it.
"""

from collections.abc import Iterator
from contextlib import contextmanager

from weaver.db import locks
from weaver.db.clock import Clock, system_clock
from weaver.db.conn import Conn
from weaver.db.database import Database


class Store:
    #: Advisory lock name; one per former SQLite file.
    lock_name: str = ""

    def __init__(self, source: Database | Conn, *, clock: Clock | None = None) -> None:
        self._source = source
        default = source.clock if isinstance(source, Database) else system_clock
        self.clock: Clock = clock or default

    @contextmanager
    def _tx(self) -> Iterator[Conn]:
        """One transaction (or savepoint when bound to a connection)."""
        if isinstance(self._source, Database):
            with self._source.uow() as uow:
                yield uow.conn
        else:
            with self._source.transaction():
                yield self._source

    @contextmanager
    def _write(self) -> Iterator[Conn]:
        """A transaction holding this store's write lock until it ends."""
        with self._tx() as conn:
            lock(conn, self.lock_name)
            yield conn

    @contextmanager
    def _read(self) -> Iterator[Conn]:
        """A connection for reads: autocommit from the pool, or the bound one."""
        if isinstance(self._source, Database):
            with self._source.connection() as conn:
                yield conn
        else:
            yield self._source


def lock(conn: Conn, name: str) -> None:
    """Take the named store lock for the rest of the current transaction."""
    if not name:
        raise ValueError("store lock name is empty")
    conn.execute(
        "SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
        (locks.STORE_NAMESPACE, name),
    )
