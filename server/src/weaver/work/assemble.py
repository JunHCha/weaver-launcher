"""Wire the worker's domain jobs, schedules and ``LegacyTick`` from ServerConfig.

Nothing here runs on import. ``build_services`` opens no connection of its
own beyond the stores; ``Services.start`` runs the worker's start-up repair
(once the worker lock is held, before any job is claimed) and
``Services.register`` gives a ``Worker`` the handlers:

========================  =======  ===========================================
kind                      lane     registered by
========================  =======  ===========================================
``source.interpret``      llm*     the capture unit, ``pipeline.reconcile``
``source.summarize``      llm      ``source.interpret``'s commit
``llm.gate_probe``        default  scheduler and worker (closed, ``resume_at``)
``pipeline.reconcile``    default  schedule (5 minutes), each worker start
``capture.staging_gc``    default  schedule (daily 04:00)
``llm.close_abandoned``   default  schedule (hourly), each worker start
========================  =======  ===========================================

(*) ``default`` for every channel but calls.
"""

import logging
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import time as clock_time
from datetime import timedelta
from zoneinfo import ZoneInfo

from weaver.action import ActionJob, ActionOutbox
from weaver.alert import ScheduleAlertDetector
from weaver.alert.delivery import AlertDelivery
from weaver.alert.history import AlertHistory
from weaver.archive import ArchiveStore
from weaver.config import ServerConfig
from weaver.context import ContextDictionary
from weaver.context.proposals import LocationProposals
from weaver.db.database import Database, UnitOfWork
from weaver.fabric import FabricStore
from weaver.jobs.queue import Job
from weaver.jobs.scheduler import Schedule, Watcher
from weaver.jobs.worker import Handler, Worker
from weaver.llm import create_client
from weaver.llm.cli import ClaudeCliClient
from weaver.llm.ledger import Ledger, longest_call
from weaver.llm.policy import LedgerBacklog, LlmPolicy
from weaver.llm.policy_archive import configured_policy
from weaver.llm.types import LlmClient
from weaver.loom.summary import SummaryDrafts
from weaver.loom.summary_review import SummaryReview
from weaver.mobile.actions import finish_pending_results
from weaver.mobile.verdicts import VerdictIngest
from weaver.runtime.progress import PipelineJournal, PipelinePublisher
from weaver.runtime.summary import ObservationPublisher, ReviewAdapter, SummaryLookup
from weaver.runtime.wiki import WikiJob
from weaver.spinner import Spinner
from weaver.spinner.pipeline import SpinnerResults
from weaver.spinner.reviser import LlmReviser
from weaver.spinner.webex import WebexProvenanceStore
from weaver.wiki.home import check_vault_ignored
from weaver.wiki.store import WikiStore

from .gate import (
    GATE_PROBE,
    GatedLlm,
    LlmStatus,
    close_gate,
    gate_probe,
    gate_watcher,
    llm_status,
    settle_probe,
)
from .legacy import LegacyTick, MaintenanceTask, staged_alert_publisher
from .reconcile import RECONCILE, reconcile
from .sources import INTERPRET, SUMMARIZE, SourceWork

logger = logging.getLogger("weaver.runtime")

# Part of Spinner's cache key: bump when runtime wiring changes Script output.
CONFIGURATION_VERSION = "weaver.runtime.v3"
TICK_SECONDS = 5.0
STAGING_GC = "capture.staging_gc"
STAGING_GC_AT = clock_time(4, 0)
CLOSE_ABANDONED = "llm.close_abandoned"
RECONCILE_EVERY = timedelta(minutes=5)
CLOSE_ABANDONED_EVERY = timedelta(hours=1)
PENDING_RESULTS_SECONDS = 60.0


@dataclass
class Plugins:
    """Overrides for tests and alternative adapters."""

    maintenance: Sequence[MaintenanceTask] = ()
    client: LlmClient | None = None
    # Tests may replace the archive-backed policy; an injected client is still
    # gated by it and by the LLM gate.
    policy: LlmPolicy | None = None


@dataclass
class Services:
    """The worker's domain handlers, start-up repair and ``LegacyTick``."""

    config: ServerConfig
    database: Database
    llm: GatedLlm
    probe: Callable[[], LlmStatus]
    sources: SourceWork
    legacy: LegacyTick
    archive: ArchiveStore
    spinner: Spinner
    ingest: VerdictIngest | None = None
    extra: dict[str, Handler] = field(default_factory=dict)

    def register(self, worker: Worker) -> None:
        worker.register(
            INTERPRET, self.sources.interpret, on_exhausted=self.sources.on_exhausted
        )
        worker.register(
            SUMMARIZE, self.sources.summarize, on_exhausted=self.sources.on_exhausted
        )
        worker.register(GATE_PROBE, gate_probe(self.probe))
        worker.register(RECONCILE, reconcile(self.sources))
        worker.register(STAGING_GC, self._staging_gc)
        worker.register(CLOSE_ABANDONED, self._close_abandoned)
        for kind, handler in self.extra.items():
            worker.register(kind, handler)

    def start(self) -> None:
        """Repair what a dead worker left, then sync the gate and queue repair.

        Call with the worker lock held and before any job is claimed.
        """
        self.spinner.results.recover()
        self.archive.sweep_temporaries()
        self._close_abandoned(None)
        status = self.probe()
        if not status.available:
            logger.warning("llm stage skipped: %s", status.reason)
        with self.database.uow() as uow:
            settle_probe(uow, status, startup=True)
            enqueue_reconcile(uow)

    def _staging_gc(self, job: Job) -> None:
        from weaver.mobile.captures import CaptureService

        removed = CaptureService(
            self.database,
            self.archive,
            self.config.state_root / "mobile" / "staging",
            max_payload_bytes=self.config.mobile.max_payload_bytes,
            staging_days=self.config.mobile.staging_days,
        ).collect_garbage()
        if removed:
            logger.info("capture staging collected: %d", len(removed))

    def _close_abandoned(self, job: Job | None) -> None:
        # Calls a dead worker left pending keep their budget and daily slot;
        # younger ones may still run in another live process.
        Ledger(self.database).close_abandoned(
            longest_call(self.config.llm.cli_max_runtime_seconds)
        )


def enqueue_reconcile(uow: UnitOfWork) -> int:
    return uow.jobs.enqueue(RECONCILE, dedupe_key=f"schedule:{RECONCILE}").id


def schedules(config: ServerConfig) -> list[Schedule]:
    return [
        Schedule(RECONCILE, RECONCILE_EVERY, RECONCILE),
        Schedule.daily(STAGING_GC, STAGING_GC_AT, config.time.zone, kind=STAGING_GC),
        Schedule(CLOSE_ABANDONED, CLOSE_ABANDONED_EVERY, CLOSE_ABANDONED),
    ]


def watchers() -> list[Watcher]:
    return [gate_watcher]


def build_services(
    config: ServerConfig,
    *,
    database: Database,
    plugins: Plugins | None = None,
    environ: Mapping[str, str] | None = None,
    stop: threading.Event | None = None,
    interval: float = TICK_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    mutex: threading.Lock | None = None,
) -> Services:
    plugins = plugins or Plugins()
    env = os.environ if environ is None else environ
    policy = plugins.policy or configured_policy(config, database)
    policy.backlog = policy.backlog or LedgerBacklog(Ledger(database))
    real: LlmClient | None
    probe: Callable[[], LlmStatus]
    if plugins.client is not None:
        real = plugins.client
        status = LlmStatus(True, "injected")
        probe = lambda: status  # noqa: E731
    else:
        # Constructing the client needs no credentials; the gate decides use.
        real = (
            create_client(
                config.llm,
                state_root=config.state_root,
                database=database,
                policy=policy,
            )
            if config.llm.backend in {"anthropic", "claude_cli", "codex_cli"}
            else None
        )
        probe = lambda: llm_status(config.llm, env)  # noqa: E731
    llm = GatedLlm(
        real, database, backend=config.llm.backend, policy=policy, mutex=mutex
    )
    archive = ArchiveStore.from_config(database, config)
    context = ContextDictionary(database, archive=archive)
    fabric = FabricStore(database)
    webex = WebexProvenanceStore(database)
    summaries = SummaryLookup(config.archive_root / "summaries", archive, webex)
    location_proposals = LocationProposals(database)
    review = SummaryReview(
        llm,
        context,
        fabric,
        summaries.archive,
        database=database,
        state_root=config.state_root,
        timezone=config.time.timezone,
        default_sphere=config.reference.default_sphere,
        location_proposals=location_proposals,
        spinner=SpinnerResults(database),
    )
    failure_limit = config.courier_settings.max_attempts
    progress = PipelinePublisher(
        PipelineJournal(database, failure_limit=failure_limit),
        archive,
        review.state,
        fabric,
        context=context,
    )
    drafts = SummaryDrafts(
        llm, context, database=database, state_root=config.state_root
    )
    spinner = Spinner.from_config(
        archive,
        config,
        database=database,
        configuration_version=CONFIGURATION_VERSION,
        reviser=LlmReviser(llm),
        revision_threshold=drafts.revision_threshold,
    )
    sources = SourceWork(
        database=database,
        archive=archive,
        spinner=spinner,
        drafts=drafts,
        state_root=config.state_root,
        backend=config.llm.backend,
        policy=policy,
        webex=webex,
        failure_limit=failure_limit,
        stop=stop,
        batch_min_backlog=config.llm.batch_summary_min_backlog,
        batch_max_sources=config.llm.batch_summary_max_sources,
        timezone=config.time.zone,
    )

    tasks = list(plugins.maintenance)
    if config.wiki.enabled:
        # Before WikiStore, whose constructor creates the folder.
        check_vault_ignored(
            config.wiki.vault_root or config.vault_root, config.wiki.folder
        )
        store = WikiStore(
            database,
            config.wiki.vault_root or config.vault_root,
            config.state_root,
            wiki_root=config.wiki.folder,
            settle_seconds=config.wiki.settle_seconds,
        )
        progress.wiki = store
        progress.vault = config.wiki.vault_root or config.vault_root
        job = WikiJob(
            store,
            fabric,
            context,
            llm,
            database,
            ZoneInfo(config.wiki.timezone),
            summaries,
            journal=progress.journal,
            default_sphere=config.reference.default_sphere,
            location_proposals=location_proposals,
            publish_alert=staged_alert_publisher(AlertDelivery(database)),
        )
        tasks.append(
            MaintenanceTask(
                "wiki",
                config.wiki.interval_seconds,
                job.run,
                allowed=real.wiki_available
                if isinstance(real, ClaudeCliClient)
                else None,
            )
        )
    # Calendar commands: derived from Fabric, run by the phone, results come
    # back as 실행 Threads. Not LLM-gated.
    actions = ActionJob(fabric, ActionOutbox(database))
    tasks.append(MaintenanceTask("actions", interval, actions.run))
    ingest: VerdictIngest | None = None
    if config.mobile.bind is not None:
        # Phone verdicts are journaled by `weaver api` and finished here,
        # through the decision journal (Action results finish in the request).
        from weaver.mobile.applier import MobileApplier
        from weaver.mobile.maintenance import MobileRuntime
        from weaver.mobile.store import MobileStore

        adapter = ReviewAdapter(review, summaries, progress)
        ingest = VerdictIngest(
            adapter,
            adapter,
            retry=config.courier_settings,
            can_apply=llm.gate_open,
            on_apply_stopped=progress.stopped,
        )
        mobile_store = MobileStore(database)
        mobile = MobileRuntime(
            config,
            mobile_store,
            MobileApplier(mobile_store, ingest),
            AlertHistory(database),
        )
        tasks.append(MaintenanceTask("mobile", interval, mobile.run))
    tasks.append(
        MaintenanceTask(
            "action-results",
            PENDING_RESULTS_SECONDS,
            lambda: _report_pending(database),
        )
    )
    legacy = LegacyTick(
        publisher=ObservationPublisher(
            fabric,
            review.state,
            (
                ScheduleAlertDetector.from_config(config, database),
                AlertDelivery(database),
            ),
            progress,
        ),
        tasks=tasks,
        gate_open=llm.gate_open,
        close_gate=lambda reason, delay: close_gate(database, reason, delay),
        subscription=llm.subscription,
        interval=interval,
        clock=clock,
    )
    return Services(
        config=config,
        database=database,
        llm=llm,
        probe=probe,
        sources=sources,
        legacy=legacy,
        archive=archive,
        spinner=spinner,
        ingest=ingest,
    )


def _report_pending(database: Database) -> None:
    outcome = finish_pending_results(database)
    if outcome.applied or outcome.failed or outcome.remaining:
        logger.info(
            "pending action results: applied=%d failed=%d remaining=%d",
            outcome.applied,
            outcome.failed,
            outcome.remaining,
        )
