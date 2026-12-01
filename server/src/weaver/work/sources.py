"""One Source's processing as a chain of worker jobs (ADR-054).

Each handler first marks its stage ``running`` (``StageRuns.begin``, a small
Unit of Work of its own, with the job's ID and ``started_at``; a job the gate
or the policy released resumes its held attempt with its first start); a
Source a batch adopts is marked when it is adopted.

``source.interpret`` (lane ``llm`` for calls, which a long call may correct with
the LLM, ``default`` otherwise) runs Spinner, whose results are its own
idempotent checkpoints, then commits in one Unit of Work: the ``interpret``
stage done, the phone's progress item (received, organized), the next job
``source.summarize`` and its ``summarize`` stage waiting. Webex and text
Sources are parsed (and Webex provenance recorded) even while the LLM gate is
closed, as before.

``source.summarize`` (lane ``llm``) checks the LLM policy, applies the Webex
correction rule (``skip`` waits, ``supersede`` retires this Source's review),
then drafts the review package with the LLM outside any transaction and stores
in one Unit of Work: the package (unless revision 1 for this Source exists
already: a rerun never adds a second one), contact and source time, the
corrected call Script, the supersessions, the progress item (waiting for the
person), the stages (``summarize`` done, ``review`` waiting) and the
``review.created`` event.
Nothing follows: the person decides next.

Batching (subscription CLI backends only, as the old loop's backlog recovery):
when a ``source.summarize`` job is about to draft and ``llm.batch_summary_min_backlog``
is not 0, the gate is open and the day's batching is not paused (two whole
batch failures in a row pause it until local midnight), the handler looks at
the other ready ``source.summarize`` jobs (queued, due, not held) of the same
channel. A Source may join when it is not on the individual path
(``runtime_batch_fallback``), has no package yet, fits a single pass (no long
call), is a Webex correction only when the rule says ``review``, and passes the
policy. It reads at most ``BATCH_SCAN_LIMIT`` ready jobs and checks only as
many as the threshold and one batch need. With at least ``batch_min_backlog``
such Sources (this one included), the job adopts up to
``batch_max_sources - 1`` of them (``JobQueue.adopt``: they run under this job,
share its heartbeat and go back to the queue if it dies, fails or waits),
flags the rest of that channel's backlog so its leftovers batch with each other
(``BATCH_BACKLOG``, at least two), and makes one ``loom.summary_batch`` call
(one ``llm_call`` row, one daily slot). The commit stores every accepted
member's package, stages and progress item and completes
the adopted jobs in the same unit. Members the call rejected, and every
member after a contract violation or other failure of the whole call, go back
to the individual path for good; a limit or authentication error closes the
gate and every member waits for it.

Failures keep the old loop's rules (``FAILURES``):

- ``ValueError`` (unsupported or damaged input, ``SpinnerError``) or a Source
  missing from the archive (``SourceNotFound``): failed at once. Any other
  ``LookupError`` (a fault in the code, ``StageNotOpen``) is retried.
- LLM contract violations (``InvalidJson``, ``SchemaMismatch``,
  ``MissingOutput``, ``Refusal``): retried, failed once this job's
  ``llm_call`` rows hold ``MAX_CONTRACT_FAILURES`` of them.
- The gate (``LlmUnavailable``) and what closes it (authentication, budget,
  credit, allowance, subscription CLI rate limit): held for the gate, which
  spends no attempt; reopening the gate requeues it.
- ``PolicyBlocked``: held for the policy while the Source is in the policy
  backlog (only ``policy-backlog --resume`` releases it, and the rerun checks
  the policy again); a refusal that left no backlog row (a transient fault) is
  evaluated again after ``POLICY_RECHECK_SECONDS``.
- anything else (API rate limits, timeouts, OS errors, ...): retried after
  ``RETRY_BASE_SECONDS * 2^attempts`` (at most an hour), failed after
  ``MAX_ATTEMPTS`` attempts.

Holds and retries are recorded in their own small Unit of Work just before the
job is parked (stage ``held``, or ``failed`` with the error's code for a
retry); a final failure is recorded by ``on_exhausted`` in the unit that fails
the job (stage ``failed`` with the exception type, which also replaces the code
on an attempt the job's retry already closed). A retry's ``failed`` row is not final while its job is
queued again (``weaver.tracking.sources``).
"""

import logging
import re
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from datetime import UTC, timedelta, tzinfo
from pathlib import Path
from typing import Literal

from weaver.archive import ArchiveIndex, ArchiveStore, SourceNotFound
from weaver.db.database import Database, UnitOfWork
from weaver.events.topics import REVIEW_CREATED as REVIEW_CREATED
from weaver.events.topics import SOURCE_INTERPRETED as SOURCE_INTERPRETED
from weaver.fabric import FabricStore
from weaver.jobs.queue import Job, adopted_owner
from weaver.jobs.worker import (
    Commit,
    Defer,
    HoldJob,
    LlmGateClosed,
    PermanentJobError,
    RetryAt,
)
from weaver.llm.cli import cancel_cli_on_stop
from weaver.llm.errors import (
    AuthenticationError,
    BudgetExceeded,
    InsufficientCredit,
    InvalidJson,
    LlmError,
    LlmInterrupted,
    MissingOutput,
    RateLimited,
    Refusal,
    SchemaMismatch,
    UsageLimited,
)
from weaver.llm.policy import (
    Backlog,
    LlmPolicy,
    PolicyBlocked,
    Provenance,
    provenance_scope,
)
from weaver.loom.summary import Draft, SummaryDrafts
from weaver.loom.summary_batch import BatchItem, BatchSource, generate_batch
from weaver.loom.summary_state import SummaryJournal
from weaver.runtime.progress import PipelineJournal, PipelinePublisher
from weaver.runtime.summary import SummaryCorrectionLedger
from weaver.schema import ReviewPackage, Script, Source
from weaver.spinner import Spinner
from weaver.spinner.pipeline import SpinnerResults
from weaver.spinner.webex import WebexProvenanceStore
from weaver.tracking.llm import call_context
from weaver.tracking.sources import final_row, unfinished_job
from weaver.tracking.stages import Stage, StageNotOpen, StageRun, StageRuns
from weaver.webex.review_rule import (
    REVIEW,
    CorrectionCase,
    CorrectionReviewRule,
    ReviewDecision,
    ReviewEveryCorrection,
    SupersedeUnreviewedCorrections,
)

from .batch_state import BatchState
from .gate import SUBSCRIPTION_BACKENDS, LlmUnavailable, error_code, gate_is_open

logger = logging.getLogger("weaver.runtime")

INTERPRET = "source.interpret"
SUMMARIZE = "source.summarize"
SOURCE_KINDS = (INTERPRET, SUMMARIZE)
MAX_ATTEMPTS = 20
MAX_CONTRACT_FAILURES = 3
RETRY_BASE_SECONDS = 5.0
MAX_RETRY_SECONDS = 3600.0
POLICY_RECHECK_SECONDS = 60.0
SKIP_RECHECK_SECONDS = 60.0
#: Payload flag of a ``source.summarize`` job left over from a batched backlog.
BATCH_BACKLOG = "batch_backlog"
#: Ready siblings one ``source.summarize`` job looks at for a batch.
BATCH_SCAN_LIMIT = 200
BATCH_PURPOSE = "loom.summary_batch"

CONTRACT = (InvalidJson, SchemaMismatch, MissingOutput, Refusal)
CONTRACT_CODES = tuple(error.code for error in CONTRACT)
#: Errors after which the gate is closed (by ``GatedLlm``) and the job waits.
GATE_CLOSING = (
    LlmUnavailable,
    AuthenticationError,
    BudgetExceeded,
    InsufficientCredit,
    UsageLimited,
)
#: What the old loop did with each failure, and what the job does now.
FAILURES: dict[str, str] = {
    "ValueError/SourceNotFound": "failed at once (PermanentJobError)",
    "InvalidJson/SchemaMismatch/MissingOutput/Refusal": "retry; failed at the 3rd",
    "Authentication/Budget/Credit/UsageLimited": "gate closed; held (gate)",
    "RateLimited (subscription CLI)": "gate closed; held (gate)",
    "RateLimited (API)": "retry with backoff; failed at the 20th attempt",
    "PolicyBlocked": "held (policy) while in the backlog",
    "other": "retry with backoff; failed at the 20th attempt",
}


@dataclass(frozen=True)
class _Member:
    """One Source of a summary batch: its job, input and correction decision."""

    job: Job
    source: Source
    prepared: BatchSource
    decision: ReviewDecision


def lane_for(channel: str | None) -> Literal["llm", "default"]:
    """Calls may be corrected by the LLM while interpreted; nothing else is."""
    return "llm" if channel == "call" else "default"


def retry_delay(attempts: int) -> float:
    return min(RETRY_BASE_SECONDS * 2.0 ** min(attempts, 20), MAX_RETRY_SECONDS)


def enqueue_interpret(uow: UnitOfWork, source_id: str, channel: str | None) -> int:
    """Register ``source.interpret`` (once while one is unfinished)."""
    queued = uow.jobs.enqueue(
        INTERPRET,
        lane=lane_for(channel),
        payload={"source_id": source_id},
        source_id=source_id,
        max_attempts=MAX_ATTEMPTS,
        dedupe_key=f"interpret:{source_id}",
    )
    StageRuns(uow).waiting(source_id, "interpret", job_id=queued.id)
    return queued.id


def needs_processing(conn_owner: UnitOfWork, source_id: str) -> bool:
    """Neither final (``weaver.tracking.sources``) nor already queued."""
    row = conn_owner.conn.execute(
        f"SELECT {final_row('%(sid)s')} AS final,"
        f" {unfinished_job('%(sid)s', '%(kinds)s')} AS queued",
        {"sid": source_id, "kinds": list(SOURCE_KINDS)},
    ).fetchone()
    assert row is not None
    return not row["final"] and not row["queued"]


def close_stage(
    stages: StageRuns,
    source_id: str,
    stage: Stage,
    state: Literal["done", "failed"],
    *,
    code: str | None = None,
    job_id: int | None = None,
) -> None:
    """Close the stage's open attempt, or record a closed attempt of its own."""
    try:
        if state == "done":
            stages.done(source_id, stage)
        else:
            stages.failed(source_id, stage, code=code or "failed")
    except StageNotOpen:
        stages.start(source_id, stage, job_id=job_id)
        close_stage(stages, source_id, stage, state, code=code)


def hold_stage(stages: StageRuns, source_id: str, stage: Stage, code: str) -> None:
    try:
        stages.held(source_id, stage, code=code)
    except StageNotOpen:
        stages.waiting(source_id, stage)
        stages.held(source_id, stage, code=code)


#: ``Worker`` prefixes the error of a job failed without its on_exhausted.
_ABANDONED = re.compile(r"^on_exhausted failed \d+ times; failed without it: ")


def _error_class(job: Job) -> str | None:
    """The failure's exception type, as the old loop recorded it."""
    if not job.last_error:
        return None
    text = _ABANDONED.sub("", job.last_error)
    head, _, rest = text.partition(": ")
    if head in ("PermanentJobError", "RetryAt") and rest:
        head = rest.split(":", 1)[0]
    return head.strip() or None


def exhausted_code(job: Job) -> str:
    """The error code of a job's final failure: its exception type."""
    return _error_class(job) or "failed"


def mislabeled(run: StageRun, job: Job) -> bool:
    """``run`` is the job's own attempt closed by a retry (the retry's code)
    although the job has failed for good."""
    return (
        run.state == "failed"
        and run.job_id == job.id
        and run.error_code != exhausted_code(job)
    )


@dataclass
class SourceWork:
    """Handlers of the Source chain, over the worker's stores and gated LLM."""

    database: Database
    archive: ArchiveStore
    spinner: Spinner
    drafts: SummaryDrafts
    state_root: Path
    backend: str
    policy: LlmPolicy | None = None
    webex: WebexProvenanceStore | None = None
    correction_rule: CorrectionReviewRule | None = None
    failure_limit: int = 5
    stop: threading.Event | None = None
    #: Summary batching (subscription CLI only): ``llm.batch_summary_*``.
    batch_min_backlog: int = 0
    batch_max_sources: int = 5
    timezone: tzinfo = field(default=UTC)

    def __post_init__(self) -> None:
        if self.correction_rule is None:
            # Option A (user decision 2026-11-22) whenever the review journal
            # and Webex provenance are available; otherwise the baseline.
            self.correction_rule = (
                SupersedeUnreviewedCorrections(
                    SummaryCorrectionLedger(self.webex, self.drafts.state)
                )
                if self.webex is not None and self.drafts is not None
                else ReviewEveryCorrection()
            )

    # ---- handlers ---------------------------------------------------------------

    def interpret(self, job: Job) -> Commit:
        sid = self._source_id(job)
        try:
            self._begin(job, sid, "interpret")
            with self._stoppable(), call_context(source_id=sid, stage="interpret"):
                source = self.archive.get(sid)
                self.spinner.spin(source)
        except BaseException as error:
            raise self._classify(job, sid, "interpret", error) from error

        def commit(uow: UnitOfWork) -> None:
            uow.lock_stores("pipeline", "runtime")
            progress = self._progress(uow)
            progress.begin(source)
            progress.organized(source)
            stages = StageRuns(uow)
            close_stage(stages, sid, "interpret", "done", job_id=job.id)
            queued = uow.jobs.enqueue(
                SUMMARIZE,
                lane="llm",
                payload={"source_id": sid},
                source_id=sid,
                max_attempts=MAX_ATTEMPTS,
                dedupe_key=f"summarize:{sid}",
            )
            stages.waiting(sid, "summarize", job_id=queued.id)
            uow.publish(SOURCE_INTERPRETED, subject_id=sid)

        return commit

    def summarize(self, job: Job) -> Commit:
        sid = self._source_id(job)
        try:
            self._begin(job, sid, "summarize")
            with self._stoppable(), call_context(source_id=sid, stage="summarize"):
                return self._summarize(job, sid)
        except BaseException as error:
            raise self._classify(job, sid, "summarize", error) from error

    def _summarize(self, job: Job, sid: str) -> Commit:
        source = self.archive.get(sid)
        if self.policy is None:
            if source.channel == "webex":
                raise PolicyBlocked()  # fail closed without a policy gate
        else:
            # Checked even while the gate is closed, so a later reopening can
            # never silently release a Source the policy holds.
            self.policy.check(Provenance(frozenset({sid})))
        decision = self._decision(source)
        if decision.action == "skip":
            # No page now, never final: the rule is asked again.
            raise Defer(
                self.database.clock() + timedelta(seconds=SKIP_RECHECK_SECONDS),
                "correction rule: skip",
            )
        journal = self.drafts.state
        if decision.action == "supersede" and not journal.review_received(sid):
            by = decision.superseded_by or sid
            return partial_commit(self._commit_superseded, job, source, by)
        existing = self._first_revision(journal, sid)
        if existing is not None:
            return partial_commit(
                self._commit_package, job, source, decision, existing, None
            )
        batched = self._batch(job, source, decision)
        if batched is not None:
            return batched
        script = self.spinner.spin(source)
        # Short calls are corrected inside the summary call; long ones already
        # were (Spinner's revision), so only the former passes its Script.
        revised = source.channel == "call" and self.spinner.was_revised(source)
        draft = self.drafts.draft(
            sid,
            script.text,
            source.hints.counterpart,
            source_type=source.channel,
            source_occurred_at=source.occurred_at or source.captured_at,
            source_time_is_fallback=source.occurred_at is None,
            call=script if source.channel == "call" and not revised else None,
            revised=revised,
            title_suffix=self._review_suffix(source),
        )
        return partial_commit(
            self._commit_package, job, source, decision, draft.package, draft
        )

    # ---- commits ------------------------------------------------------------------

    def _commit_package(
        self,
        job: Job,
        source: Source,
        decision: ReviewDecision,
        package: ReviewPackage,
        draft: Draft | None,
        uow: UnitOfWork,
        *,
        call_job_id: int | None = None,
    ) -> None:
        """Store the package (see the module docstring). Revision 1 records
        the summary call that drafted it: one of this job's calls, or of
        ``call_job_id`` (the batch job, for an adopted member)."""
        sid = source.source_id
        uow.lock_stores("pipeline", "runtime", "spinner", "summary")
        journal = SummaryJournal(uow)
        created = False
        if draft is not None:
            existing = self._first_revision(journal, sid)
            if existing is None:
                if draft.corrected is not None:
                    self.spinner.save_revised(
                        source, draft.corrected, results=SpinnerResults(uow)
                    )
                draft.save_to(journal)
                journal.link_summary_call(
                    package.package_id, package.revision, call_job_id or job.id
                )
                created = True
            else:
                package = existing  # a rerun after a commit: keep the first one
        review = journal.review(package.package_id, 1)
        if review is None or review.stage != "APPLIED":
            self._progress(uow).observe_package(package)
        for old in decision.supersedes:
            # One that already received a Verdict is kept; the rest still go.
            journal._supersede(old, sid)
        self._finish(uow, job, sid)
        if created:
            uow.publish(
                REVIEW_CREATED,
                subject_id=package.package_id,
                payload={"source_id": sid, "revision": package.revision},
            )

    def _commit_superseded(
        self, job: Job, source: Source, by: str, uow: UnitOfWork
    ) -> None:
        uow.lock_stores("pipeline", "runtime", "summary")
        if not SummaryJournal(uow)._supersede(source.source_id, by):
            # A Verdict arrived meanwhile: it stays a normal review.
            raise Defer(uow.clock(), "verdict received; review it normally")
        self._finish(uow, job, source.source_id, review=False)

    def _finish(
        self, uow: UnitOfWork, job: Job, sid: str, *, review: bool = True
    ) -> None:
        stages = StageRuns(uow)
        close_stage(stages, sid, "summarize", "done", job_id=job.id)
        if review:
            stages.waiting(sid, "review")

    # ---- batching -------------------------------------------------------------------

    def _batch(
        self, job: Job, source: Source, decision: ReviewDecision
    ) -> Commit | None:
        """One summary call for this Source and its ready siblings, or None
        (the Source takes the individual path; see the module docstring)."""
        if job.locked_by is None or not self._batching():
            return None
        ledger = BatchState(self.database)
        excluded = ledger.batch_fallback_ids()
        summarized = {p.source_id for p in self.drafts.state.first_revisions()}
        if source.source_id in excluded:
            return None
        own = self._prepare(source, decision, summarized)
        if own is None:
            return None
        # A Source left over from a backlog that reached the threshold batches
        # with any other leftover, as the old loop's chunks did.
        threshold = max(
            2, 2 if job.payload.get(BATCH_BACKLOG) else self.batch_min_backlog
        )
        size = self.batch_max_sources - 1  # siblings; _batching needs >= 2
        # Prepared (parsed, policy-checked) siblings: only as many as the
        # threshold and one batch need. Past that, the rest of the same
        # channel's backlog is only looked up (no parsing) to be flagged.
        wanted = max(threshold - 1, size)
        candidates: list[_Member] = []
        rest: list[int] = []
        for sibling in self._ready_siblings(job):
            sid = sibling.source_id
            if (
                sid is None
                or sid in excluded
                or sid in summarized
                or sid == source.source_id
            ):
                continue
            try:
                other = self.archive.get(sid)
                if other.channel != source.channel:
                    continue
                if len(candidates) >= wanted:
                    rest.append(sibling.id)
                    continue
                other_decision = self._decision(other)
            except Exception as error:
                logger.warning(
                    "batch preparation failed source=%s reason=%s",
                    sid,
                    type(error).__name__,
                )
                continue  # its own job reports the error
            prepared = self._prepare(other, other_decision, summarized)
            if prepared is not None:
                candidates.append(_Member(sibling, other, prepared, other_decision))
        if 1 + len(candidates) < threshold:
            return None
        chosen = candidates[:size]
        rest = [m.job.id for m in candidates[size:]] + rest
        with self.database.uow() as uow:
            adopted = {
                adopted.id: adopted
                for adopted in uow.jobs.adopt(
                    job.id, job.locked_by, SUMMARIZE, [m.job.id for m in chosen]
                )
            }
            if adopted and rest:
                uow.jobs.annotate(rest, {BATCH_BACKLOG: True})
            stages = StageRuns(uow)
            for m in chosen:
                if m.job.id not in adopted or m.job.source_id is None:
                    continue
                try:  # an observation: never what fails the adoption
                    with uow.savepoint():
                        stages.begin(m.job.source_id, "summarize", job_id=m.job.id)
                except Exception as failure:
                    logger.warning(
                        "source stage start failed: %s", type(failure).__name__
                    )
        if not adopted:
            return None
        members = [_Member(job, source, own, decision)] + [
            replace(m, job=adopted[m.job.id]) for m in chosen if m.job.id in adopted
        ]
        # If this raises, the worker hands the adopted jobs back before it
        # settles this one (Worker._execute).
        return self._run_batch(job, members, ledger)

    def _run_batch(
        self, job: Job, members: list["_Member"], ledger: BatchState
    ) -> Commit | None:
        ids = frozenset(m.source.source_id for m in members)
        siblings = members[1:]
        try:
            result = generate_batch(
                self.drafts.llm, self.drafts.context, [m.prepared for m in members]
            )
        except PolicyBlocked:
            logger.warning("batch blocked count=%d reason=policy_blocked", len(ids))
            for sid in sorted(ids):
                ledger.mark_batch_fallback(sid)
            self._release(job)
            return None
        except GATE_CLOSING + (RateLimited,) as error:
            # The gate closed (by GatedLlm); every member waits for it.
            for m in siblings:
                self._observe(
                    m.job, m.source.source_id, "summarize", "waiting_llm", error
                )
            raise
        except (LlmError, OSError, ValueError) as error:
            if self.stop is not None and self.stop.is_set():
                # A call cut short by the stop is not the batch's failure:
                # nothing is counted and the job runs again after the restart.
                raise LlmInterrupted() from error
            ledger.record_batch_result(self._day(), ids, whole_failure=True)
            logger.warning(
                "batch failed count=%d reason=%s", len(ids), type(error).__name__
            )
            self._release(job)
            return None
        # Until each one commits, every member stays on the individual path
        # (a crash before the commit never batches the same Sources again).
        ledger.record_batch_result(
            self._day(),
            result.failed,
            whole_failure=result.whole_failure,
            pending=ids,
        )
        drafts: dict[str, Draft] = {}
        for m in members:
            response = result.accepted.get(m.source.source_id)
            if response is None:
                continue
            try:
                drafts[m.source.source_id] = self._batch_draft(m, response)
            except Exception as error:
                logger.warning(
                    "batch save failed source=%s reason=%s",
                    m.source.source_id,
                    type(error).__name__,
                )
        accepted = [m for m in siblings if m.source.source_id in drafts]
        rejected = [m.job.id for m in siblings if m.source.source_id not in drafts]
        if rejected:
            self._release(job, rejected)
        sid = members[0].source.source_id
        if sid in drafts:
            own = drafts[sid]

            def commit(uow: UnitOfWork) -> None:
                self._commit_package(
                    job, members[0].source, members[0].decision, own.package, own, uow
                )
                BatchState(uow).clear_batch_fallback(frozenset({sid}))
                self._commit_members(job, accepted, drafts, uow)

            return commit
        # This Source failed in the batch: store the others now, then take
        # the individual path.
        if accepted:
            try:
                with self.database.uow() as uow:
                    self._commit_members(job, accepted, drafts, uow)
            except Exception as error:
                logger.warning("batch commit failed: %s", type(error).__name__)
                self._release(job)
        return None

    def _commit_members(
        self,
        job: Job,
        members: list["_Member"],
        drafts: dict[str, Draft],
        uow: UnitOfWork,
    ) -> None:
        """Store adopted siblings' packages and finish their jobs (one savepoint
        each: a member that cannot be stored goes back to the queue).

        Job rows are locked by ascending id, before the adopting job's own
        (completed after this), as ``JobQueue.heartbeat`` locks them. Each
        savepoint completes the job first, so a sibling reclaimed meanwhile
        (``LostJob``) stores nothing, and a rolled-back savepoint drops its
        ``review.created`` event with its package.
        """
        assert job.locked_by is not None
        owner = adopted_owner(job.locked_by, job.id)
        uow.lock_stores("pipeline", "runtime", "spinner", "summary")
        for m in sorted(members, key=lambda member: member.job.id):
            sid = m.source.source_id
            draft = drafts[sid]
            try:
                with uow.savepoint():
                    uow.jobs.complete(m.job.id, owner)
                    self._commit_package(
                        m.job,
                        m.source,
                        m.decision,
                        draft.package,
                        draft,
                        uow,
                        call_job_id=job.id,
                    )
                    BatchState(uow).clear_batch_fallback(frozenset({sid}))
            except Exception as error:
                # Reclaimed meanwhile (LostJob) or not storable: it runs alone.
                logger.warning(
                    "batch save failed source=%s reason=%s", sid, type(error).__name__
                )
                uow.jobs.release_adopted(job.id, job.locked_by, [m.job.id])

    def _batch_draft(self, member: "_Member", response: BatchItem) -> Draft:
        source = member.source
        script = self.spinner.spin(source)
        source_text = script.text
        corrected: list[Script] = []
        if member.prepared.call is not None:
            source_text = SummaryDrafts._apply_revision(
                script, response, corrected.append, source_text
            )
        draft = self.drafts.build_response(
            source.source_id,
            source_text,
            response,
            source.hints.counterpart,
            source_type=source.channel,
            source_occurred_at=source.occurred_at or source.captured_at,
            source_time_is_fallback=source.occurred_at is None,
            title_suffix=self._review_suffix(source),
        )
        return replace(draft, corrected=corrected[0] if corrected else None)

    def _batching(self) -> bool:
        if (
            self.backend not in SUBSCRIPTION_BACKENDS
            or self.batch_min_backlog <= 0
            or self.batch_max_sources < 2
            or self.policy is None
        ):
            return False
        try:
            return gate_is_open(self.database) and not BatchState(
                self.database
            ).batch_paused(self._day())
        except Exception as error:
            logger.warning("batch check failed: %s", type(error).__name__)
            return False

    def _prepare(
        self, source: Source, decision: ReviewDecision, summarized: set[str]
    ) -> BatchSource | None:
        """Whether ``source`` may join a batch, checked locally (no LLM call)."""
        assert self.policy is not None
        try:
            if source.source_id in summarized:
                return None
            if source.channel == "webex" and decision.action != "review":
                return None
            # Webex parsing records the private Space provenance the policy reads.
            script = self.spinner.parse_for_batch(source)
            if len(script.text) > self.drafts.revision_threshold:
                return None  # a long call is revised and summarized on its own
            candidates = self.drafts.context.candidates(
                script.text, source.hints.counterpart
            )
            with provenance_scope(
                [source.source_id],
                shared=any(entry.source != "contact" for entry in candidates),
                requester=source.source_id,
            ):
                self.policy.prepare("", "")
            return BatchSource(
                source.source_id,
                script.text,
                source.hints.counterpart,
                script if source.channel == "call" else None,
            )
        except (PolicyBlocked, ValueError, OSError) as error:
            logger.warning(
                "batch ineligible source=%s reason=%s",
                source.source_id,
                type(error).__name__,
            )
            return None

    def _ready_siblings(self, job: Job) -> list[Job]:
        """Ready ``source.summarize`` jobs other than ``job``, oldest first
        (at most ``BATCH_SCAN_LIMIT``: one job never reads a whole backlog)."""
        with self.database.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM job WHERE kind = %s AND state = 'queued'"
                " AND run_after <= %s AND id <> %s ORDER BY run_after, id LIMIT %s",
                (SUMMARIZE, self.database.clock(), job.id, BATCH_SCAN_LIMIT),
            ).fetchall()
        return [Job(**row) for row in rows]

    def _release(self, job: Job, ids: list[int] | None = None) -> None:
        """Hand adopted siblings back to the queue (best effort: otherwise
        they go stale with this job's heartbeat and are reclaimed)."""
        if job.locked_by is None:
            return
        try:
            with self.database.uow() as uow:
                uow.jobs.release_adopted(job.id, job.locked_by, ids)
        except Exception as error:
            logger.warning("batch release failed: %s", type(error).__name__)

    def _day(self) -> str:
        return self.database.clock().astimezone(self.timezone).date().isoformat()

    # ---- failures -------------------------------------------------------------------

    def on_exhausted(self, uow: UnitOfWork, job: Job) -> None:
        """The job failed for good: its stage says so."""
        sid = job.source_id or str(job.payload.get("source_id", ""))
        if not sid:
            return
        stage: Stage = "interpret" if job.kind == INTERPRET else "summarize"
        uow.lock_stores("runtime")
        code = exhausted_code(job)
        stages = StageRuns(uow)
        current = [run for run in stages.for_source(sid) if run.stage == stage]
        if not current or current[-1].state in ("waiting", "running", "held"):
            close_stage(stages, sid, stage, "failed", code=code, job_id=job.id)
        elif mislabeled(current[-1], job):
            # The last attempt never marked its start, so its job's previous
            # retry closed the attempt: the final failure names the error type.
            stages.recode(sid, stage, code=code)
        logger.warning(
            "source failed after %d attempts: %s %s", job.attempts, sid, code
        )

    def _classify(
        self, job: Job, sid: str, stage: Stage, error: BaseException
    ) -> BaseException:
        """The job outcome for ``error``, after recording holds and retries."""
        if isinstance(error, Defer | HoldJob | PermanentJobError | RetryAt):
            return error
        now = self.database.clock()
        if isinstance(error, LlmInterrupted):
            # The worker is stopping: not a failed attempt, nothing recorded.
            return Defer(now, "interrupted by stop")
        if isinstance(error, PolicyBlocked):
            if self._policy_held(sid):
                self._observe(job, sid, stage, "waiting_llm", error)
                return HoldJob("policy_blocked", reason="policy")
            # Refused without a backlog row (a transient fault): ask again.
            return Defer(
                now + timedelta(seconds=POLICY_RECHECK_SECONDS), "policy recheck"
            )
        if isinstance(error, GATE_CLOSING) or (
            isinstance(error, RateLimited) and self.backend in SUBSCRIPTION_BACKENDS
        ):
            self._observe(job, sid, stage, "waiting_llm", error)
            return LlmGateClosed(error_code(error))
        if isinstance(error, CONTRACT):
            if self._contract_failures(job) >= MAX_CONTRACT_FAILURES:
                return PermanentJobError(type(error).__name__)
        elif isinstance(error, ValueError | SourceNotFound):
            # Other LookupErrors (a code fault, StageNotOpen) are retried.
            return PermanentJobError(type(error).__name__)
        elif not isinstance(error, Exception):
            return error  # KeyboardInterrupt, SystemExit: the worker handles them
        run_after = now + timedelta(seconds=retry_delay(job.attempts))
        if job.attempts < job.max_attempts:
            self._observe(job, sid, stage, "retry", error)
            logger.warning(
                "source retry in %.0fs: %s %s",
                retry_delay(job.attempts),
                sid,
                type(error).__name__,
            )
        return RetryAt(run_after, type(error).__name__)

    def _observe(
        self,
        job: Job,
        sid: str,
        stage: Stage,
        status: Literal["retry", "waiting_llm"],
        error: BaseException,
    ) -> None:
        """Record a hold or retry (a small unit of its own; best effort)."""
        code = error_code(error)
        try:
            with self.database.uow() as uow:
                uow.lock_stores("runtime")
                stages = StageRuns(uow)
                if status == "retry":
                    close_stage(stages, sid, stage, "failed", code=code, job_id=job.id)
                else:
                    hold_stage(stages, sid, stage, code)
        except Exception as failure:
            logger.warning("source observation failed: %s", type(failure).__name__)

    def _contract_failures(self, job: Job) -> int:
        # A failed batch call is the batch's failure, not this Source's: the
        # Source goes on alone with its allowance intact (as before).
        query = (
            "SELECT count(*) AS n FROM llm_call WHERE job_id = %s"
            " AND outcome = ANY(%s) AND purpose NOT LIKE %s"
        )
        params = (job.id, list(CONTRACT_CODES), BATCH_PURPOSE + "%")
        with self.database.connection() as read:
            row = read.execute(query, params).fetchone()
        assert row is not None
        return int(row["n"])

    def _policy_held(self, sid: str) -> bool:
        backlog: Backlog | None = self.policy.backlog if self.policy else None
        if backlog is None:
            return True  # fail closed: only an explicit resume releases it
        try:
            return backlog.pending(frozenset({sid}))
        except Exception:
            return False

    # ---- helpers --------------------------------------------------------------------

    def _begin(self, job: Job, sid: str, stage: Stage) -> None:
        """Mark the stage running for this job (a small unit of its own; an
        observation, as ``_observe``: the commit closes the stage either way)."""
        try:
            with self.database.uow() as uow:
                StageRuns(uow).begin(sid, stage, job_id=job.id)
        except Exception as failure:
            logger.warning("source stage start failed: %s", type(failure).__name__)

    def _source_id(self, job: Job) -> str:
        sid = job.source_id or job.payload.get("source_id")
        if not isinstance(sid, str) or not sid:
            raise PermanentJobError("job has no source_id")
        return sid

    def _stoppable(self) -> AbstractContextManager[None]:
        """A subscription CLI call is cancelled when the worker stops."""
        return cancel_cli_on_stop(self.stop or threading.Event())

    def _progress(self, uow: UnitOfWork) -> PipelinePublisher:
        return PipelinePublisher(
            PipelineJournal(uow, failure_limit=self.failure_limit),
            ArchiveIndex(uow),
            SummaryJournal(uow),
            FabricStore(uow),
        )

    @staticmethod
    def _first_revision(journal: SummaryJournal, sid: str) -> ReviewPackage | None:
        return next((p for p in journal.first_revisions() if p.source_id == sid), None)

    def _decision(self, source: Source) -> ReviewDecision:
        if source.channel != "webex" or self.webex is None:
            return REVIEW
        value = self.webex.get(source.source_id)
        if value is None or value.revision == 0:
            return REVIEW
        assert self.correction_rule is not None
        return self.correction_rule.decide(
            CorrectionCase(
                source_id=source.source_id,
                space_id=value.space_id,
                day=value.day,
                part=value.part,
                revision=value.revision,
                corrects_capture_id=value.corrects_capture_id,
            )
        )

    def _review_suffix(self, source: Source) -> str:
        value = self.webex.get(source.source_id) if self.webex is not None else None
        if value is None:
            return ""
        suffix = ""
        if value.part_count > 1:
            suffix += f" ({value.part + 1}/{value.part_count})"
        if value.revision > 0:
            suffix += f" 정정 {value.revision}"
        return suffix


def partial_commit(function: Callable[..., None], *args: object) -> Commit:
    def commit(uow: UnitOfWork) -> None:
        function(*args, uow)

    return commit
