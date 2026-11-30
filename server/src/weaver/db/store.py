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
Readers never take it; ``_snapshot`` gives several reads one point in time.
A writer waits at most the source's ``lock_timeout`` (30 s by default, like
SQLite's busy timeout) and then raises ``StoreBusy``; the transaction rolls
back and its pooled connection is returned.
"""

import math
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg

from weaver.db import locks
from weaver.db.clock import Clock
from weaver.db.conn import Conn
from weaver.db.database import Database, UnitOfWork


class StoreBusy(psycopg.errors.LockNotAvailable):
    """A store lock was not granted within the lock timeout (retry later).

    A ``psycopg.OperationalError``: callers that treat an unavailable
    database as temporary (web 503, loop retries) handle it the same way.
    """


class Store:
    #: Advisory lock name; one per former SQLite file.
    lock_name: str = ""

    def __init__(self, source: Database | UnitOfWork) -> None:
        self._source = source
        self.clock: Clock = source.clock

    @contextmanager
    def _tx(self) -> Iterator[Conn]:
        """One transaction (or a savepoint inside the Unit of Work)."""
        if isinstance(self._source, Database):
            with self._source.uow() as uow:
                yield uow.conn
        else:
            conn = self._source.conn
            with conn.transaction():
                yield conn

    @contextmanager
    def _write(self) -> Iterator[Conn]:
        """A transaction holding this store's write lock until it ends."""
        with self._tx() as conn:
            lock(conn, self.lock_name, timeout=self._source.lock_timeout)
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


def lock(conn: Conn, name: str, *, timeout: float | None = None) -> None:
    """Take the named store lock for the rest of the current transaction.

    With ``timeout`` (seconds), wait at most that long and raise ``StoreBusy``;
    the transaction's own ``lock_timeout`` is restored afterwards.
    """
    if not name:
        raise ValueError("store lock name is empty")
    previous = None
    if timeout is not None:
        row = conn.execute(
            "SELECT current_setting('lock_timeout') AS previous,"
            " set_config('lock_timeout', %s, true)",
            (f"{max(1, round(timeout * 1000))}ms",),
        ).fetchone()
        assert row is not None
        previous = str(row["previous"])
    try:
        conn.execute(
            "SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
            (locks.STORE_NAMESPACE, name),
        )
    except psycopg.errors.LockNotAvailable as error:
        raise StoreBusy(f"store lock busy: {name}") from error
    if previous is not None:
        conn.execute("SELECT set_config('lock_timeout', %s, true)", (previous,))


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
