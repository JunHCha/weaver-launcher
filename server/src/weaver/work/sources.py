"""One Source's processing as a chain of worker jobs (ADR-054).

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
person), the stages (``summarize`` done, ``review`` waiting), the Source's
legacy ``runtime_source`` row (``done``) and the ``review.created`` event.
Nothing follows: the person decides next.

Failures keep the old loop's rules (``FAILURES``):

- ``ValueError`` (unsupported or damaged input, ``SpinnerError``) or an unknown
  Source: failed at once.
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
job is parked (stage ``held``/``failed``, ``runtime_source``
``waiting_llm``/``retry``); a final failure is recorded by ``on_exhausted`` in
the unit that fails the job (stage ``failed``, ``runtime_source`` ``failed``).
``runtime_source`` is kept alongside the stages until PR-7 so the ``sources``
commands and ``/api/sources`` keep working.
"""

import logging
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from weaver.archive import ArchiveIndex, ArchiveStore
from weaver.db.database import Database, UnitOfWork
from weaver.fabric import FabricStore
from weaver.jobs.queue import Job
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
    LlmInterrupted,
    MissingOutput,
    RateLimited,
    Refusal,
    SchemaMismatch,
    UsageLimited,
)
from weaver.llm.policy import Backlog, LlmPolicy, PolicyBlocked, Provenance
from weaver.loom.summary import Draft, SummaryDrafts
from weaver.loom.summary_state import SummaryJournal
from weaver.runtime.ledger import RuntimeLedger, Status
from weaver.runtime.progress import PipelineJournal, PipelinePublisher
from weaver.runtime.summary import SummaryCorrectionLedger
from weaver.schema import ReviewPackage, Source
from weaver.spinner import Spinner
from weaver.spinner.pipeline import SpinnerResults
from weaver.spinner.webex import WebexProvenanceStore
from weaver.tracking.llm import call_context
from weaver.tracking.stages import Stage, StageNotOpen, StageRuns
from weaver.webex.review_rule import (
    REVIEW,
    CorrectionCase,
    CorrectionReviewRule,
    ReviewDecision,
    ReviewEveryCorrection,
    SupersedeUnreviewedCorrections,
)

from .gate import SUBSCRIPTION_BACKENDS, LlmUnavailable, error_code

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
REVIEW_CREATED = "review.created"
SOURCE_INTERPRETED = "source.interpreted"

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
    "ValueError": "failed at once (PermanentJobError)",
    "InvalidJson/SchemaMismatch/MissingOutput/Refusal": "retry; failed at the 3rd",
    "Authentication/Budget/Credit/UsageLimited": "gate closed; held (gate)",
    "RateLimited (subscription CLI)": "gate closed; held (gate)",
    "RateLimited (API)": "retry with backoff; failed at the 20th attempt",
    "PolicyBlocked": "held (policy) while in the backlog",
    "other": "retry with backoff; failed at the 20th attempt",
}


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
    StageRuns(uow.conn, uow.clock).waiting(source_id, "interpret", job_id=queued.id)
    return queued.id


def needs_processing(conn_owner: UnitOfWork, source_id: str) -> bool:
    """Neither final (``runtime_source`` done/failed) nor already queued."""
    row = conn_owner.conn.execute(
        "SELECT"
        " EXISTS (SELECT 1 FROM runtime_source WHERE source_id = %(sid)s"
        "   AND status IN ('done', 'failed')) AS final,"
        " EXISTS (SELECT 1 FROM job WHERE source_id = %(sid)s"
        "   AND kind = ANY(%(kinds)s) AND state IN ('queued', 'running', 'held'))"
        "   AS queued",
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


def _error_class(job: Job) -> str | None:
    """The failure's exception type, as the old loop recorded it."""
    if not job.last_error:
        return None
    head, _, rest = job.last_error.partition(": ")
    if head in ("PermanentJobError", "RetryAt") and rest:
        head = rest.split(":", 1)[0]
    return head.strip() or None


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
            stages = StageRuns(uow.conn, uow.clock)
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
    ) -> None:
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
        stages = StageRuns(uow.conn, uow.clock)
        close_stage(stages, sid, "summarize", "done", job_id=job.id)
        if review:
            stages.waiting(sid, "review")
        self._runtime(uow, sid, "done", job)

    # ---- failures -------------------------------------------------------------------

    def on_exhausted(self, uow: UnitOfWork, job: Job) -> None:
        """The job failed for good: the stage and ``runtime_source`` say so."""
        sid = job.source_id or str(job.payload.get("source_id", ""))
        if not sid:
            return
        stage: Stage = "interpret" if job.kind == INTERPRET else "summarize"
        uow.lock_stores("runtime")
        code = _error_class(job) or "failed"
        stages = StageRuns(uow.conn, uow.clock)
        current = [run for run in stages.for_source(sid) if run.stage == stage]
        if not current or current[-1].state in ("waiting", "running", "held"):
            close_stage(stages, sid, stage, "failed", code=code, job_id=job.id)
        self._runtime(uow, sid, "failed", job, error_class=code)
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
        elif isinstance(error, ValueError | LookupError):
            return PermanentJobError(type(error).__name__)
        elif not isinstance(error, Exception):
            return error  # KeyboardInterrupt, SystemExit: the worker handles them
        run_after = now + timedelta(seconds=retry_delay(job.attempts))
        if job.attempts < job.max_attempts:
            self._observe(job, sid, stage, "retry", error, next_attempt=run_after)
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
        status: Status,
        error: BaseException,
        *,
        next_attempt: datetime | None = None,
    ) -> None:
        """Record a hold or retry (a small unit of its own; best effort)."""
        code = error_code(error)
        try:
            with self.database.uow() as uow:
                uow.lock_stores("runtime")
                stages = StageRuns(uow.conn, uow.clock)
                if status == "retry":
                    close_stage(stages, sid, stage, "failed", code=code, job_id=job.id)
                else:
                    hold_stage(stages, sid, stage, code)
                self._runtime(
                    uow,
                    sid,
                    status,
                    job,
                    error_class=type(error).__name__,
                    next_attempt=next_attempt,
                    spent=status == "retry",
                )
        except Exception as failure:
            logger.warning("source observation failed: %s", type(failure).__name__)

    def _runtime(
        self,
        uow: UnitOfWork,
        sid: str,
        status: Status,
        job: Job,
        *,
        error_class: str | None = None,
        next_attempt: datetime | None = None,
        spent: bool = True,
    ) -> None:
        RuntimeLedger(uow).record(
            sid,
            status,
            attempts=job.attempts if spent else max(job.attempts - 1, 0),
            contract_failures=self._contract_failures(job, conn=uow),
            error_class=error_class,
            next_attempt_at=next_attempt.timestamp() if next_attempt else None,
        )

    def _contract_failures(self, job: Job, *, conn: UnitOfWork | None = None) -> int:
        query = (
            "SELECT count(*) AS n FROM llm_call WHERE job_id = %s AND outcome = ANY(%s)"
        )
        params = (job.id, list(CONTRACT_CODES))
        if conn is not None:
            row = conn.conn.execute(query, params).fetchone()
        else:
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
