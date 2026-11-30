"""Worker runner: claim, run the handler outside any transaction, commit results.

A handler receives the claimed ``Job`` and does the slow part (LLM, files)
without holding a transaction. It returns an optional ``commit`` callback that
the runner applies in one Unit of Work together with completing the job, so
results, follow-up jobs and events are stored atomically::

    def interpret(job: Job) -> Commit:
        result = call_model(job.payload)          # no transaction open
        def commit(uow: UnitOfWork) -> None:
            SpinnerStore(uow.conn).save(result)
            uow.jobs.enqueue("summarize", lane="llm", source_id=job.source_id)
            uow.publish("source.interpreted", subject_id=job.source_id)
        return commit

Raise ``HoldJob`` to park the job, ``LlmGateClosed`` to park it because the LLM
gate is closed (it is requeued instead if the gate reopened meanwhile), and
``PermanentJobError`` to fail without retry; any other exception is retried
with backoff up to ``max_attempts``. The commit callback may raise the same
exceptions with the same effect (its writes are rolled back first). Database
errors in the loop itself are logged and retried after ``poll_interval``. A heartbeat thread keeps the claim alive while the handler
runs. If the job was reclaimed meanwhile, completing it raises ``LostJob`` and
the result is rolled back rather than applied twice.
"""

import logging
import os
import signal
import socket
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import timedelta
from types import FrameType

from weaver.db.database import Database, UnitOfWork
from weaver.jobs.queue import Job, JobQueue, LostJob

Commit = Callable[[UnitOfWork], None]
Handler = Callable[[Job], Commit | None]

logger = logging.getLogger(__name__)


class HoldJob(Exception):
    """Park the job until it is resumed."""


class LlmGateClosed(HoldJob):
    """Park the job because the LLM gate is closed (requeued if it reopened)."""


class PermanentJobError(Exception):
    """Fail the job now; retrying cannot succeed."""


def default_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


class Worker:
    def __init__(
        self,
        database: Database,
        handlers: Mapping[str, Handler] | None = None,
        *,
        worker_id: str | None = None,
        poll_interval: float = 1.0,
        heartbeat_interval: float = 15.0,
        stale_after: timedelta = timedelta(minutes=2),
    ) -> None:
        if stale_after.total_seconds() <= heartbeat_interval:
            raise ValueError("stale_after must exceed heartbeat_interval")
        self.database = database
        self.handlers: dict[str, Handler] = dict(handlers or {})
        self.worker_id = worker_id or default_worker_id()
        self.poll_interval = poll_interval
        self.heartbeat_interval = heartbeat_interval
        self.stale_after = stale_after
        self._stopping = threading.Event()

    def register(self, kind: str, handler: Handler) -> None:
        if kind in self.handlers:
            raise ValueError(f"handler already registered: {kind}")
        self.handlers[kind] = handler

    def stop(self) -> None:
        """Finish the current job, then return from ``run``."""
        self._stopping.set()

    @property
    def stopping(self) -> bool:
        return self._stopping.is_set()

    def install_signal_handlers(self) -> None:
        """SIGTERM/SIGINT request a graceful stop (main thread only)."""

        def handle(signum: int, frame: FrameType | None) -> None:
            logger.info("worker %s stopping on signal %d", self.worker_id, signum)
            self.stop()

        signal.signal(signal.SIGTERM, handle)
        signal.signal(signal.SIGINT, handle)

    def run(self) -> None:
        """Run jobs until ``stop``; a failing database only pauses the loop."""
        while not self._stopping.is_set():
            try:
                ran = self.run_once()
            except Exception as error:
                logger.warning("worker loop failed: %s", type(error).__name__)
                ran = None
            if ran is None:
                self._stopping.wait(self.poll_interval)

    def run_once(self) -> Job | None:
        """Reclaim stale jobs, then run at most one ready job; None when idle."""
        with self.database.uow() as uow:
            reclaimed = uow.jobs.reclaim_stale(self.stale_after)
        if reclaimed:
            logger.warning("reclaimed jobs with lost heartbeat: %s", reclaimed)
        if not self.handlers:
            return None
        with self.database.uow() as uow:
            job = uow.jobs.claim(self.worker_id, kinds=sorted(self.handlers))
        if job is None:
            return None
        with self._heartbeat(job):
            self._execute(job)
        return job

    def _execute(self, job: Job) -> None:
        handler = self.handlers[job.kind]
        try:
            commit = handler(job)
            with self.database.uow() as uow:
                if commit is not None:
                    commit(uow)
                uow.jobs.complete(job.id, self.worker_id)
        except LostJob:
            logger.warning("job %d was reclaimed; result discarded", job.id)
        except LlmGateClosed as hold:
            reason = str(hold)
            self._settle(
                job, lambda jobs: jobs.hold_for_gate(job.id, self.worker_id, reason)
            )
        except HoldJob as hold:
            reason = str(hold)
            self._settle(job, lambda jobs: jobs.hold(job.id, self.worker_id, reason))
        except PermanentJobError as error:
            self._fail(job, error, retry=False)
        except Exception as error:
            self._fail(job, error, retry=True)

    def _fail(self, job: Job, error: Exception, *, retry: bool) -> None:
        logger.warning("job %d (%s) failed: %s", job.id, job.kind, type(error).__name__)
        message = f"{type(error).__name__}: {error}"
        self._settle(
            job, lambda jobs: jobs.fail(job.id, self.worker_id, message, retry=retry)
        )

    def _settle(self, job: Job, action: Callable[[JobQueue], object]) -> None:
        try:
            with self.database.uow() as uow:
                action(uow.jobs)
        except LostJob:
            logger.warning("job %d was reclaimed before it settled", job.id)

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
