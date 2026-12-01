"""Base for domain stores ported from per-file SQLite (ADR-054 stage 2).

A store is constructed from a ``Database`` (each public call is its own
transaction, like the SQLite stores were) or from an open ``UnitOfWork``, in
which case every call joins that transaction as a savepoint and uses the Unit
of Work's clock::

    with database.uow() as uow:
        ActionOutbox(uow).finish(...)

``_write`` takes the store's transaction-scoped advisory lock first. It stands
in for SQLite's ``BEGIN IMMEDIATE``: writers of one store are serialized, so
read-then-write sequences and commit-ordered counters behave as they did on a
single SQLite file. Inside a Unit of Work the lock is held until it ends.
A Unit of Work that writes several stores takes all their locks first with
``uow.lock_stores(...)`` (name order); a store's own ``_write`` then takes its
lock again, which is harmless. Readers never take it; ``_snapshot`` gives
several reads one point in time.
A writer waits at most the source's ``lock_timeout`` (30 s by default, like
SQLite's busy timeout) and then raises ``StoreBusy``; the transaction rolls
back and its pooled connection is returned.
"""

import math
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from weaver.db.clock import Clock
from weaver.db.conn import Conn
from weaver.db.database import Database, UnitOfWork
from weaver.db.locks import StoreBusy, lock

__all__ = ["Store", "StoreBusy", "lock", "storable"]


class Store:
    #: Advisory lock name; one per former SQLite file.
    lock_name: str = ""

    def __init__(self, source: Database | UnitOfWork) -> None:
        self._source = source
        self.clock: Clock = source.clock

    @contextmanager
    def _tx(self) -> Iterator[Conn]:
        """One transaction (or a savepoint inside the Unit of Work)."""
        with self._unit() as (_uow, conn):
            yield conn

    @contextmanager
    def _unit(self) -> Iterator[tuple[UnitOfWork, Conn]]:
        if isinstance(self._source, Database):
            with self._source.uow() as uow:
                yield uow, uow.conn
        else:
            conn = self._source.conn
            with conn.transaction():
                yield self._source, conn

    @contextmanager
    def _write(self) -> Iterator[Conn]:
        """A transaction holding this store's write lock until it ends; the
        unit records the write (its ``Database.on_write`` hooks then run)."""
        with self._unit() as (uow, conn):
            lock(conn, self.lock_name, timeout=self._source.lock_timeout)
            uow.mark_written(self.lock_name)
            yield conn

    @contextmanager
    def _read(self) -> Iterator[Conn]:
        """A connection for single-statement reads (autocommit or the UoW's)."""
        if isinstance(self._source, Database):
            with self._source.connection() as conn:
                yield conn
        else:
            yield self._source.conn

    @contextmanager
    def _snapshot(self) -> Iterator[Conn]:
        """Several reads that must see one point in time.

        From a ``Database`` this is a read-only REPEATABLE READ transaction;
        inside a Unit of Work the caller's transaction decides.
        """
        if isinstance(self._source, Database):
            with self._source.connection() as conn, conn.transaction():
                conn.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                )
                yield conn
        else:
            yield self._source.conn


def storable(value: Any) -> Any:
    """External text/JSON made storable: PostgreSQL ``text`` and ``jsonb`` reject
    NUL and ``jsonb`` rejects non-finite numbers, so keep a marked value instead
    of failing the write (NUL -> U+FFFD, NaN/Infinity -> their repr)."""
    if isinstance(value, str):
        return value.replace("\x00", "\ufffd")
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    if isinstance(value, dict):
        return {storable(key): storable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [storable(item) for item in value]
    return value
