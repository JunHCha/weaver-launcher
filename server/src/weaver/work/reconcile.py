"""``pipeline.reconcile``: give every unfinished Source a job (repair).

Every five minutes and once at each worker start. A Source in the archive
that is not final (its ``runtime_source`` row is not ``done`` or ``failed``)
and has no unfinished ``source.*`` job gets ``source.interpret``: Sources
indexed before captures started their own job, after ``sources retry`` or
``sources reprocess``, or whose job registration was lost. A Source whose
final state the import brought over (``done``/``failed``) is never queued
again, so no review is drafted twice.

It also settles Source jobs that failed without their ``on_exhausted``
callback (``JobQueue.unhandled_exhaustions``): unless a newer job of the same
Source exists, the Source is final already or its ``runtime_source`` row was
reset after the job ended (``sources retry``), the failure is recorded as the
callback would have.
"""

import logging

from weaver.db.database import UnitOfWork
from weaver.jobs.queue import Job, JobQueue
from weaver.jobs.worker import Commit, Handler
from weaver.tracking.stages import StageRuns

from .sources import SOURCE_KINDS, SourceWork, enqueue_interpret

logger = logging.getLogger("weaver.runtime")

RECONCILE = "pipeline.reconcile"


def orphans(uow: UnitOfWork) -> list[tuple[str, str | None]]:
    """(source_id, channel) of archived Sources that need a job, in arrival order."""
    rows = uow.conn.execute(
        "SELECT s.source_id, s.channel FROM archive_source s"
        " WHERE NOT EXISTS (SELECT 1 FROM runtime_source r"
        "   WHERE r.source_id = s.source_id AND r.status IN ('done', 'failed'))"
        " AND NOT EXISTS (SELECT 1 FROM job j WHERE j.source_id = s.source_id"
        "   AND j.kind = ANY(%s) AND j.state IN ('queued', 'running', 'held'))"
        " ORDER BY s.row_id",
        (list(SOURCE_KINDS),),
    ).fetchall()
    return [(str(row["source_id"]), row["channel"]) for row in rows]


def unsettled_failures(uow: UnitOfWork) -> list[Job]:
    """Source jobs failed without on_exhausted that still speak for their Source."""
    found = []
    for job in JobQueue(uow.conn, uow.clock).unhandled_exhaustions():
        if job.kind not in SOURCE_KINDS or job.source_id is None:
            continue
        row = uow.conn.execute(
            "SELECT"
            " EXISTS (SELECT 1 FROM job WHERE source_id = %(sid)s"
            "   AND kind = ANY(%(kinds)s) AND id > %(id)s) AS newer,"
            " EXISTS (SELECT 1 FROM runtime_source WHERE source_id = %(sid)s"
            "   AND (status IN ('done', 'failed') OR updated_at > %(ended)s))"
            "   AS final",
            {
                "sid": job.source_id,
                "kinds": list(SOURCE_KINDS),
                "id": job.id,
                "ended": job.finished_at,
            },
        ).fetchone()
        assert row is not None
        if not row["newer"] and not row["final"]:
            found.append(job)
    return found


def reconcile(work: SourceWork) -> Handler:
    def handle(job: Job) -> Commit:
        def commit(uow: UnitOfWork) -> None:
            uow.lock_stores("runtime")
            failures = unsettled_failures(uow)
            for failed in failures:
                work.on_exhausted(uow, failed)
            queued = orphans(uow)
            stages = StageRuns(uow.conn, uow.clock)
            for source_id, channel in queued:
                if not any(r.stage == "collect" for r in stages.for_source(source_id)):
                    stages.start(source_id, "collect")
                    stages.done(source_id, "collect")
                enqueue_interpret(uow, source_id, channel)
            if queued or failures:
                logger.info(
                    "pipeline reconcile: queued=%d settled_failures=%d",
                    len(queued),
                    len(failures),
                )

        return commit

    return handle
