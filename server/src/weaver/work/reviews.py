"""A person's Verdict: recorded in the request, applied by ``review.apply``.

Recording (``record_verdict``, in the phone request's Unit of Work, which holds
``RECEIVE_LOCKS``, or ``REJECT_LOCKS`` for a rejection, and has validated the
Verdict and journaled its operation):

- approve / edit: the review row ``RECEIVED`` (its ``prepared`` keeps only the
  reception time, the person's approval time), the stages ``review`` done and
  ``approve`` waiting, the progress item ``applying``, the ``review.apply`` job
  (lane ``llm``, dedupe ``review.apply:<package>:<revision>``) and the event
  ``review.decided``. The operation stays ``queued``.
- reject: finished at once, no model is needed: the ``거절`` Thread (a
  deterministic ID), the review ``APPLIED``, the operation ``applied``, the
  stages ``review``/``approve``/``fabric`` done, the progress item
  ``rejected``, ``wiki.compile``/``action.derive`` and ``review.applied``.

Applying (``ReviewWork.apply``, job ``review.apply``):

1. outside any transaction: the package, Script and received Verdict are read
   (an applied review ends the job at once), then the model extracts the
   approval (``SummaryReview.prepare_review`` through the worker's
   ``GatedLlm``), with the reception time as the approval time;
2. one Unit of Work holding ``APPLY_LOCKS`` checks the review is still
   ``RECEIVED`` with the same Verdict, then writes the dictionary entries, the
   Fabric Threads, the learned corrections, the location proposals (a
   savepoint whose failure is only logged), the review ``APPLIED`` with the
   job and its extraction call (the lineage), the operation ``applied``, the stages (``approve``/``fabric`` done, ``wiki``
   waiting when the Wiki is enabled), the progress item ``done``, the jobs ``wiki.compile``,
   ``action.derive`` and ``alert.detect``, the event ``review.applied`` and the
   job's completion;
3. after the commit: the summary's content-addressed archive file. A process
   that dies before it is repaired by ``restore_summaries`` (worker start and
   every ``wiki.compile``).

Nothing is half applied: a crash before step 2 commits leaves the review
``RECEIVED`` and the job runs again (calling the model once more; its answer
may differ, nothing of the first one was kept). A newer revision of the
package that arrived before the approval was applied drops the received
Verdict instead (operation ``stale``/``stale_rev``; the phone reviews the new
revision), as the old applier refused a stale one.

At each worker start ``adopt_journaled`` records the Verdicts an older server
only journaled for its resident loop (an operation with its payload and no
review row) as a request would now.

Failures: the gate (closed, or an error that closes it) holds the job for the
gate and ``PolicyBlocked`` for the policy while the Source is in the backlog
(neither spends an attempt; the phone sees ``apply_waiting``); anything else
is retried after the ``[review]`` backoff and after ``[review]
max_attempts`` attempts ``on_exhausted`` records, in the unit that fails the
job, the operation ``failed``/``apply_stopped``, the progress item
``apply_stopped`` and the ``approve`` stage failed. Nothing retries a stopped
approval by itself: ``weaver jobs retry <job id>`` does (``reopen``). When the
callback itself keeps failing the job fails without it: the phone still sees
``failed``/``apply_stopped`` (``verdict_operation`` reads the failed job) and
``pipeline.reconcile`` records the rest (``settle_stopped``).
"""

import json
import logging
import threading
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from functools import partial

from weaver.config import ReviewRetrySettings
from weaver.db.database import Database, UnitOfWork
from weaver.events.topics import REVIEW_APPLIED as REVIEW_APPLIED
from weaver.events.topics import REVIEW_DECIDED as REVIEW_DECIDED
from weaver.fabric import FabricStore
from weaver.jobs.queue import Job, JobQueue
from weaver.jobs.worker import (
    Commit,
    Defer,
    HoldJob,
    LlmGateClosed,
    PermanentJobError,
    RetryAt,
)
from weaver.llm.cli import cancel_cli_on_stop
from weaver.llm.errors import LlmInterrupted, RateLimited
from weaver.llm.policy import LlmPolicy, PolicyBlocked
from weaver.loom.summary_review import (
    REVIEW_LOCKS,
    Prepared,
    SummaryReview,
    rejection,
)
from weaver.loom.summary_state import SummaryJournal
from weaver.mobile.store import MobileStore, Operation
from weaver.runtime.progress import PipelineJournal, publisher_in
from weaver.runtime.summary import SummaryLookup
from weaver.schema import ReviewPackage, Verdict
from weaver.tracking.llm import call_context
from weaver.tracking.stages import Stage, StageRuns

from .followups import enqueue_alerts, fabric_changed
from .gate import SUBSCRIPTION_BACKENDS, error_code
from .sources import GATE_CLOSING, POLICY_RECHECK_SECONDS, close_stage

logger = logging.getLogger("weaver.runtime")

APPLY = "review.apply"
#: Store locks of recording an approval or edit, and of a rejection.
RECEIVE_LOCKS = ("mobile", "pipeline", "summary")
REJECT_LOCKS = ("fabric", "mobile", "pipeline", "summary")
#: Store locks of applying an approval (``SummaryReview.commit`` and the rest).
APPLY_LOCKS = tuple(sorted({*REVIEW_LOCKS, "mobile", "pipeline"}))
#: Phone operation codes while the approval waits (``verdict_operation``).
WAITING = "apply_waiting"
RETRYING = "apply_failed"
STOPPED = "apply_stopped"
_REJECT_STAGES: tuple[Stage, ...] = ("review", "approve", "fabric")


def apply_key(package_id: str, revision: int) -> str:
    return f"{APPLY}:{package_id}:{revision}"


def verdict_key(package_id: str, revision: int) -> str:
    """The phone operation journal's key of a Verdict."""
    return f"{package_id}:{revision}"


def locks_for(verdict: Verdict) -> tuple[str, ...]:
    return REJECT_LOCKS if verdict.action == "reject" else RECEIVE_LOCKS


def record_verdict(
    uow: UnitOfWork,
    package: ReviewPackage,
    verdict: Verdict,
    operation: Operation,
    *,
    failure_limit: int,
) -> None:
    """Record a validated, journaled Verdict (module docstring).

    ``uow`` holds ``locks_for(verdict)``. A review already recorded with the
    same Verdict is not recorded again: the operation follows it.
    """
    journal = SummaryJournal(uow)
    store = MobileStore(uow)
    pid, rev = package.package_id, package.revision
    sid = package.source_id
    record = journal.review(pid, rev)
    now = uow.clock()
    stages = StageRuns(uow)
    progress = publisher_in(uow, failure_limit=failure_limit)
    if record is not None and record.stage == "APPLIED":
        store.update_operation(operation.operation_id, "applied", drop_payload=True)
        return
    if verdict.action == "reject":
        prepared = rejection(package, now).model_copy(update={"received_at": now})
        FabricStore(uow).append(prepared.threads)
        journal.record_applied(
            pid, rev, verdict.model_dump_json(), prepared.model_dump_json()
        )
        store.update_operation(operation.operation_id, "applied", drop_payload=True)
        for stage in _REJECT_STAGES:
            close_stage(stages, sid, stage, "done")
        progress.decided(package)
        fabric_changed(uow)
        uow.publish(
            REVIEW_APPLIED,
            subject_id=pid,
            payload={"source_id": sid, "revision": rev, "action": "reject"},
        )
        return
    if record is not None:
        # Recorded already (this request's twin): only its job is ensured.
        enqueue_apply(uow, package, failure_limit=failure_limit)
        return
    journal.receive_review(
        pid,
        rev,
        verdict.model_dump_json(),
        Prepared(received_at=now).model_dump_json(),
    )
    queued = enqueue_apply(uow, package, failure_limit=failure_limit)
    close_stage(stages, sid, "review", "done")
    stages.waiting(sid, "approve", job_id=queued)
    progress.decided(package)
    uow.publish(
        REVIEW_DECIDED,
        subject_id=pid,
        payload={"source_id": sid, "revision": rev, "action": verdict.action},
    )


def enqueue_apply(
    uow: UnitOfWork, package: ReviewPackage, *, failure_limit: int
) -> int:
    """Register ``review.apply`` (once while one is unfinished)."""
    pid, rev = package.package_id, package.revision
    return uow.jobs.enqueue(
        APPLY,
        lane="llm",
        payload={"package_id": pid, "revision": rev},
        source_id=package.source_id,
        max_attempts=failure_limit,
        dedupe_key=apply_key(pid, rev),
    ).id


def verdict_operation(database: Database, operation: Operation) -> Operation:
    """The operation as the phone sees it while its approval is applied.

    The journal says ``queued``; the ``review.apply`` job says why it waits:
    ``apply_waiting`` while held (gate or policy) or while the closed gate
    keeps it from starting, ``apply_failed`` after a failed attempt that will
    be retried. A running or not yet started job has no code. A failed job
    (its ``on_exhausted`` never ran) is ``failed``/``apply_stopped`` as if it had.
    """
    if operation.kind != "verdict" or operation.status not in ("queued", "applying"):
        return operation
    if operation.target_revision is None:
        return operation
    with database.connection() as conn:
        job = conn.execute(
            "SELECT state, attempts, hold_reason FROM job WHERE kind = %s"
            " AND dedupe_key = %s ORDER BY id DESC LIMIT 1",
            (APPLY, apply_key(operation.target_id, operation.target_revision)),
        ).fetchone()
        gate = conn.execute("SELECT state FROM llm_gate").fetchone()
    if job is None:
        return operation
    if job["state"] == "failed":
        return replace(operation, status="failed", error=STOPPED)
    code: str | None = None
    if job["state"] == "held" and job["hold_reason"] in ("gate", "policy"):
        code = WAITING
    elif job["state"] == "held":
        code = RETRYING
    elif job["state"] == "queued":
        if gate is not None and gate["state"] == "closed":
            code = WAITING
        elif job["attempts"] > 0:
            code = RETRYING
    if code is None:
        return replace(operation, status="applying", error=None)
    return replace(operation, status="applying", error=code)


@dataclass
class ReviewWork:
    """``review.apply`` over the worker's stores and gated LLM."""

    database: Database
    review: SummaryReview
    lookup: SummaryLookup | None
    backend: str
    policy: LlmPolicy | None = None
    retry: ReviewRetrySettings = field(default_factory=ReviewRetrySettings)
    failure_limit: int = 5
    stop: threading.Event | None = None
    #: False when ``[wiki]`` is disabled: no ``wiki`` stage waits for a pass.
    wiki: bool = True

    # ---- the job ------------------------------------------------------------------

    def apply(self, job: Job) -> Commit | None:
        pid, rev = self._target(job)
        journal = SummaryJournal(self.database)
        record = journal.review(pid, rev)
        if record is None:
            raise PermanentJobError("no verdict was received for this revision")
        if record.stage == "APPLIED":
            return None
        verdict = Verdict.model_validate_json(record.verdict)
        package, script = journal.load_package(pid, rev)
        latest = journal.latest_revision(pid)
        if latest is not None and latest > rev:
            return partial(self._stale, package, record.verdict)
        received = Prepared.model_validate_json(record.prepared).received_at
        try:
            with (
                self._stoppable(),
                call_context(source_id=package.source_id, stage="approve"),
            ):
                previous = (
                    self.lookup.latest(package.source_id)
                    if self.lookup is not None
                    else None
                )
                prepared = self.review.prepare_review(
                    package,
                    script,
                    verdict,
                    now=self.database.clock(),
                    approved_at=received,
                    replaces=previous.summary_id if previous else None,
                )
        except BaseException as error:
            raise self._classify(job, package, error) from error
        prepared = prepared.model_copy(update={"received_at": received})
        return partial(
            self._commit,
            package,
            script,
            verdict,
            record.verdict,
            prepared,
            job_id=job.id,
        )

    def _commit(
        self,
        package: ReviewPackage,
        script: str,
        verdict: Verdict,
        raw: str,
        prepared: Prepared,
        uow: UnitOfWork,
        *,
        job_id: int | None = None,
    ) -> None:
        uow.lock_stores(*APPLY_LOCKS)
        pid, rev, sid = package.package_id, package.revision, package.source_id
        journal = SummaryJournal(uow)
        current = journal.review(pid, rev)
        if current is None or current.verdict != raw:
            raise PermanentJobError("the received verdict changed")
        if current.stage == "APPLIED":
            return  # applied meanwhile: nothing more to write
        latest = journal.latest_revision(pid)
        if latest is not None and latest > rev:
            self._stale(package, raw, uow)  # a new revision arrived meanwhile
            return
        self.review.commit(uow, package, script, verdict, prepared)
        if job_id is not None:
            # The lineage: this job and its extraction call applied the review.
            journal.link_apply(pid, rev, job_id)
        store = MobileStore(uow)
        operation = store.find_operation("verdict", verdict_key(pid, rev))
        if operation is not None:
            store.update_operation(operation.operation_id, "applied", drop_payload=True)
        stages = StageRuns(uow)
        close_stage(stages, sid, "approve", "done")
        close_stage(stages, sid, "fabric", "done")
        if self.wiki:
            stages.waiting(sid, "wiki")
        publisher_in(uow, failure_limit=self.failure_limit, dictionary=True).decided(
            package
        )
        fabric_changed(uow)
        enqueue_alerts(uow, pid)
        uow.publish(
            REVIEW_APPLIED,
            subject_id=pid,
            payload={"source_id": sid, "revision": rev, "action": verdict.action},
        )

    def _stale(self, package: ReviewPackage, raw: str, uow: UnitOfWork) -> None:
        """A newer revision replaced the decided one before it was applied:
        nothing is applied, the Verdict is dropped and its operation says
        ``stale_rev`` (the phone reviews the new revision)."""
        uow.lock_stores("mobile", "pipeline", "summary")
        pid, rev = package.package_id, package.revision
        journal = SummaryJournal(uow)
        current = journal.review(pid, rev)
        if current is None or current.stage != "RECEIVED" or current.verdict != raw:
            return
        journal.forget_received(pid, rev)
        store = MobileStore(uow)
        operation = store.find_operation("verdict", verdict_key(pid, rev))
        if operation is not None:
            store.update_operation(
                operation.operation_id, "stale", error="stale_rev", drop_payload=True
            )
        close_stage(
            StageRuns(uow),
            package.source_id,
            "approve",
            "failed",
            code="stale_rev",
        )
        logger.info("approval of a replaced revision dropped: %s %s", pid, rev)

    def on_exhausted(self, uow: UnitOfWork, job: Job) -> None:
        """Applying stopped for good: the phone and the stages say so."""
        pid, rev = self._target(job)
        uow.lock_stores("mobile", "pipeline", "summary")
        journal = SummaryJournal(uow)
        record = journal.review(pid, rev)
        if record is None or record.stage == "APPLIED":
            return
        verdict = Verdict.model_validate_json(record.verdict)
        package, _ = journal.load_package(pid, rev)
        store = MobileStore(uow)
        operation = store.find_operation("verdict", verdict_key(pid, rev))
        if operation is not None:
            store.update_operation(operation.operation_id, "failed", error=STOPPED)
        publisher_in(uow, failure_limit=self.failure_limit).stopped(verdict)
        close_stage(
            StageRuns(uow),
            package.source_id,
            "approve",
            "failed",
            code=STOPPED,
            job_id=job.id,
        )
        logger.warning(
            "approval stopped after %d attempts: %s %s", job.attempts, pid, rev
        )

    # ---- failures -------------------------------------------------------------------

    def _classify(
        self, job: Job, package: ReviewPackage, error: BaseException
    ) -> BaseException:
        if isinstance(error, Defer | HoldJob | PermanentJobError | RetryAt):
            return error
        now = self.database.clock()
        if isinstance(error, LlmInterrupted):
            return Defer(now, "interrupted by stop")
        if isinstance(error, PolicyBlocked):
            if self._policy_held(package.source_id):
                logger.warning(
                    "approval waiting: policy_blocked (%s, %s)",
                    package.package_id,
                    package.revision,
                )
                return HoldJob("policy_blocked", reason="policy")
            return Defer(
                now + timedelta(seconds=POLICY_RECHECK_SECONDS), "policy recheck"
            )
        if isinstance(error, GATE_CLOSING) or (
            isinstance(error, RateLimited) and self.backend in SUBSCRIPTION_BACKENDS
        ):
            return LlmGateClosed(error_code(error))
        if not isinstance(error, Exception):
            return error  # KeyboardInterrupt, SystemExit: the worker handles them
        delay = self._backoff(job.attempts)
        logger.warning(
            "approval apply failed: %s (%s, %s); attempt %d of %d",
            type(error).__name__,
            package.package_id,
            package.revision,
            job.attempts,
            job.max_attempts,
        )
        return RetryAt(now + timedelta(seconds=delay), type(error).__name__)

    def _backoff(self, attempts: int) -> float:
        delay = self.retry.backoff_seconds
        for _ in range(max(attempts - 1, 0)):
            delay = min(delay * 2, self.retry.max_backoff_seconds)
            if delay == self.retry.max_backoff_seconds:
                break
        return delay

    def _policy_held(self, sid: str) -> bool:
        backlog = self.policy.backlog if self.policy is not None else None
        if backlog is None:
            return True  # fail closed: only an explicit resume releases it
        try:
            return backlog.pending(frozenset({sid}))
        except Exception:
            return False

    # ---- helpers --------------------------------------------------------------------

    @staticmethod
    def _target(job: Job) -> tuple[str, int]:
        pid = job.payload.get("package_id")
        rev = job.payload.get("revision")
        if not isinstance(pid, str) or not pid or not isinstance(rev, int):
            raise PermanentJobError("job has no package_id/revision")
        return pid, rev

    def _stoppable(self) -> AbstractContextManager[None]:
        return cancel_cli_on_stop(self.stop or threading.Event())


def settle_stopped(work: ReviewWork) -> int:
    """Record, in one unit, the stop of approvals whose job failed without
    ``on_exhausted`` (``pipeline.reconcile``): only for the newest job of its
    key whose operation still waits; how many were settled."""
    with work.database.uow() as uow:
        candidates = [
            job
            for job in JobQueue(uow.conn, uow.clock).unhandled_exhaustions(APPLY)
            if uow.conn.execute(
                "SELECT 1 FROM job WHERE kind = %s AND dedupe_key = %s AND id > %s",
                (APPLY, job.dedupe_key, job.id),
            ).fetchone()
            is None
        ]
        if not candidates:
            return 0
        uow.lock_stores("mobile", "pipeline", "summary")
        store = MobileStore(uow)
        settled = 0
        for job in candidates:
            pid, rev = ReviewWork._target(job)
            operation = store.find_operation("verdict", verdict_key(pid, rev))
            if operation is None or operation.status not in ("queued", "applying"):
                continue
            work.on_exhausted(uow, job)
            settled += 1
    if settled:
        logger.warning("stopped approvals settled: %d", settled)
    return settled


def reopen(uow: UnitOfWork, job: Job) -> None:
    """``weaver jobs retry`` of a stopped approval: its operation, stage and
    progress item (``applying`` instead of ``apply_stopped``) wait again (the
    job itself is requeued by the caller)."""
    pid, rev = ReviewWork._target(job)
    uow.lock_stores("mobile", "pipeline", "summary")
    record = SummaryJournal(uow).review(pid, rev)
    if record is None or record.stage == "APPLIED":
        raise ValueError("this approval is not waiting to be applied")
    store = MobileStore(uow)
    operation = store.find_operation("verdict", verdict_key(pid, rev))
    if operation is not None and operation.status == "failed":
        store.update_operation(operation.operation_id, "queued")
    if job.source_id is not None:
        StageRuns(uow).waiting(job.source_id, "approve", job_id=job.id)
        journal = PipelineJournal(uow)
        try:
            item = journal.get(job.source_id)
        except LookupError:
            return  # an old package without an indexed capture has no item
        if item.status == "apply_stopped" and item.package_revision == rev:
            journal.update(job.source_id, location="loom", status="applying")


def adopt_journaled(database: Database, *, failure_limit: int) -> int:
    """Record Verdicts an older server journaled but never applied.

    Before approvals were jobs, a 202 only queued the Verdict for the
    resident loop. After the switch such an operation would wait forever;
    this records it as the request now does (or closes it as the old applier
    would have: ``payload_lost``, ``unknown_package``, ``stale_rev``). Each
    is its own unit; one that fails is left for the next start.
    """
    adopted = 0
    for operation in MobileStore(database).pending("verdict"):
        try:
            with database.uow() as uow:
                if _adopt(uow, operation, failure_limit):
                    adopted += 1
        except Exception as error:
            logger.warning(
                "journaled verdict %s kept: %s",
                operation.operation_id,
                type(error).__name__,
            )
    if adopted:
        logger.info("journaled verdicts recorded: %d", adopted)
    return adopted


def _adopt(uow: UnitOfWork, operation: Operation, failure_limit: int) -> bool:
    verdict: Verdict | None = None
    if operation.payload is not None:
        try:
            verdict = Verdict.model_validate_json(operation.payload)
        except ValueError:
            verdict = None
    uow.lock_stores(*(locks_for(verdict) if verdict else RECEIVE_LOCKS))
    store = MobileStore(uow)
    journal = SummaryJournal(uow)
    current = store.operation(operation.operation_id)
    if current is None or current.status not in ("queued", "applying"):
        return False
    if verdict is None:
        store.update_operation(current.operation_id, "failed", error="payload_lost")
        return True
    latest = journal.latest_revision(verdict.package_id)
    if latest is None or verdict.revision > latest:
        store.update_operation(current.operation_id, "failed", error="unknown_package")
        return True
    if verdict.revision < latest:
        store.update_operation(
            current.operation_id, "stale", error="stale_rev", drop_payload=True
        )
        return True
    record = journal.review(verdict.package_id, verdict.revision)
    if record is not None and json.loads(record.verdict) != verdict.model_dump(
        mode="json"
    ):
        store.update_operation(current.operation_id, "failed", error="verdict_conflict")
        return True
    package, _ = journal.load_package(verdict.package_id, verdict.revision)
    if record is not None and record.stage == "RECEIVED":
        # Recorded by a request of this version: its job runs it (registered
        # again only if it was lost; a failed one waits for `jobs retry`).
        known = uow.conn.execute(
            "SELECT 1 FROM job WHERE kind = %s AND dedupe_key = %s"
            " AND state <> 'succeeded' LIMIT 1",
            (APPLY, apply_key(verdict.package_id, verdict.revision)),
        ).fetchone()
        if known is not None:
            return False
        enqueue_apply(uow, package, failure_limit=failure_limit)
        return True
    record_verdict(uow, package, verdict, current, failure_limit=failure_limit)
    return True
