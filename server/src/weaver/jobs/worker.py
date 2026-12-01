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

- ``Defer(run_after)``: run again at ``run_after``, but never sooner than
  ``min_defer`` from now; no attempt is spent. After ``max_defers`` deferrals in
  a row the job counts as failed once (the counter restarts on a failure).
- ``HoldJob(detail, reason=...)``: park the job until resumed; no attempt is
  spent. ``LlmGateClosed`` is the ``gate`` hold, released when the gate
  reopens (or requeued at once if it already reopened); ``policy`` and
  ``manual`` holds stay until resumed explicitly.
- ``RetryAt(run_after)``: a failed attempt (it is spent) that runs again at
  ``run_after`` instead of after the queue's own backoff; once the attempts
  are used up it fails like any other error.
- ``PermanentJobError``: fail now without retry.
- anything else (any ``BaseException`` from the handler, such as a stray
  ``CancelledError``): retried with backoff up to ``max_attempts``. A
  ``KeyboardInterrupt`` or ``SystemExit`` also stops the worker.

When a job is about to end ``failed`` (attempts used up, a permanent error, or
its last attempt lost its heartbeat), the kind's ``on_exhausted`` callback runs
in the same Unit of Work that records the failure, before the job row is
touched (store locks first, then the job row, as in a normal commit). If the
callback raises, nothing of it is kept: the job is parked as an ``exhaust``
hold, which occupies no lane, and the callback is retried with growing backoff
(``exhaust_backoff``). After ``max_exhaust_failures`` failed runs the job is
failed without it, marked ``exhaustion_unhandled`` (see
``JobQueue.unhandled_exhaustions``), logged as an error and announced with a
``job.exhaustion_unhandled`` event. A job whose last attempt lost its
heartbeat goes the same way: the reclaim parks it and the callback runs next.

``run`` gives every lane its own threads (``lanes``: ``llm`` 1, ``wiki`` 1,
``default`` 1 by default), so a long LLM job never delays ``default`` jobs.
Jobs of a lane not in ``lanes`` are never claimed by this worker. Each thread
needs a pooled connection while it claims or commits, and its running job's
heartbeat needs another: size the pool with ``pool_size``. On ``stop`` no new
job is claimed; running jobs get ``shutdown_grace`` seconds to finish, after
which ``run`` returns anyway and their heartbeats end with the process, so a
later start reclaims them. If a job was reclaimed while its handler ran,
completing it raises ``LostJob`` and the result is rolled back rather than
applied twice. A job that adopted others (``JobQueue.adopt``) and does not
complete (it fails, is deferred or held, or its commit raises) hands them back
to the queue before it is settled. ``owner`` (see ``WorkerLock``) is checked every poll and by each
lane before it claims; once it reports the worker lock lost, the worker stops
the same way and ``lost_ownership`` is set. A lane thread that dies (an error
outside any job) stops the worker too, with ``lane_failed`` set, so its
supervisor restarts the process instead of leaving a lane silently idle.
Threads given to ``supervise`` (the worker process's ``LegacyTick``) are
watched the same way. ``watchers`` (conditions such as the closed LLM gate's
due probe: the same functions the scheduler runs) also run on the
supervising loop every ``watch_interval`` seconds; their jobs are
deduplicated, so running them in both processes registers nothing twice.
"""

import logging
import os
import signal
import socket
import threading
import time
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from types import FrameType

import psycopg

from weaver.db import locks
from weaver.db.database import Database, UnitOfWork
from weaver.jobs.queue import GATED_LANES, HoldReason, Job, JobQueue, LostJob
from weaver.tracking.llm import call_context

Commit = Callable[[UnitOfWork], None]
Handler = Callable[[Job], Commit | None]
#: Runs with the failed job in the Unit of Work that records its failure.
OnExhausted = Callable[[UnitOfWork, Job], None]

#: Concurrent jobs per lane in one worker. ``llm`` and ``wiki`` are also
#: limited to one running job across all workers by the queue itself.
LANES: Mapping[str, int] = {"llm": 1, "wiki": 1, "default": 1}
#: Exhaustion callbacks that fail this often leave the job failed without them.
MAX_EXHAUST_FAILURES = 3
#: Deferrals in a row before a job counts as failed once.
MAX_DEFERS = 1000
EXHAUSTION_UNHANDLED = "job.exhaustion_unhandled"
#: How often the supervising loop runs ``watchers`` (the scheduler's
#: conditions, so a dead scheduler cannot leave the LLM gate closed forever).
WATCH_SECONDS = 30.0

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


class RetryAt(Exception):
    """This attempt failed; run again at ``run_after`` (spends the attempt)."""

    def __init__(self, run_after: datetime, detail: str) -> None:
        super().__init__(detail)
        self.run_after = run_after
        self.detail = detail


class PermanentJobError(Exception):
    """Fail the job now; retrying cannot succeed."""


class _TooManyDefers(Exception):
    def __init__(self, defers: int) -> None:
        super().__init__(f"deferred {defers} times in a row")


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
        min_defer: timedelta | None = None,
        max_defers: int = MAX_DEFERS,
        max_exhaust_failures: int = MAX_EXHAUST_FAILURES,
        exhaust_backoff: timedelta = timedelta(seconds=30),
        watchers: Sequence[Callable[[UnitOfWork], list[int]]] = (),
        watch_interval: float = WATCH_SECONDS,
    ) -> None:
        if stale_after.total_seconds() <= heartbeat_interval:
            raise ValueError("stale_after must exceed heartbeat_interval")
        if min_defer is None:
            min_defer = timedelta(seconds=max(poll_interval, 1.0))
        if min_defer.total_seconds() < poll_interval:
            raise ValueError("min_defer must be at least poll_interval")
        if max_defers < 1 or max_exhaust_failures < 1:
            raise ValueError("max_defers and max_exhaust_failures must be >= 1")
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
        self.min_defer = min_defer
        self.max_defers = max_defers
        self.max_exhaust_failures = max_exhaust_failures
        self.exhaust_backoff = exhaust_backoff
        self.watchers = list(watchers)
        self.watch_interval = watch_interval
        self._watched_at: float | None = None
        self._companions: list[threading.Thread] = []
        self._stopping = threading.Event()
        self._lost_ownership = False
        self._lane_failed = False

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
    def stop_event(self) -> threading.Event:
        """Set once the worker stops claiming (for handlers that cancel work)."""
        return self._stopping

    @property
    def lost_ownership(self) -> bool:
        """True once ``owner`` reported the worker lock lost."""
        return self._lost_ownership

    @property
    def lane_failed(self) -> bool:
        """True once a lane thread died; the process should exit non-zero."""
        return self._lane_failed

    def supervise(self, thread: threading.Thread) -> None:
        """Watch another thread of this process like a lane: if it dies while
        the worker runs, the worker stops with ``lane_failed`` set."""
        self._companions.append(thread)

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
                self._check_lanes(threads + self._companions)
                if self._stopping.is_set():
                    break
                try:
                    self.reclaim()
                    self.settle_exhaustions()
                except Exception as error:
                    logger.warning("worker reclaim failed: %s", type(error).__name__)
                self._watch_if_due()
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
        self.settle_exhaustions()
        return self._step(self.lanes if lane is None else [lane])

    def reclaim(self) -> list[int]:
        """Requeue (or fail, or park for on_exhausted) stale jobs."""
        exhaust = [k for k, r in self.registrations.items() if r.on_exhausted]
        with self.database.uow() as uow:
            reclaimed = self._queue(uow).reclaim_stale(
                self.stale_after, exhaust_kinds=exhaust
            )
        if reclaimed:
            logger.warning("reclaimed jobs with lost heartbeat: %s", reclaimed)
        return reclaimed

    def watch(self) -> list[int]:
        """Run the watchers once (in one Unit of Work); the jobs they registered."""
        job_ids: list[int] = []
        with self.database.uow() as uow:
            for watcher in self.watchers:
                job_ids.extend(watcher(uow))
        return job_ids

    def _watch_if_due(self) -> None:
        if not self.watchers:
            return
        now = time.monotonic()
        if self._watched_at is not None and now - self._watched_at < (
            self.watch_interval
        ):
            return
        self._watched_at = now
        try:
            self.watch()
        except Exception as error:
            logger.warning("worker watcher failed: %s", type(error).__name__)

    def settle_exhaustions(self) -> None:
        """Retry the on_exhausted callbacks that are due (parked jobs)."""
        with self.database.uow() as uow:
            due = self._queue(uow).due_exhaustions(sorted(self.registrations))
        for job in due:
            self._run_exhausted(job, None, None, job.exhaust_failures)

    def _lane_loop(self, lane: str) -> None:
        try:
            while not self._stopping.is_set():
                try:
                    job = self._step([lane], stoppable=True)
                except Exception as error:
                    logger.warning(
                        "worker lane %s failed: %s", lane, type(error).__name__
                    )
                    job = None
                if job is None:
                    self._stopping.wait(self.poll_interval)
        except BaseException as error:
            # The thread ends here; the supervising loop notices and stops.
            logger.error("worker lane %s died: %s", lane, type(error).__name__)

    def _check_lanes(self, threads: list[threading.Thread]) -> None:
        dead = [thread.name for thread in threads if not thread.is_alive()]
        if dead and not self._stopping.is_set():
            logger.error("worker lane threads died: %s; stopping", dead)
            self._lane_failed = True
            self.stop()

    def _owned(self) -> bool:
        return not self._lost_ownership and not self._stopping.is_set()

    def _step(self, lanes: Collection[str], *, stoppable: bool = False) -> Job | None:
        if not self.registrations:
            return None
        with self.database.uow() as uow:
            if stoppable and not self._owned():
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
            try:
                # LLM calls made by the handler are recorded against this job.
                with call_context(job_id=job.id, source_id=job.source_id):
                    commit = registration.handler(job)
                with self.database.uow() as uow:
                    if commit is not None:
                        commit(uow)
                    self._queue(uow).complete(job.id, self.worker_id)
            except BaseException:
                # Jobs it adopted go back to the queue now, not when its
                # heartbeat goes stale (their rows only: the lock order holds).
                self._release_adopted(job)
                raise
        except LostJob:
            logger.warning("job %d was reclaimed; result discarded", job.id)
        except Defer as deferred:
            self._settle(job, partial(self._defer, job, deferred))
        except HoldJob as hold:
            self._settle(job, partial(self._hold, job, hold))
        except RetryAt as retry:
            self._fail(job, retry, retry=True, run_after=retry.run_after)
        except PermanentJobError as error:
            self._fail(job, error, retry=False)
        except (KeyboardInterrupt, SystemExit) as error:
            self._fail(job, error, retry=True)
            self.stop()
        except BaseException as error:
            self._fail(job, error, retry=True)

    def _release_adopted(self, job: Job) -> None:
        """Requeue the jobs ``job`` adopted (best effort: otherwise they go
        stale with its heartbeat and are reclaimed)."""
        try:
            with self.database.uow() as uow:
                released = self._queue(uow).release_adopted(job.id, self.worker_id)
        except Exception as error:
            logger.warning(
                "job %d: adopted jobs not released: %s", job.id, type(error).__name__
            )
            return
        if released:
            logger.info("job %d: %d adopted jobs back in the queue", job.id, released)

    def _defer(self, job: Job, deferred: Defer, uow: UnitOfWork) -> None:
        if job.defers >= self.max_defers:
            raise _TooManyDefers(job.defers)
        self._queue(uow).defer(
            job.id,
            self.worker_id,
            deferred.run_after,
            deferred.detail,
            min_delay=self.min_defer,
        )

    def _hold(self, job: Job, hold: HoldJob, uow: UnitOfWork) -> None:
        self._queue(uow).hold(
            job.id, self.worker_id, reason=hold.reason, detail=hold.detail
        )

    def _fail(
        self,
        job: Job,
        error: BaseException,
        *,
        retry: bool,
        run_after: datetime | None = None,
    ) -> None:
        logger.warning("job %d (%s) failed: %s", job.id, job.kind, type(error).__name__)
        message = f"{type(error).__name__}: {error}"
        registration = self.registrations[job.kind]
        exhausted = not retry or job.attempts >= job.max_attempts
        if exhausted and registration.on_exhausted is not None:
            self._run_exhausted(job, self.worker_id, message, 0)
            return
        self._settle(
            job,
            lambda uow: self._queue(uow).fail(
                job.id, self.worker_id, message, retry=retry, run_after=run_after
            ),
        )

    def _run_exhausted(
        self, job: Job, worker_id: str | None, error: str | None, failures: int
    ) -> None:
        """Run on_exhausted, then record the failure, in one Unit of Work.

        The callback goes first so its store locks are taken before the job
        row's, the same order as a normal commit. If it raises, the job is
        parked (or, past the limit, failed without it) in a second unit.
        """
        registration = self.registrations[job.kind]
        try:
            with self.database.uow() as uow:
                failed = replace(
                    job,
                    state="failed",
                    last_error=error or job.last_error,
                    finished_at=uow.clock(),
                    locked_by=None,
                    heartbeat_at=None,
                    hold_reason=None,
                )
                if registration.on_exhausted is not None:
                    registration.on_exhausted(uow, failed)
                self._queue(uow).finish_exhausted(job.id, worker_id, error)
            return
        except LostJob:
            logger.warning("job %d was reclaimed before it settled", job.id)
            return
        except Exception as callback_error:
            failures += 1
            logger.warning(
                "job %d (%s): on_exhausted failed (%d): %s",
                job.id,
                job.kind,
                failures,
                type(callback_error).__name__,
            )
        message = error or job.last_error or ""

        def park(uow: UnitOfWork) -> None:
            queue = self._queue(uow)
            if failures < self.max_exhaust_failures:
                doublings = min(failures - 1, 20)
                queue.park_exhausted(
                    job.id,
                    worker_id,
                    error,
                    failures=failures,
                    retry_at=uow.clock() + self.exhaust_backoff * 2**doublings,
                )
                return
            queue.abandon_exhausted(
                job.id,
                worker_id,
                f"on_exhausted failed {failures} times; failed without it: " + message,
                failures=failures,
            )
            uow.publish(
                EXHAUSTION_UNHANDLED,
                subject_id=str(job.id),
                payload={"kind": job.kind, "error": message},
            )
            logger.error(
                "job %d (%s) failed without its on_exhausted callback", job.id, job.kind
            )

        self._settle(job, park)

    def _settle(self, job: Job, action: Callable[[UnitOfWork], object]) -> None:
        try:
            with self.database.uow() as uow:
                action(uow)
        except LostJob:
            logger.warning("job %d was reclaimed before it settled", job.id)
        except _TooManyDefers as error:
            self._fail(job, error, retry=True)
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
    False and the worker stops claiming. The connection uses TCP keepalives,
    and ``held`` gives up after ``check_timeout`` seconds (counting as lost), so
    a silently dropped network cannot stall the worker's main loop.

    Between the server releasing a lost lock and this worker noticing (one
    poll), a second worker may start: no job is ever claimed twice, and the
    ``llm`` and ``wiki`` lanes stay limited to one running job by the queue,
    but ``default`` jobs of both workers can run at the same time briefly.
    """

    def __init__(
        self, url: str, *, connect_timeout: int = 10, check_timeout: float = 5.0
    ) -> None:
        self.url = url
        self.connect_timeout = connect_timeout
        self.check_timeout = check_timeout
        self._conn: psycopg.Connection[tuple[object, ...]] | None = None

    def acquire(self) -> None:
        """Take the lock or raise ``WorkerAlreadyRunning``."""
        conn = psycopg.connect(
            self.url,
            autocommit=True,
            connect_timeout=self.connect_timeout,
            keepalives=1,
            keepalives_idle=10,
            keepalives_interval=5,
            keepalives_count=3,
            options="-c statement_timeout=10s",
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
        """Whether this session still holds the lock (False once it broke, or
        when the check does not answer within ``check_timeout``)."""
        conn = self._conn
        if conn is None or conn.closed:
            return False
        answer: list[bool] = []

        def check() -> None:
            try:
                row = conn.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks"
                    " WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
                    " AND granted AND objsubid = 2"
                    " AND classid = %s::bigint::oid AND objid = %s::bigint::oid)",
                    (locks.NAMESPACE, locks.WORKER),
                ).fetchone()
                answer.append(row is not None and bool(row[0]))
            except psycopg.Error:
                answer.append(False)

        thread = threading.Thread(target=check, name="weaver-lock-check", daemon=True)
        thread.start()
        thread.join(self.check_timeout)
        if thread.is_alive():
            logger.error("worker lock check timed out; treating the lock as lost")
            return False
        return bool(answer and answer[0])

    def release(self) -> None:
        if self._conn is not None:
            self._conn.close()  # ending the session releases the lock
            self._conn = None

    def __enter__(self) -> "WorkerLock":
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()
