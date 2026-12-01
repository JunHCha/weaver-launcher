"""``pipeline.reconcile``: give every unfinished Source a job (repair).

Every five minutes and once at each worker start. A Source in the archive
that is not final (``weaver.tracking.sources``: its newest interpret/summarize
stage row is neither ``summarize`` done nor ``failed``), has no unfinished
``source.*`` job and has no revision 1 review package gets
``source.interpret``: Sources indexed before captures started their own job,
after ``sources retry`` or ``sources reprocess``, or whose job registration
was lost. A Source whose final state the import brought over (its
``summarize`` row) is never queued again, so no review is drafted twice; the
package check is a second guard for the same promise (``sources retry``
protects such a Source the same way).

It brings every Source's progress item in line with the journals and the
published Wiki (``PipelinePublisher.reconcile``, one short unit per Source
under the ``pipeline`` and ``summary`` locks, so it never races an approval's
commit; an unchanged item is not written). That repairs an item whose write a
step's unit swallowed, and links Wiki pages written later.

It also settles Source jobs that failed without their ``on_exhausted``
callback (``JobQueue.unhandled_exhaustions``): unless a newer job of the same
Source exists, the Source is final already or its newest stage row changed
after the job ended (``sources retry``), the failure is recorded as the
callback would have. A Source final only through the job's own retry row (its
last attempt never marked its start) is settled too, so that row names the
final error type instead of the retry's code. An approval's ``review.apply`` that failed so is recorded
as stopped (``weaver.work.reviews.settle_stopped``) in a unit of its own.
"""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from weaver.archive import ArchiveIndex
from weaver.db.database import Database, UnitOfWork
from weaver.jobs.queue import Job, JobQueue
from weaver.jobs.worker import Commit, Handler
from weaver.runtime.progress import publisher_in
from weaver.schema import Source
from weaver.tracking.sources import final_row, unfinished_job
from weaver.tracking.stages import StageRun, StageRuns
from weaver.wiki.store import WikiStore

from .reviews import ReviewWork, settle_stopped
from .sources import SOURCE_KINDS, SourceWork, enqueue_interpret, mislabeled

logger = logging.getLogger("weaver.runtime")

RECONCILE = "pipeline.reconcile"


def orphans(uow: UnitOfWork) -> list[tuple[str, str | None]]:
    """(source_id, channel) of archived Sources that need a job, in arrival order."""
    rows = uow.conn.execute(
        "SELECT s.source_id, s.channel FROM archive_source s"
        f" WHERE NOT {unfinished_job('s.source_id', '%(kinds)s')}"
        f" AND NOT {final_row('s.source_id')}"
        " ORDER BY s.row_id",
        {"kinds": list(SOURCE_KINDS)},
    ).fetchall()
    found = [(str(row["source_id"]), row["channel"]) for row in rows]
    if not found:
        return found
    summarized = _summarized(uow)
    return [(sid, channel) for sid, channel in found if sid not in summarized]


def _summarized(uow: UnitOfWork) -> set[str]:
    """Sources with a revision 1 review package (an unreadable row is skipped:
    it cannot name its Source)."""
    found = set()
    for row in uow.conn.execute(
        "SELECT package FROM summary_package WHERE revision = 1"
    ).fetchall():
        try:
            sid = json.loads(row["package"])["source_id"]
        except (ValueError, KeyError, TypeError):
            continue
        if isinstance(sid, str):
            found.add(sid)
    return found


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
            f" ({final_row('%(sid)s')}"
            f"   AND NOT {unfinished_job('%(sid)s', '%(kinds)s')}) AS final,"
            " EXISTS (SELECT 1 FROM pipeline_stage_run"
            "   WHERE source_id = %(sid)s AND stage IN ('interpret', 'summarize')"
            "   AND updated_at > %(ended)s) AS changed",
            {
                "sid": job.source_id,
                "kinds": list(SOURCE_KINDS),
                "id": job.id,
                "ended": job.finished_at,
            },
        ).fetchone()
        assert row is not None
        if row["newer"] or row["changed"]:
            continue
        if not row["final"] or _mislabeled(uow, job):
            found.append(job)
    return found


def _mislabeled(uow: UnitOfWork, job: Job) -> bool:
    """The Source is final only through the job's own retry row, which still
    names the retry's code instead of the final error type."""
    latest = uow.conn.execute(
        "SELECT source_id, stage, attempt, state, started_at, finished_at,"
        " updated_at, error_code, error_detail, job_id FROM pipeline_stage_run"
        " WHERE source_id = %s AND stage IN ('interpret', 'summarize')"
        " ORDER BY id DESC LIMIT 1",
        (job.source_id,),
    ).fetchone()
    return latest is not None and mislabeled(StageRun(**latest), job)


@dataclass
class ProgressRepair:
    """Recompute every Source's progress item (``pipeline.reconcile``)."""

    database: Database
    failure_limit: int = 5
    wiki: WikiStore | None = None
    vault: Path | None = None

    def __call__(self) -> int:
        """Repair every item; how many Sources could not be read."""
        failed = 0
        for sid, raw in ArchiveIndex(self.database).source_rows():
            try:
                source = Source.model_validate_json(raw)
                with self.database.uow() as uow:
                    uow.lock_stores("pipeline", "summary")
                    publisher = publisher_in(
                        uow, failure_limit=self.failure_limit, dictionary=True
                    )
                    publisher.wiki, publisher.vault = self.wiki, self.vault
                    publisher.reconcile(source)
            except Exception as error:
                failed += 1
                logger.warning(
                    "pipeline observation unavailable: %s %s",
                    sid,
                    type(error).__name__,
                )
        return failed


def reconcile(
    work: SourceWork,
    repair: Callable[[], object] | None = None,
    reviews: ReviewWork | None = None,
) -> Handler:
    def handle(job: Job) -> Commit:
        if repair is not None:
            repair()
        if reviews is not None:
            settle_stopped(reviews)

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
