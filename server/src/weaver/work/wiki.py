"""``wiki.compile``: the Wiki's one pass as a job of lane ``wiki`` (ADR-054).

Registered by every Unit of Work that writes the Fabric (``weaver.work.
followups``), every ``[wiki] interval_seconds`` and daily at 00:01 in the Wiki's
timezone (date-dependent pages change with the date alone); all share the
dedupe key ``wiki.compile``, so at most one is queued or running. The lane runs
one job at a time and the worker is single, which replaces the compiler's
``wiki-*.lock`` file locks; offline commands that write the Wiki
(``wiki-rebind``, ``wiki-migrate --apply``) require the worker to be stopped.

A pass first writes the summary files of applied reviews that lack one (a
process that died between an approval's commit and its file), then runs
``WikiJob.run`` unchanged: its consumers keep their own transactions; they are
not one Unit of Work. A registration that arrives while it runs is merged into
it, so when the Fabric head moved during the pass it runs once more. Then the
progress items of the Sources whose ``wiki`` stage waited when it started get
their published pages and the stage is done, unless the pass was refused by the
policy or left a page a person is editing unwritten: then the stage keeps
waiting for a later pass. With the Wiki disabled no approval opens the stage.

What the old loop's Wiki task did on failure, now in job states:

- the CLI's daily Wiki pause (``wiki_available``) or a used-up timeout allowance
  (``WikiTimeoutBudgetExceeded``): deferred to the next local midnight;
- ``LlmTimeout``: deferred ``interval * 2^n`` (at most an hour), ``n`` the
  Wiki calls that timed out in a row in ``llm_call`` (a success resets it);
- a person editing a page (``HumanEditPending``, handled inside the pass): the
  next pass runs when the page settles if that is sooner than the schedule;
- the gate (closed, or an error that closes it): held for the gate. An API
  backend's rate limit closes the gate here for 5 minutes doubling up to an
  hour, the doubling counted from ``llm_call`` like the subscription CLI's in
  ``GatedLlm`` (the old loop counted only the Wiki's in memory);
- ``PolicyBlocked``: logged, the ``wiki`` stage keeps waiting; the next
  registration runs it again.
"""

import logging
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from pathlib import Path

from weaver.db.database import Database
from weaver.fabric import FabricStore
from weaver.jobs.queue import Job
from weaver.jobs.worker import Defer, LlmGateClosed
from weaver.llm.cli import cancel_cli_on_stop
from weaver.llm.errors import (
    LlmInterrupted,
    LlmTimeout,
    RateLimited,
    WikiTimeoutBudgetExceeded,
)
from weaver.llm.policy import PolicyBlocked
from weaver.loom.summary_review import restore_summaries
from weaver.loom.summary_state import SummaryJournal
from weaver.runtime.progress import PipelinePublisher
from weaver.runtime.wiki import WikiJob
from weaver.tracking.llm import LlmCalls, call_context
from weaver.tracking.stages import StageRuns

from .gate import close_gate, error_code, rate_backoff
from .sources import GATE_CLOSING, close_stage

logger = logging.getLogger("weaver.runtime")

MAX_WIKI_BACKOFF_SECONDS = 3600.0


def next_midnight(moment: datetime, zone: tzinfo | None) -> datetime:
    """The next local midnight after ``moment`` (``zone`` None: the process's)."""
    local = moment.astimezone(zone)
    day = (local + timedelta(days=1)).date()
    return datetime.combine(day, datetime.min.time(), local.tzinfo)


@dataclass
class WikiWork:
    """``wiki.compile`` over the worker's ``WikiJob`` (None: Wiki disabled)."""

    database: Database
    wiki: WikiJob | None
    fabric: FabricStore
    progress: PipelinePublisher | None
    summaries: Path
    interval: float
    subscription: bool
    available: Callable[[], bool] | None = None
    #: The CLI ledger's day is the process's local day.
    day_zone: tzinfo | None = None
    stop: threading.Event | None = None

    def compile(self, job: Job) -> None:
        # Summary files first: a crash between an approval's commit and its file.
        self._restore()
        if self.wiki is None:
            return  # disabled: registrations complete without a pass
        now = self.database.clock()
        if self.available is not None and not self.available():
            raise Defer(next_midnight(now, self.day_zone), "wiki paused today")
        waiting = self._waiting_sources()
        head = self.fabric.head()
        try:
            with self._stoppable(), call_context(stage="wiki"):
                self.wiki.run()
                if self.fabric.head() != head:
                    self.wiki.run()  # an approval committed during the pass
        except LlmInterrupted:
            raise Defer(now, "interrupted by stop") from None
        except LlmTimeout:
            delay = min(
                self.interval * 2.0 ** min(self._timeouts_in_a_row(), 20),
                MAX_WIKI_BACKOFF_SECONDS,
            )
            logger.warning("Wiki timeout; retry in %.0fs", delay)
            raise Defer(now + timedelta(seconds=delay), "wiki timeout") from None
        except WikiTimeoutBudgetExceeded:
            # The CLI guard logs once per day, before reserving a call.
            raise Defer(
                next_midnight(now, self.day_zone), "wiki timeout allowance used"
            ) from None
        except PolicyBlocked:
            logger.warning("maintenance waiting: wiki policy_blocked")
            return  # the Wiki was not updated: the stage keeps waiting
        except RateLimited as error:
            if not self.subscription:
                # A subscription CLI rate limit closed the gate in GatedLlm.
                close_gate(self.database, error_code(error), self._rate_backoff())
            raise LlmGateClosed(error_code(error)) from None
        except GATE_CLOSING as error:
            raise LlmGateClosed(error_code(error)) from None
        if not self.wiki.deferred():
            self._finish(waiting)
        ready = self._settles_at()
        if ready is not None and now < ready < now + timedelta(seconds=self.interval):
            raise Defer(ready, "a page is being edited")

    # ---- after a pass -------------------------------------------------------------

    def _finish(self, sources: list[str]) -> None:
        """Link the published pages, then close the ``wiki`` stage (best effort:
        ``pipeline.reconcile`` links pages again)."""
        if self.progress is not None:
            for source_id in sources:
                try:
                    self.progress.link_pages(source_id)
                except Exception as error:
                    logger.warning(
                        "pipeline pages unavailable: %s %s",
                        source_id,
                        type(error).__name__,
                    )
        if not sources:
            return
        with self.database.uow() as uow:
            stages = StageRuns(uow.conn, uow.clock)
            for source_id in sources:
                close_stage(stages, source_id, "wiki", "done")

    def _waiting_sources(self) -> list[str]:
        with self.database.connection() as conn:
            rows = conn.execute(
                "SELECT source_id FROM (SELECT DISTINCT ON (source_id) source_id,"
                " state FROM pipeline_stage_run WHERE stage = 'wiki'"
                " ORDER BY source_id, attempt DESC) latest"
                " WHERE state IN ('waiting', 'running', 'held') ORDER BY source_id"
            ).fetchall()
        return [str(row["source_id"]) for row in rows]

    def _settles_at(self) -> datetime | None:
        assert self.wiki is not None
        ready = self.wiki.settles_at()
        if ready is None:
            return None
        return datetime.fromtimestamp(ready).astimezone()

    # ---- helpers --------------------------------------------------------------------

    def _restore(self) -> None:
        try:
            restore_summaries(SummaryJournal(self.database), self.summaries)
        except Exception as error:
            logger.error("summary file repair failed: %s", type(error).__name__)

    def _timeouts_in_a_row(self) -> int:
        """Wiki calls that timed out since its last call with another outcome."""
        with self.database.connection() as conn:
            rows = conn.execute(
                "SELECT outcome FROM llm_call WHERE stage = 'wiki'"
                " AND outcome NOT IN ('pending', 'abandoned')"
                " ORDER BY id DESC LIMIT 21"
            ).fetchall()
        count = 0
        for row in rows:
            if row["outcome"] != "timeout":
                break
            count += 1
        return max(count, 1)

    def _rate_backoff(self) -> float:
        with self.database.connection() as conn:
            return rate_backoff(LlmCalls(conn).rate_limits_since_success())

    def _stoppable(self) -> AbstractContextManager[None]:
        return cancel_cli_on_stop(self.stop or threading.Event())
