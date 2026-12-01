"""Adapters for the durable summary review workflow.

``ReviewAdapter`` and ``ObservationPublisher`` run in the worker's temporary
``LegacyTick`` (``weaver.work.legacy``) until approvals become jobs (PR-6).
"""

import json
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from weaver.archive import ArchiveStore
from weaver.fabric import Fabric, ThreadQuery
from weaver.loom.summary_review import Prepared, SummaryReview
from weaver.loom.summary_state import SummaryState
from weaver.schema import Alert, EventSummary, Thread, Verdict
from weaver.spinner.webex import WebexProvenanceStore
from weaver.webex.review_rule import CorrectionStatus
from weaver.wiki.compiler import Summary

from .progress import PipelinePublisher

logger = logging.getLogger(__name__)


class SummaryLookup:
    """Resolve the latest archived summary and its source-copy title."""

    def __init__(
        self,
        archive: Path,
        sources: ArchiveStore,
        webex: WebexProvenanceStore | None = None,
    ) -> None:
        self.archive = archive
        self.sources = sources
        self.webex = webex

    def latest(self, source_id: str) -> EventSummary | None:
        items = []
        for path in self.archive.glob("*/*.json"):
            summary = EventSummary.model_validate_json(path.read_bytes())
            if summary.source_id == source_id:
                items.append(summary)
        if not items:
            return None
        replaced = {item.replaces for item in items}
        heads = [item for item in items if item.summary_id not in replaced]
        return max(heads, key=lambda item: (item.created_at, item.summary_id))

    def title(self, source_id: str) -> str:
        source = self.sources.get(source_id)
        date = (source.occurred_at or source.captured_at).date().isoformat()
        if source.channel == "webex":
            # Wiki summary titles (and their paths) stay stable per Space-day.
            return f"{date} Webex 대화"
        counterpart = source.hints.counterpart or "알 수 없음"
        return f"{date} {counterpart} {source.channel}"

    def __call__(self, source_id: str) -> Summary:
        summary = self.latest(source_id)
        if summary is None:
            raise ValueError("summary not found")
        return Summary(title=self.title(source_id), body=summary.body)


class ReviewAdapter:
    """Expose the summary journal as ``VerdictIngest``'s decision store."""

    def __init__(
        self,
        review: SummaryReview,
        lookup: SummaryLookup,
        progress: PipelinePublisher | None = None,
    ) -> None:
        self.review = review
        self.lookup = lookup
        self.progress = progress
        self._recover_legacy_feedback()

    def _recover_legacy_feedback(self) -> None:
        # Only already-prepared legacy decisions may bypass the current contract.
        for record in self.review.state.reviews("PREPARED"):
            data = json.loads(record.verdict)
            if data.get("action") != "feedback":
                continue
            package, script = self.review.state.load_package(
                record.package_id, record.revision
            )
            self.review.apply(package, script, Verdict.model_construct(**data))

    def latest_rev(self, package_id: str) -> int | None:
        return self.review.state.latest_revision(package_id)

    def is_applied(self, package_id: str, rev: int) -> bool:
        record = self.review.state.review(package_id, rev)
        return record is not None and record.stage == "APPLIED"

    def validate_verdict(self, verdict: Verdict) -> None:
        record = self.review.state.review(verdict.package_id, verdict.revision)
        if record is not None and json.loads(record.verdict) != verdict.model_dump(
            mode="json"
        ):
            raise ValueError("conflicting verdict")

    def apply(self, verdict: Verdict) -> None:
        if self.progress is not None:
            self.progress.applying(verdict)
        package, script = self.review.state.load_package(
            verdict.package_id, verdict.revision
        )
        previous = self.lookup.latest(package.source_id)
        self.review.apply(
            package, script, verdict, replaces=previous.summary_id if previous else None
        )


class SummaryCorrectionLedger:
    """Webex correction Sources and their review state (provenance + journal)."""

    def __init__(self, webex: WebexProvenanceStore, state: SummaryState) -> None:
        self.webex, self.state = webex, state

    def corrections(self, space_id: str, day: str) -> list[CorrectionStatus]:
        superseded = self.state.superseded_sources()
        return [
            CorrectionStatus(
                source_id=value.source_id,
                revision=value.revision,
                part=value.part,
                message_ids=frozenset(m.message_id for m in value.messages),
                reviewed=self.state.review_received(value.source_id),
                superseded_by=superseded.get(value.source_id),
            )
            for value in self.webex.siblings(space_id, day)
            if value.revision > 0
        ]


class AlertSink(Protocol):
    def publish_alert(self, alert: Alert) -> object: ...


class AlertDetector(Protocol):
    """Alerts for newly approved schedules; ``published`` follows a durable write."""

    def detect(
        self, package_id: str, selected: Sequence[Thread], snapshot: Sequence[Thread]
    ) -> list[Alert]: ...

    def pending(self) -> list[Alert]: ...

    def published(self, alert: Alert) -> None: ...


class ObservationPublisher:
    """Each tick: change alerts for newly approved schedules, then observations.

    Calendar commands are not published here; the Action engine
    (``weaver.action``) derives them from Fabric.
    """

    def __init__(
        self,
        fabric: Fabric,
        state: SummaryState,
        alerts: tuple[AlertDetector, AlertSink] | None = None,
        progress: PipelinePublisher | None = None,
    ) -> None:
        self.fabric, self.state, self.alerts = fabric, state, alerts
        self.progress = progress

    def publish(self) -> None:
        if self.alerts is not None:
            records = self.state.reviews("APPLIED")
            snapshot = self.fabric.entries(ThreadQuery())
            by_id = {thread.thread_id: thread for thread in snapshot}
            approvals = []
            for record in records:
                package_id = record.package_id
                prepared = Prepared.model_validate_json(record.prepared)
                if prepared.summary is None:
                    continue
                selected = [
                    by_id[t.thread_id] for t in prepared.threads if t.thread_id in by_id
                ]
                approvals.append((package_id, selected))
            self._alert(approvals, snapshot)
        if self.progress is not None:
            self.progress.publish()

    def _alert(
        self, approvals: list[tuple[str, list[Thread]]], snapshot: list[Thread]
    ) -> None:
        """Auxiliary: a failure is logged by type only and never blocks the tick."""
        assert self.alerts is not None
        detector, sink = self.alerts
        try:
            pending = detector.pending()
        except Exception as error:
            logger.warning("alert recovery listing failed: %s", type(error).__name__)
            pending = []
        for alert in pending:
            try:
                sink.publish_alert(alert)
                detector.published(alert)
            except Exception as error:
                logger.warning(
                    "alert recovery failed: %s %s", type(error).__name__, alert.alert_id
                )
        for package_id, selected in approvals:
            try:
                for alert in detector.detect(package_id, selected, snapshot):
                    sink.publish_alert(alert)
                    detector.published(alert)
            except Exception as error:
                logger.warning(
                    "alert publication failed: %s %s", type(error).__name__, package_id
                )
