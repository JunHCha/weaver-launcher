"""The jobs that follow a Fabric change, and the alert and Action jobs.

Every Unit of Work that writes the Fabric (an approval, a rejection, a phone or
web edit, an Action result, a Wiki checkbox) registers, before it commits:

- ``wiki.compile`` (lane ``wiki``, dedupe ``wiki.compile``): the Wiki catches
  up without waiting for its 60-second schedule;
- ``action.derive`` (lane ``default``, dedupe ``action.derive``): calendar
  Actions are derived from the new Threads (``ActionJob``).

``install_followups(database)`` registers that on the database's store-write
hook (``Database.on_write("fabric", ...)``), so no writer can forget it; the
api and the worker processes install it. A registration while the job runs is
merged into the running job by its dedupe key, so ``wiki.compile`` compares the
Fabric head before and after its run and runs again when it moved.

``alert.detect`` (lane ``default``, dedupe ``alert:<package_id>``) is
registered by the approval's commit: change alerts for that package's newly
approved schedules (``ScheduleAlertDetector``), staged and published in one
Unit of Work. Approvals committed before this job existed are never looked at
again, so a server switched over from the old loop sends no alert twice. The
approval registers it once, so it gets ``ALERT_ATTEMPTS`` attempts (the queue's
backoff doubling from 30 seconds to an hour spreads them over about six hours)
where the old loop looked at every approval again each tick; detection is
idempotent through the alert history, so a retry never sends one twice.
``alert.retention`` (hourly) ages alert bodies out as the old loop did.
"""

import logging
from collections.abc import Callable
from datetime import datetime
from zoneinfo import ZoneInfo

from weaver.action import ActionJob, ActionOutbox
from weaver.alert.detector import ScheduleAlertDetector
from weaver.alert.history import AlertHistory
from weaver.db.database import Database, UnitOfWork
from weaver.fabric import FabricStore, ThreadQuery
from weaver.jobs.queue import Job
from weaver.jobs.worker import Commit, Handler, PermanentJobError
from weaver.loom.summary_review import Prepared
from weaver.loom.summary_state import SummaryJournal
from weaver.mobile.store import MobileStore

logger = logging.getLogger("weaver.runtime")

WIKI_COMPILE = "wiki.compile"
ACTION_DERIVE = "action.derive"
ALERT_DETECT = "alert.detect"
ALERT_RETENTION = "alert.retention"
#: Attempts of one approval's ``alert.detect`` (its only registration).
ALERT_ATTEMPTS = 12


def enqueue_wiki(uow: UnitOfWork) -> int:
    return uow.jobs.enqueue(WIKI_COMPILE, lane="wiki", dedupe_key=WIKI_COMPILE).id


def enqueue_actions(uow: UnitOfWork) -> int:
    return uow.jobs.enqueue(ACTION_DERIVE, dedupe_key=ACTION_DERIVE).id


def fabric_changed(uow: UnitOfWork) -> None:
    """Register the jobs every Fabric change needs (once while unfinished)."""
    enqueue_wiki(uow)
    enqueue_actions(uow)


def install_followups(database: Database) -> None:
    """Make every unit of ``database`` that writes the Fabric register them."""
    database.on_write("fabric", fabric_changed)


def enqueue_alerts(uow: UnitOfWork, package_id: str) -> int:
    return uow.jobs.enqueue(
        ALERT_DETECT,
        payload={"package_id": package_id},
        max_attempts=ALERT_ATTEMPTS,
        dedupe_key=f"alert:{package_id}",
    ).id


def action_derive(database: Database) -> Handler:
    """``action.derive``: the Action engine over the Fabric (its own units)."""

    def handle(job: Job) -> None:
        ActionJob(FabricStore(database), ActionOutbox(database)).run()

    return handle


def alert_detect(database: Database, zone: ZoneInfo) -> Handler:
    """``alert.detect``: one approved package's schedule change alerts."""

    def handle(job: Job) -> Commit:
        package_id = job.payload.get("package_id")
        if not isinstance(package_id, str) or not package_id:
            raise PermanentJobError("job has no package_id")

        def commit(uow: UnitOfWork) -> None:
            uow.lock_stores("alert")
            history = AlertHistory(uow)
            detector = ScheduleAlertDetector(
                history,
                timezone=zone,
                clock=lambda: uow.clock().astimezone(zone),
                structured=True,
            )
            # Bodies an earlier failure left staged but unpublished go first.
            for alert in detector.pending():
                detector.published(alert)
            snapshot = FabricStore(uow).entries(ThreadQuery())
            by_id = {thread.thread_id: thread for thread in snapshot}
            for review in SummaryJournal(uow).applied_reviews():
                if review.package_id != package_id:
                    continue
                prepared = Prepared.model_validate_json(review.prepared)
                if prepared.summary is None:
                    continue
                selected = [
                    by_id[t.thread_id] for t in prepared.threads if t.thread_id in by_id
                ]
                for alert in detector.detect(package_id, selected, snapshot):
                    detector.published(alert)

        return commit

    return handle


def alert_retention(
    database: Database, days: int | None, clock: Callable[[], datetime] | None = None
) -> Handler:
    """``alert.retention``: age alert bodies out once every reviewing phone
    received them (or after ``[mobile] alert_body_days``)."""

    def handle(job: Job) -> Commit:
        def commit(uow: UnitOfWork) -> None:
            uow.lock_stores("alert")
            devices = [
                device.device_id
                for device in MobileStore(uow).devices()
                if device.active and "review" in device.scopes
            ]
            history = AlertHistory(uow)
            logger.info(
                "alert retention waiting_review_devices=%d",
                history.waiting_devices(devices),
            )
            history.collect(days, devices, (clock or uow.clock)())

        return commit

    return handle
