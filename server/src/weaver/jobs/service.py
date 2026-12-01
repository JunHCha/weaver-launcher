"""The worker and scheduler processes: their jobs, schedules and connections.

This is where job kinds get their handlers and schedules get their times:
``outbox.prune`` (``default`` lane, daily at 03:30 in ``[time] timezone``)
deletes outbox events older than ``[database] outbox_retention_days``; the
Source chain, the LLM gate probe, the pipeline repair and the other domain
jobs come from ``weaver.work.assemble`` (see its table), whose scheduler
watcher registers ``llm.gate_probe`` when the closed gate is due (the
worker's supervising loop runs the same watcher, so the gate reopens even
while the scheduler is down).

Both processes open their pool with ``idle_in_transaction_session_timeout`` at
60 s, so a transaction left open by a stuck thread is ended by the server
rather than holding its locks. Every thread of the worker uses at most one
pooled connection at a time (a handler's stores take turns; a Unit of Work
uses only its own), so the pool is the number of threads that can hold one at
once (``worker.pool_size``): each lane thread and its running job's
heartbeat, the supervising thread (reclaims, watchers) and one spare.
"""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import time, timedelta
from typing import TYPE_CHECKING

from weaver.db.database import Database, UnitOfWork
from weaver.events.outbox import prune_events
from weaver.jobs.queue import Job
from weaver.jobs.scheduler import Schedule, Scheduler
from weaver.jobs.worker import LANES, Commit, Handler, Worker, pool_size

if TYPE_CHECKING:
    from weaver.config import ServerConfig
    from weaver.work.assemble import Plugins, Services

logger = logging.getLogger(__name__)

IDLE_IN_TRANSACTION_SECONDS = 60.0
SCHEDULER_POOL_SIZE = 2
OUTBOX_PRUNE = "outbox.prune"
OUTBOX_PRUNE_AT = time(3, 30)


def worker_pool_size(lanes: Mapping[str, int] = LANES) -> int:
    return pool_size(lanes)


def outbox_prune(retention: timedelta) -> Handler:
    """Delete outbox events older than ``retention`` (by the commit's clock)."""

    def handle(job: Job) -> Commit:
        def commit(uow: UnitOfWork) -> None:
            deleted = prune_events(uow.conn, uow.clock() - retention)
            if deleted:
                logger.info("pruned %d outbox events", deleted)

        return commit

    return handle


@dataclass
class WorkerProcess:
    """A worker with every handler, and its domain services."""

    worker: Worker
    services: "Services"


def build_worker_process(
    database: Database,
    settings: "ServerConfig",
    *,
    lanes: Mapping[str, int] = LANES,
    owner: Callable[[], bool] | None = None,
    worker_id: str | None = None,
    poll_interval: float = 1.0,
    plugins: "Plugins | None" = None,
    environ: Mapping[str, str] | None = None,
) -> WorkerProcess:
    from weaver.work.assemble import build_services, watchers

    worker = Worker(
        database,
        lanes=lanes,
        owner=owner,
        worker_id=worker_id,
        poll_interval=poll_interval,
        watchers=watchers(),
    )
    worker.register(
        OUTBOX_PRUNE,
        outbox_prune(timedelta(days=settings.database.outbox_retention_days)),
    )
    services = build_services(
        settings,
        database=database,
        plugins=plugins,
        environ=environ,
        stop=worker.stop_event,
    )
    services.register(worker)
    return WorkerProcess(worker, services)


def build_worker(
    database: Database,
    settings: "ServerConfig",
    *,
    lanes: Mapping[str, int] = LANES,
    owner: Callable[[], bool] | None = None,
    worker_id: str | None = None,
    poll_interval: float = 1.0,
) -> Worker:
    """A worker with every handler registered."""
    return build_worker_process(
        database,
        settings,
        lanes=lanes,
        owner=owner,
        worker_id=worker_id,
        poll_interval=poll_interval,
    ).worker


def build_schedules(settings: "ServerConfig") -> list[Schedule]:
    from weaver.work.assemble import schedules

    return [
        Schedule.daily(
            OUTBOX_PRUNE, OUTBOX_PRUNE_AT, settings.time.zone, kind=OUTBOX_PRUNE
        ),
        *schedules(settings),
    ]


def build_scheduler(
    database: Database, settings: "ServerConfig", *, poll_interval: float = 5.0
) -> Scheduler:
    from weaver.work.assemble import watchers

    return Scheduler(
        database,
        build_schedules(settings),
        poll_interval=poll_interval,
        watchers=watchers(),
    )
