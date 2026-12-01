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

A Unit of Work that writes several stores takes their store locks first, all at
once and in name order, with ``uow.lock_stores(...)``; two units asking for
overlapping stores in different orders then cannot deadlock.

Two hooks let work follow a commit without being part of it:

- ``uow.after_commit(callback)`` runs ``callback`` once the transaction has
  committed and its connection is back in the pool (for a file that must only
  exist when the rows that describe it do). A callback that raises is logged;
  it cannot undo the commit, so whatever it writes must be repairable later.
- ``Database.on_write(store, hook)``: a store write (``Store._write``) marks
  the unit as having written that store; just before COMMIT each hook of a
  written store runs once with the unit (for example to register the jobs
  that follow every Fabric change, whichever request or job made it).

Everything inside a Unit of Work uses its connection. Opening another Unit of
Work of the same ``Database`` on the same thread (``database.uow()``, or a store
built from the ``Database`` writing) takes a second pooled connection while the
first waits: with a small pool and a few threads doing it at once, every
connection ends up waiting for another. ``NESTED_UOW_POLICY`` makes that
mistake visible: ``raise`` (tests) fails at once with ``NestedUnitOfWork``,
``warn`` logs it once per calling line, ``off`` (the default) allows it.
``allow_nested_uow()`` marks a known path that still does it. Tests set
``raise``; the server processes raise ``off`` to ``warn``
(``warn_nested_units``).

``NESTED_READ_POLICY`` does the same for ``database.connection()`` (an
autocommit read, e.g. ``Store(database)._read()``) on a thread inside a unit:
it also takes a second pooled connection, and it cannot see the unit's
uncommitted writes. The guards only see the thread and the ``Database``
instance they belong to: a unit opened on another thread, or through another
``Database`` object on the same server, is not caught.
"""

import logging
import sys
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from types import TracebackType
from typing import Literal, Self

import psycopg
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

from weaver.db.clock import Clock, system_clock
from weaver.db.conn import Conn
from weaver.db.locks import lock
from weaver.events.outbox import NewEvent, append_events
from weaver.jobs.queue import JobQueue

__all__ = [
    "Conn",
    "Database",
    "NestedUnitOfWork",
    "UnitOfWork",
    "allow_nested_uow",
]

logger = logging.getLogger(__name__)

NestedPolicy = Literal["off", "warn", "raise"]
#: What opening a second Unit of Work of one Database on one thread does.
NESTED_UOW_POLICY: NestedPolicy = "off"
#: What an autocommit ``connection()`` of that Database inside a unit does.
NESTED_READ_POLICY: NestedPolicy = "off"


class _Depth(threading.local):
    depth = 0


_allowed = _Depth()


_warned_sites: set[tuple[str, int]] = set()
_warned_lock = threading.Lock()
_GUARD_FILES = ("weaver/db/database.py", "weaver/db/store.py", "contextlib.py")


def warn_nested_units() -> None:
    """Server processes: log nested units instead of allowing them silently.

    Only ``off`` is raised to ``warn``; a stricter setting (tests) is kept.
    Not ``raise``: a path no test reached yet would then fail a real phone or
    worker request instead of leaving a log line to fix it from.
    """
    global NESTED_UOW_POLICY, NESTED_READ_POLICY
    if NESTED_UOW_POLICY == "off":
        NESTED_UOW_POLICY = "warn"
    if NESTED_READ_POLICY == "off":
        NESTED_READ_POLICY = "warn"


def _call_site() -> tuple[str, int]:
    """The first frame outside the pool/store plumbing (file and line only)."""
    frame = sys._getframe(2)
    while frame is not None and frame.f_code.co_filename.replace("\\", "/").endswith(
        _GUARD_FILES
    ):
        frame = frame.f_back  # type: ignore[assignment]
    if frame is None:
        return ("?", 0)
    return (frame.f_code.co_filename, frame.f_lineno)


class NestedUnitOfWork(RuntimeError):
    """A Unit of Work was opened on a thread already inside one (same Database)."""


@contextmanager
def allow_nested_uow() -> Iterator[None]:
    """Let this thread open nested Units of Work (a known, tracked exception)."""
    previous = _allowed.depth
    _allowed.depth = previous + 1
    try:
        yield
    finally:
        _allowed.depth = previous


# Like SQLite's busy timeout: a writer waits this long for a store lock, then
# gives up (StoreBusy) instead of holding a pooled connection indefinitely.
LOCK_TIMEOUT_SECONDS = 30.0


#: Runs with the unit, before COMMIT, when the unit wrote the hook's store.
WriteHook = Callable[["UnitOfWork"], None]

logger_after = logging.getLogger("weaver.db.after_commit")


class UnitOfWork:
    """Handle for the open transaction; valid only inside ``Database.uow()``."""

    def __init__(
        self,
        conn: Conn,
        clock: Clock,
        *,
        lock_timeout: float = LOCK_TIMEOUT_SECONDS,
        write_hooks: Mapping[str, list[WriteHook]] | None = None,
    ) -> None:
        self.conn = conn
        self.clock = clock
        self.lock_timeout = lock_timeout
        self.jobs = JobQueue(conn, clock)
        self._events: list[NewEvent] = []
        self._after: list[Callable[[], object]] = []
        self._written: set[str] = set()
        self._write_hooks = write_hooks or {}

    def after_commit(self, callback: Callable[[], object]) -> None:
        """Run ``callback`` after this unit commits (never if it rolls back)."""
        self._after.append(callback)

    def mark_written(self, store: str) -> None:
        """Record that this unit wrote ``store`` (``Store._write`` does it)."""
        self._written.add(store)

    @property
    def written(self) -> frozenset[str]:
        return frozenset(self._written)

    def _before_commit(self) -> None:
        done: set[str] = set()
        # A hook may write another store whose hooks then run too (once each).
        while pending := sorted(self._written - done):
            for store in pending:
                done.add(store)
                for hook in self._write_hooks.get(store, ()):
                    hook(self)

    def _run_after_commit(self) -> None:
        for callback in self._after:
            try:
                callback()
            except Exception as error:
                logger_after.error("after-commit step failed: %s", type(error).__name__)

    def publish(
        self,
        topic: str,
        subject_id: str | None = None,
        payload: Mapping[str, object] | None = None,
    ) -> None:
        """Queue an outbox event that becomes visible only if this work commits."""
        self._events.append(NewEvent(topic, subject_id, dict(payload or {})))

    @contextmanager
    def savepoint(self) -> Iterator[None]:
        """A nested transaction: if it raises, its writes are rolled back and
        the events it published are dropped too (the rest of the unit goes on
        once the caller handles the error)."""
        mark = len(self._events)
        try:
            with self.conn.transaction():
                yield
        except BaseException:
            del self._events[mark:]
            raise

    def lock_stores(self, *names: str) -> None:
        """Take these store locks for the rest of this unit, in name order.

        Call it before the unit's first store write. Each lock waits at most
        ``lock_timeout`` and then raises ``StoreBusy`` (the unit rolls back).
        Asking again for a lock this unit holds is harmless, and so is a store
        of this unit taking its own lock again when it writes.
        """
        for name in sorted(set(names)):
            lock(self.conn, name, timeout=self.lock_timeout)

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
        idle_in_transaction_timeout: float | None = None,
        nested_uow: NestedPolicy | None = None,
        nested_read: NestedPolicy | None = None,
    ) -> None:
        """``max_size`` bounds the pool (each concurrently working thread needs
        one connection). ``idle_in_transaction_timeout`` (seconds; 0 disables
        it) makes the server end a session whose transaction sits idle that
        long; None keeps the server's setting. ``nested_uow`` overrides
        ``NESTED_UOW_POLICY`` and ``nested_read`` ``NESTED_READ_POLICY`` for
        this database."""
        self.url = url
        self.clock = clock
        #: Seconds a store write waits for its store lock (see weaver.db.store).
        self.lock_timeout = lock_timeout
        self.nested_uow = nested_uow
        self.nested_read = nested_read
        self._open_units = _Depth()
        self._write_hooks: dict[str, list[WriteHook]] = {}
        configure = None
        if idle_in_transaction_timeout is not None:
            if idle_in_transaction_timeout < 0:
                raise ValueError("idle_in_transaction_timeout: expected >= 0")
            setting = f"{round(idle_in_transaction_timeout * 1000)}ms"

            def configure(conn: Conn) -> None:
                conn.execute(
                    "SELECT set_config('idle_in_transaction_session_timeout',"
                    " %s, false)",
                    (setting,),
                )

        self.pool: ConnectionPool[Conn] = ConnectionPool(
            url,
            min_size=min_size,
            max_size=max_size,
            timeout=timeout,
            open=False,
            connection_class=psycopg.Connection[DictRow],
            kwargs={"autocommit": True, "row_factory": dict_row},
            configure=configure,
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

    def on_write(self, store: str, hook: WriteHook) -> None:
        """Run ``hook`` in every unit of this database that writes ``store``."""
        hooks = self._write_hooks.setdefault(store, [])
        if hook not in hooks:
            hooks.append(hook)

    def in_unit_of_work(self) -> bool:
        """Whether this thread has a Unit of Work of this Database open."""
        return bool(self._open_units.depth)

    @contextmanager
    def connection(self) -> Iterator[Conn]:
        """An autocommit connection for reads that need no transaction."""
        if self._open_units.depth:
            self._nested(read=True)
        with self.pool.connection() as conn:
            yield conn

    @contextmanager
    def uow(self) -> Iterator[UnitOfWork]:
        """Commit on normal exit; roll back everything on any exception."""
        depth = self._open_units.depth
        if depth:
            self._nested()
        with self.pool.connection() as conn, conn.transaction():
            work = UnitOfWork(
                conn,
                self.clock,
                lock_timeout=self.lock_timeout,
                write_hooks=self._write_hooks,
            )
            self._open_units.depth = depth + 1
            try:
                yield work
                work._before_commit()
            finally:
                self._open_units.depth = depth
            work._flush()
        work._run_after_commit()

    def _nested(self, *, read: bool = False) -> None:
        if read:
            policy = self.nested_read or NESTED_READ_POLICY
        else:
            policy = self.nested_uow or NESTED_UOW_POLICY
        if policy == "off" or _allowed.depth:
            return
        what = "Autocommit read" if read else "Unit of Work"
        message = (
            f"{what} opened inside a Unit of Work on the same thread; "
            "use the open unit's connection"
        )
        if policy == "raise":
            raise NestedUnitOfWork(message)
        site = _call_site()
        with _warned_lock:
            if site in _warned_sites:
                return
            _warned_sites.add(site)
        # The code location only; never a value of the request.
        logger.warning("%s (at %s:%d)", message, *site)
