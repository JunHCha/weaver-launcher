"""Worker runner: claim, run the handler outside any transaction, commit results.

A handler receives the claimed ``Job`` and does the slow part (LLM, files)
without holding a transaction. It returns an optional ``commit`` callback that
the runner applies in one Unit of Work together with completing the job, so
results, follow-up jobs and events are stored atomically::

    def interpret(job: Job) -> Commit:
        result = call_model(job.payload)          # no transaction open
        def commit(uow: UnitOfWork) -> None:
            SpinnerStore(uow).save(result)
            uow.jobs.enqueue("summarize", lane="llm", source_id=job.source_id)
            uow.publish("source.interpreted", subject_id=job.source_id)
        return commit

What a handler (or its commit callback, whose writes are rolled back first)
may raise:

- ``Defer(run_after)``: run again at ``run_after``; no attempt is spent.
- ``HoldJob(detail, reason=...)``: park the job until resumed; no attempt is
  spent. ``LlmGateClosed`` is the ``gate`` hold, released when the gate
  reopens (or requeued at once if it already reopened); ``policy`` and
  ``manual`` holds stay until resumed explicitly.
- ``PermanentJobError``: fail now without retry.
- anything else: retried with backoff up to ``max_attempts``.

When a job is about to end ``failed`` (attempts used up, a permanent error, or
its last attempt lost its heartbeat), the kind's ``on_exhausted`` callback runs
in the same Unit of Work that records the failure. If the callback raises, the
failure is not recorded either; the job stays running until its heartbeat goes
stale and the next reclaim tries again.

``run`` gives every lane its own threads (``lanes``: ``llm`` 1, ``wiki`` 1,
``default`` 1 by default), so a long LLM job never delays ``default`` jobs.
Jobs of a lane not in ``lanes`` are never claimed by this worker. Each thread
needs a pooled connection while it claims or commits, and its running job's
heartbeat needs another: size the pool with ``pool_size``. On ``stop`` no new
job is claimed; running jobs get ``shutdown_grace`` seconds to finish, after
which ``run`` returns anyway and their heartbeats end with the process, so a
later start reclaims them. If a job was reclaimed while its handler ran,
completing it raises ``LostJob`` and the result is rolled back rather than
applied twice. ``owner`` (see ``WorkerLock``) is checked every poll; once it
reports the worker lock lost, the worker stops the same way and
``lost_ownership`` is set.
"""

import logging
import os
import signal
import socket
import threading
import time
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from types import FrameType

import psycopg

from weaver.db import locks
from weaver.db.database import Database, UnitOfWork
from weaver.jobs.queue import GATED_LANES, HoldReason, Job, JobQueue, LostJob

Commit = Callable[[UnitOfWork], None]
Handler = Callable[[Job], Commit | None]
#: Runs with the failed job in the Unit of Work that records its failure.
OnExhausted = Callable[[UnitOfWork, Job], None]

#: Concurrent jobs per lane in one worker. ``llm`` and ``wiki`` are also
#: limited to one running job across all workers by the queue itself.
LANES: Mapping[str, int] = {"llm": 1, "wiki": 1, "default": 1}

logger = logging.getLogger(__name__)


class HoldJob(Exception):
    """Park the job until it is resumed; ``reason`` decides what resumes it."""

    def __init__(self, detail: str, *, reason: HoldReason) -> None:
        super().__init__(detail)
        self.detail = detail
        self.reason: HoldReason = reason


class LlmGateClosed(HoldJob):
    """Park the job because the LLM gate is closed (requeued if it reopened)."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail, reason="gate")


class Defer(Exception):
    """Run the job again at ``run_after`` without spending an attempt."""

    def __init__(self, run_after: datetime, detail: str = "") -> None:
        super().__init__(detail or f"deferred until {run_after.isoformat()}")
        self.run_after = run_after
        self.detail = detail


class PermanentJobError(Exception):
    """Fail the job now; retrying cannot succeed."""


@dataclass(frozen=True)
class Registration:
    handler: Handler
    on_exhausted: OnExhausted | None = None


def default_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def pool_size(lanes: Mapping[str, int]) -> int:
    """Connections a worker needs: each job thread and its heartbeat, plus the
    supervising thread (reclaims) and one spare."""
    return 2 * sum(lanes.values()) + 2


class Worker:
    def __init__(
        self,
        database: Database,
        handlers: Mapping[str, Handler] | None = None,
        *,
        worker_id: str | None = None,
        lanes: Mapping[str, int] = LANES,
        gated_lanes: Collection[str] = GATED_LANES,
        poll_interval: float = 1.0,
        heartbeat_interval: float = 15.0,
        stale_after: timedelta = timedelta(minutes=2),
        shutdown_grace: float = 30.0,
        owner: Callable[[], bool] | None = None,
    ) -> None:
        if stale_after.total_seconds() <= heartbeat_interval:
            raise ValueError("stale_after must exceed heartbeat_interval")
        if not lanes or any(count < 1 for count in lanes.values()):
            raise ValueError("lanes: expected at least one lane, each >= 1")
        self.database = database
        self.registrations: dict[str, Registration] = {
            kind: Registration(handler) for kind, handler in (handlers or {}).items()
        }
        self.worker_id = worker_id or default_worker_id()
        self.lanes = dict(lanes)
        self.gated_lanes = tuple(gated_lanes)
        self.poll_interval = poll_interval
        self.heartbeat_interval = heartbeat_interval
        self.stale_after = stale_after
        self.shutdown_grace = shutdown_grace
        self.owner = owner
        self._stopping = threading.Event()
        self._lost_ownership = False

    def register(
        self, kind: str, handler: Handler, *, on_exhausted: OnExhausted | None = None
    ) -> None:
        if kind in self.registrations:
            raise ValueError(f"handler already registered: {kind}")
        self.registrations[kind] = Registration(handler, on_exhausted)

    def stop(self) -> None:
        """Claim nothing more; ``run`` returns once running jobs finished."""
        self._stopping.set()

    @property
    def stopping(self) -> bool:
        return self._stopping.is_set()

    @property
    def lost_ownership(self) -> bool:
        """True once ``owner`` reported the worker lock lost."""
        return self._lost_ownership

    def install_signal_handlers(self) -> None:
        """SIGTERM/SIGINT request a graceful stop (main thread only)."""
        install_stop_signals(self.stop, f"worker {self.worker_id}")

    def run(self) -> None:
        """Run every lane until ``stop``; a failing database only pauses it."""
        threads = [
            threading.Thread(
                target=self._lane_loop,
                args=(lane,),
                name=f"weaver-lane-{lane}-{slot}",
                daemon=True,
            )
            for lane, count in sorted(self.lanes.items())
            for slot in range(count)
        ]
        for thread in threads:
            thread.start()
        try:
            while not self._stopping.is_set():
                self._check_owner()
                if self._stopping.is_set():
                    break
                try:
                    self.reclaim()
                except Exception as error:
                    logger.warning("worker reclaim failed: %s", type(error).__name__)
                self._stopping.wait(self.poll_interval)
        finally:
            self._stopping.set()
            deadline = time.monotonic() + self.shutdown_grace
            for thread in threads:
                thread.join(max(0.0, deadline - time.monotonic()))
            running = [thread.name for thread in threads if thread.is_alive()]
            if running:
                logger.warning(
                    "worker stopped with jobs still running in %s; they are "
                    "reclaimed after their heartbeat goes stale",
                    running,
                )

    def run_once(self, lane: str | None = None) -> Job | None:
        """Reclaim stale jobs, then run at most one ready job (of ``lane``, or of
        any configured lane) in this thread; None when idle."""
        self.reclaim()
        return self._step(self.lanes if lane is None else [lane])

    def reclaim(self) -> list[int]:
        """Requeue (or fail) jobs whose heartbeat went stale."""
        with self.database.uow() as uow:
            reclaimed = self._queue(uow).reclaim_stale(
                self.stale_after, on_failed=lambda job: self._exhausted(uow, job)
            )
        if reclaimed:
            logger.warning("reclaimed jobs with lost heartbeat: %s", reclaimed)
        return reclaimed

    def _lane_loop(self, lane: str) -> None:
        while not self._stopping.is_set():
            try:
                job = self._step([lane], stoppable=True)
            except Exception as error:
                logger.warning("worker lane %s failed: %s", lane, type(error).__name__)
                job = None
            if job is None:
                self._stopping.wait(self.poll_interval)

    def _step(self, lanes: Collection[str], *, stoppable: bool = False) -> Job | None:
        if not self.registrations:
            return None
        with self.database.uow() as uow:
            if stoppable and self._stopping.is_set():
                return None
            job = self._queue(uow).claim(
                self.worker_id, kinds=sorted(self.registrations), lanes=sorted(lanes)
            )
        if job is None:
            return None
        with self._heartbeat(job):
            self._execute(job)
        return job

    def _queue(self, uow: UnitOfWork) -> JobQueue:
        return JobQueue(uow.conn, uow.clock, gated_lanes=self.gated_lanes)

    def _check_owner(self) -> None:
        if self.owner is None:
            return
        try:
            owned = self.owner()
        except Exception as error:
            logger.error("worker lock check failed: %s", type(error).__name__)
            owned = False
        if not owned:
            logger.error("worker lock lost; claiming nothing more and stopping")
            self._lost_ownership = True
            self.stop()

    def _execute(self, job: Job) -> None:
        registration = self.registrations[job.kind]
        try:
            commit = registration.handler(job)
            with self.database.uow() as uow:
                if commit is not None:
                    commit(uow)
                self._queue(uow).complete(job.id, self.worker_id)
        except LostJob:
            logger.warning("job %d was reclaimed; result discarded", job.id)
        except Defer as deferred:
            self._settle(job, partial(self._defer, job, deferred))
        except HoldJob as hold:
            self._settle(job, partial(self._hold, job, hold))
        except PermanentJobError as error:
            self._fail(job, error, retry=False)
        except Exception as error:
            self._fail(job, error, retry=True)

    def _defer(self, job: Job, deferred: Defer, uow: UnitOfWork) -> None:
        self._queue(uow).defer(
            job.id, self.worker_id, deferred.run_after, deferred.detail
        )

    def _hold(self, job: Job, hold: HoldJob, uow: UnitOfWork) -> None:
        self._queue(uow).hold(
            job.id, self.worker_id, reason=hold.reason, detail=hold.detail
        )

    def _fail(self, job: Job, error: Exception, *, retry: bool) -> None:
        logger.warning("job %d (%s) failed: %s", job.id, job.kind, type(error).__name__)
        message = f"{type(error).__name__}: {error}"

        def record(uow: UnitOfWork) -> None:
            failed = self._queue(uow).fail(job.id, self.worker_id, message, retry=retry)
            if failed.state == "failed":
                self._exhausted(uow, failed)

        self._settle(job, record)

    def _exhausted(self, uow: UnitOfWork, job: Job) -> None:
        registration = self.registrations.get(job.kind)
        if registration is not None and registration.on_exhausted is not None:
            registration.on_exhausted(uow, job)

    def _settle(self, job: Job, action: Callable[[UnitOfWork], object]) -> None:
        try:
            with self.database.uow() as uow:
                action(uow)
        except LostJob:
            logger.warning("job %d was reclaimed before it settled", job.id)
        except Exception as error:
            # The job stays running under this worker until its heartbeat
            # goes stale; the reclaim then settles it again.
            logger.warning(
                "job %d could not be settled: %s", job.id, type(error).__name__
            )

    @contextmanager
    def _heartbeat(self, job: Job) -> Iterator[None]:
        done = threading.Event()

        def beat() -> None:
            while not done.wait(self.heartbeat_interval):
                try:
                    with self.database.uow() as uow:
                        alive = uow.jobs.heartbeat(job.id, self.worker_id)
                except Exception as error:
                    logger.warning("heartbeat failed: %s", type(error).__name__)
                    continue
                if not alive:
                    logger.warning("job %d no longer owned; heartbeat stops", job.id)
                    return

        thread = threading.Thread(
            target=beat, name=f"weaver-heartbeat-{job.id}", daemon=True
        )
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()


def install_stop_signals(stop: Callable[[], None], name: str) -> None:
    """SIGTERM/SIGINT call ``stop`` (main thread only)."""

    def handle(signum: int, frame: FrameType | None) -> None:
        logger.info("%s stopping on signal %d", name, signum)
        stop()

    signal.signal(signal.SIGTERM, handle)
    signal.signal(signal.SIGINT, handle)


class WorkerAlreadyRunning(RuntimeError):
    """Another worker holds this database's worker lock."""


class WorkerLock:
    """Session-level advisory lock: at most one worker per database.

    The lock lives as long as its own connection (outside the pool). If that
    connection breaks, the server releases the lock; ``held`` then reports
    False and the worker must stop before another one takes over.
    """

    def __init__(self, url: str, *, connect_timeout: int = 10) -> None:
        self.url = url
        self.connect_timeout = connect_timeout
        self._conn: psycopg.Connection[tuple[object, ...]] | None = None

    def acquire(self) -> None:
        """Take the lock or raise ``WorkerAlreadyRunning``."""
        conn = psycopg.connect(
            self.url, autocommit=True, connect_timeout=self.connect_timeout
        )
        try:
            row = conn.execute(
                "SELECT pg_try_advisory_lock(%s, %s)", (locks.NAMESPACE, locks.WORKER)
            ).fetchone()
        except BaseException:
            conn.close()
            raise
        if row is None or not row[0]:
            conn.close()
            raise WorkerAlreadyRunning("another worker is running on this database")
        self._conn = conn

    def held(self) -> bool:
        """Whether this session still holds the lock (False once it broke)."""
        conn = self._conn
        if conn is None or conn.closed:
            return False
        try:
            row = conn.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory'"
                " AND pid = pg_backend_pid() AND granted AND objsubid = 2"
                " AND classid = %s::bigint::oid AND objid = %s::bigint::oid)",
                (locks.NAMESPACE, locks.WORKER),
            ).fetchone()
        except psycopg.Error:
            return False
        return row is not None and bool(row[0])

    def release(self) -> None:
        if self._conn is not None:
            self._conn.close()  # ending the session releases the lock
            self._conn = None

    def __enter__(self) -> "WorkerLock":
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()
