"""Wire the resident runtime from ServerConfig; nothing here runs on import."""

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from weaver.action import ActionDispatch, ActionJob, ActionOutbox
from weaver.alert import ScheduleAlertDetector
from weaver.alert.delivery import AlertDelivery
from weaver.alert.history import AlertBodyExpired
from weaver.archive import ArchiveStore
from weaver.config import ServerConfig
from weaver.context import ContextDictionary
from weaver.context.proposals import LocationProposals
from weaver.db.database import Database
from weaver.fabric import FabricStore
from weaver.llm import create_client
from weaver.llm.cli import ClaudeCliClient
from weaver.llm.ledger import Ledger
from weaver.llm.policy import LedgerBacklog, LlmPolicy, PolicyClient
from weaver.llm.policy_archive import configured_policy
from weaver.llm.types import LlmClient
from weaver.loom.summary import SummaryDrafts
from weaver.loom.summary_review import SummaryReview
from weaver.mobile.verdicts import VerdictIngest
from weaver.schema import Alert, Source
from weaver.spinner import Spinner
from weaver.spinner.pipeline import SpinnerResults
from weaver.spinner.reviser import LlmReviser
from weaver.spinner.webex import WebexProvenanceStore
from weaver.wiki.home import check_vault_ignored
from weaver.wiki.store import WikiStore

from .gate import LlmGate, LlmStatus
from .ledger import RuntimeLedger
from .loop import MaintenanceTask, Runtime
from .pipeline import GatedLlm, llm_status
from .progress import PipelineJournal, PipelinePublisher
from .summary import (
    ObservationPublisher,
    ReviewAdapter,
    SummaryLookup,
    SummaryProcessor,
)
from .wiki import WikiJob

# Part of Spinner's cache key: bump when runtime wiring changes Script output.
CONFIGURATION_VERSION = "weaver.runtime.v3"
TICK_SECONDS = 5.0


@dataclass
class Plugins:
    """Overrides for tests and alternative adapters."""

    maintenance: Sequence[MaintenanceTask] = ()
    client: LlmClient | None = None
    # Tests may replace the archive-backed gate; an injected client is still gated.
    policy: LlmPolicy | None = None


def staged_alert_publisher(delivery: AlertDelivery) -> Callable[[Alert], None]:
    """Stage once, then publish the staged body so retries never conflict."""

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


def build_runtime(
    config: ServerConfig,
    *,
    database: Database,
    plugins: Plugins | None = None,
    environ: Mapping[str, str] | None = None,
    interval: float = TICK_SECONDS,
) -> Runtime[Source]:
    plugins = plugins or Plugins()
    env = os.environ if environ is None else environ
    real: LlmClient | None
    policy = plugins.policy or configured_policy(config, database)
    backlog = policy.backlog or LedgerBacklog(Ledger(database))
    policy.backlog = backlog
    if plugins.client is not None:
        # An injected client never bypasses the central gate.
        real = PolicyClient(plugins.client, policy)
        gate = LlmGate(lambda: LlmStatus(True, "injected"))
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
        gate = LlmGate(lambda: llm_status(config.llm, env))
    client = GatedLlm(real, gate)
    archive = ArchiveStore.from_config(database, config)
    context = ContextDictionary(database, archive=archive)
    fabric = FabricStore(database)
    webex = WebexProvenanceStore(database)
    spinner_results = SpinnerResults(database)
    summaries = SummaryLookup(config.archive_root / "summaries", archive, webex)
    location_proposals = LocationProposals(database)
    review = SummaryReview(
        client,
        context,
        fabric,
        summaries.archive,
        database=database,
        state_root=config.state_root,
        timezone=config.time.timezone,
        default_sphere=config.reference.default_sphere,
        location_proposals=location_proposals,
        spinner=spinner_results,
    )
    progress = PipelinePublisher(
        PipelineJournal(database, failure_limit=config.courier_settings.max_attempts),
        archive,
        review.state,
        fabric,
        context=context,
    )
    adapter = ReviewAdapter(review, summaries, progress)
    ingest = VerdictIngest(
        adapter,
        adapter,
        retry=config.courier_settings,
        can_apply=lambda: gate.available,
        on_apply_stopped=progress.stopped,
    )
    ledger = RuntimeLedger(database)
    drafts = SummaryDrafts(
        client, context, database=database, state_root=config.state_root
    )
    spinner = Spinner.from_config(
        archive,
        config,
        database=database,
        configuration_version=CONFIGURATION_VERSION,
        reviser=LlmReviser(client),
        revision_threshold=drafts.revision_threshold,
    )
    processor = SummaryProcessor(
        spinner, drafts, gate, progress, policy=policy, webex=webex
    )

    maintenance = list(plugins.maintenance)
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
        publish_wiki_alert = staged_alert_publisher(AlertDelivery(database))

        job = WikiJob(
            store,
            fabric,
            context,
            client,
            database,
            ZoneInfo(config.wiki.timezone),
            summaries,
            journal=progress.journal,
            default_sphere=config.reference.default_sphere,
            location_proposals=location_proposals,
            publish_alert=publish_wiki_alert,
        )
        maintenance.append(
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
    outbox = ActionOutbox(database)
    actions = ActionJob(fabric, outbox)
    maintenance.append(MaintenanceTask("actions", interval, actions.run))

    if config.mobile.bind is not None:
        # Phone HTTP API operations are journaled by `weaver mobile serve` and
        # finished here, through the decision and action journals.
        from weaver.alert.history import AlertHistory
        from weaver.mobile.applier import MobileApplier
        from weaver.mobile.maintenance import MobileRuntime
        from weaver.mobile.store import MobileStore

        mobile_store = MobileStore(database)
        mobile = MobileRuntime(
            config,
            mobile_store,
            MobileApplier(mobile_store, ingest, ActionDispatch(outbox, fabric)),
            AlertHistory(database),
        )
        maintenance.append(MaintenanceTask("mobile", interval, mobile.run))

    return Runtime(
        state_root=config.state_root,
        sources=archive,
        decode=Source.model_validate_json,
        processor=processor,
        ledger=ledger,
        gate=gate,
        interval=interval,
        llm_backend=config.llm.backend,
        batch_processor=processor,
        batch_min_backlog=config.llm.batch_summary_min_backlog,
        batch_max_sources=config.llm.batch_summary_max_sources,
        timezone=config.time.zone,
        policy_held=backlog.pending,
        publisher=ObservationPublisher(
            fabric,
            review.state,
            (
                ScheduleAlertDetector.from_config(config, database),
                AlertDelivery(database),
            ),
            progress,
        ),
        maintenance=maintenance,
    )
