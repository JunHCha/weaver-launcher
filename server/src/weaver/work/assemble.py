"""Wire the worker's domain jobs and schedules from ServerConfig.

Nothing here runs on import. ``build_services`` opens no connection of its
own beyond the stores; ``Services.start`` runs the worker's start-up repair
(once the worker lock is held, before any job is claimed) and
``Services.register`` gives a ``Worker`` the handlers:

========================  =======  ===========================================
kind                      lane     registered by
========================  =======  ===========================================
``source.interpret``      llm*     the capture unit, ``pipeline.reconcile``
``source.summarize``      llm      ``source.interpret``'s commit
``review.apply``          llm      the verdict request (approve, edit)
``wiki.compile``          wiki     every Fabric write, schedule (interval,
                                   daily 00:01 in ``[wiki] timezone``)
``action.derive``         default  every Fabric write, schedule (5 minutes)
``alert.detect``          default  ``review.apply``'s commit
``alert.retention``       default  schedule (hourly)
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
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import time as clock_time
from datetime import timedelta
from zoneinfo import ZoneInfo

from weaver.alert.delivery import AlertDelivery
from weaver.alert.history import AlertBodyExpired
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
from weaver.loom.summary_review import SummaryReview, restore_summaries
from weaver.loom.summary_state import SummaryJournal
from weaver.runtime.progress import PipelineJournal, PipelinePublisher
from weaver.runtime.summary import SummaryLookup
from weaver.runtime.wiki import WikiJob
from weaver.schema import Alert
from weaver.spinner import Spinner
from weaver.spinner.pipeline import SpinnerResults
from weaver.spinner.reviser import LlmReviser
from weaver.spinner.webex import WebexProvenanceStore
from weaver.wiki.home import check_vault_ignored
from weaver.wiki.store import WikiStore

from .followups import (
    ACTION_DERIVE,
    ALERT_DETECT,
    ALERT_RETENTION,
    WIKI_COMPILE,
    action_derive,
    alert_detect,
    alert_retention,
    fabric_changed,
    install_followups,
)
from .gate import (
    GATE_PROBE,
    GatedLlm,
    LlmStatus,
    gate_probe,
    gate_watcher,
    llm_status,
    settle_probe,
)
from .reconcile import RECONCILE, ProgressRepair, reconcile
from .reviews import APPLY, ReviewWork, adopt_journaled
from .sources import INTERPRET, SUMMARIZE, SourceWork
from .wiki import WikiWork

logger = logging.getLogger("weaver.runtime")

# Part of Spinner's cache key: bump when runtime wiring changes Script output.
CONFIGURATION_VERSION = "weaver.runtime.v3"
STAGING_GC = "capture.staging_gc"
STAGING_GC_AT = clock_time(4, 0)
CLOSE_ABANDONED = "llm.close_abandoned"
RECONCILE_EVERY = timedelta(minutes=5)
CLOSE_ABANDONED_EVERY = timedelta(hours=1)
ACTIONS_EVERY = timedelta(minutes=5)
ALERT_RETENTION_EVERY = timedelta(hours=1)
WIKI_DAILY_AT = clock_time(0, 1)


@dataclass
class Plugins:
    """Overrides for tests and alternative adapters."""

    client: LlmClient | None = None
    # Tests may replace the archive-backed policy; an injected client is still
    # gated by it and by the LLM gate.
    policy: LlmPolicy | None = None


@dataclass
class Services:
    """The worker's domain handlers and start-up repair."""

    config: ServerConfig
    database: Database
    llm: GatedLlm
    probe: Callable[[], LlmStatus]
    sources: SourceWork
    reviews: ReviewWork
    wiki: WikiWork
    repair: ProgressRepair
    #: The phone's progress items over the stores (Wiki pages linked when on).
    progress: PipelinePublisher
    archive: ArchiveStore
    spinner: Spinner
    summaries: SummaryLookup
    extra: dict[str, Handler] = field(default_factory=dict)

    def register(self, worker: Worker) -> None:
        worker.register(
            INTERPRET, self.sources.interpret, on_exhausted=self.sources.on_exhausted
        )
        worker.register(
            SUMMARIZE, self.sources.summarize, on_exhausted=self.sources.on_exhausted
        )
        worker.register(
            APPLY, self.reviews.apply, on_exhausted=self.reviews.on_exhausted
        )
        worker.register(WIKI_COMPILE, self.wiki.compile)
        worker.register(ACTION_DERIVE, action_derive(self.database))
        worker.register(
            ALERT_DETECT, alert_detect(self.database, self.config.time.zone)
        )
        worker.register(
            ALERT_RETENTION,
            alert_retention(self.database, self.config.mobile.alert_body_days),
        )
        worker.register(GATE_PROBE, gate_probe(self.probe))
        worker.register(RECONCILE, reconcile(self.sources, self.repair, self.reviews))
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
        try:
            restore_summaries(SummaryJournal(self.database), self.summaries.archive)
        except Exception as error:  # the next wiki.compile tries again
            logger.error("summary file repair failed: %s", type(error).__name__)
        self._close_abandoned(None)
        # Requests an older server journaled for its resident loop.
        adopt_journaled(
            self.database, failure_limit=self.config.courier_settings.max_attempts
        )
        status = self.probe()
        if not status.available:
            logger.warning("llm stage skipped: %s", status.reason)
        with self.database.uow() as uow:
            settle_probe(uow, status, startup=True)
            enqueue_reconcile(uow)
            # Fabric changes made while no worker ran (offline commands).
            fabric_changed(uow)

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
    found = [
        Schedule(RECONCILE, RECONCILE_EVERY, RECONCILE),
        Schedule.daily(STAGING_GC, STAGING_GC_AT, config.time.zone, kind=STAGING_GC),
        Schedule(CLOSE_ABANDONED, CLOSE_ABANDONED_EVERY, CLOSE_ABANDONED),
        # A safety net: every Fabric write registers it at once.
        Schedule(ACTION_DERIVE, ACTIONS_EVERY, ACTION_DERIVE, dedupe=ACTION_DERIVE),
        Schedule(ALERT_RETENTION, ALERT_RETENTION_EVERY, ALERT_RETENTION),
    ]
    if config.wiki.enabled:
        found += [
            Schedule(
                WIKI_COMPILE,
                timedelta(seconds=config.wiki.interval_seconds),
                WIKI_COMPILE,
                lane="wiki",
                dedupe=WIKI_COMPILE,
            ),
            # Date-dependent pages change with the date alone.
            Schedule.daily(
                WIKI_COMPILE + ".daily",
                WIKI_DAILY_AT,
                ZoneInfo(config.wiki.timezone),
                kind=WIKI_COMPILE,
                lane="wiki",
                dedupe=WIKI_COMPILE,
            ),
        ]
    return found


def watchers() -> list[Watcher]:
    return [gate_watcher]


def build_services(
    config: ServerConfig,
    *,
    database: Database,
    plugins: Plugins | None = None,
    environ: Mapping[str, str] | None = None,
    stop: threading.Event | None = None,
    mutex: threading.Lock | None = None,
) -> Services:
    plugins = plugins or Plugins()
    env = os.environ if environ is None else environ
    install_followups(database)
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
        timezone=config.time.timezone,
        default_sphere=config.reference.default_sphere,
        location_proposals=location_proposals,
        spinner=SpinnerResults(database),
    )
    failure_limit = config.courier_settings.max_attempts
    journal = PipelineJournal(database, failure_limit=failure_limit)
    progress = PipelinePublisher(
        journal, archive, review.state, fabric, context=context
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
    reviews = ReviewWork(
        database=database,
        review=review,
        lookup=summaries,
        backend=config.llm.backend,
        policy=policy,
        retry=config.courier_settings,
        failure_limit=failure_limit,
        stop=stop,
        wiki=config.wiki.enabled,
    )
    repair = ProgressRepair(database, failure_limit=failure_limit)
    wiki_job: WikiJob | None = None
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
        progress.wiki = repair.wiki = store
        progress.vault = repair.vault = config.wiki.vault_root or config.vault_root
        wiki_job = WikiJob(
            store,
            fabric,
            context,
            llm,
            database,
            ZoneInfo(config.wiki.timezone),
            summaries,
            journal=journal,
            default_sphere=config.reference.default_sphere,
            location_proposals=location_proposals,
            publish_alert=staged_alert_publisher(AlertDelivery(database)),
        )
    wiki = WikiWork(
        database=database,
        wiki=wiki_job,
        fabric=fabric,
        progress=progress if wiki_job is not None else None,
        summaries=summaries.archive,
        interval=config.wiki.interval_seconds,
        subscription=llm.subscription,
        # The subscription CLI's daily Wiki pause (Ledger rows).
        available=real.wiki_available if isinstance(real, ClaudeCliClient) else None,
        stop=stop,
    )
    return Services(
        config=config,
        database=database,
        llm=llm,
        probe=probe,
        sources=sources,
        reviews=reviews,
        wiki=wiki,
        repair=repair,
        progress=progress,
        archive=archive,
        spinner=spinner,
        summaries=summaries,
    )


def staged_alert_publisher(delivery: AlertDelivery) -> Callable[[Alert], None]:
    """The Wiki's alerts (checkbox changes, overwritten pages): stage once,
    then publish the staged body, so a retry never conflicts."""

    def publish(alert: Alert) -> None:
        if alert.thread_id == "wiki-overwrite":
            try:
                merged = delivery.history.stage_wiki(alert)
            except AlertBodyExpired:
                # The same event was already delivered and its body aged out.
                return
            delivery.publish_alert(merged)
            delivery.history.projected(merged.alert_id)
            return
        try:
            staged = delivery.history.body(alert.alert_id)
        except AlertBodyExpired:
            staged = None
        if staged is None:
            # The basis is the page, not a Thread.
            delivery.history.stage(alert, alert.package_id)
        delivery.publish_alert(staged or alert)
        delivery.history.projected(alert.alert_id)

    return publish
