"""Approved summaries as the Wiki reads them, and Webex correction state."""

import logging
from pathlib import Path

from weaver.archive import ArchiveStore
from weaver.loom.summary_state import SummaryState
from weaver.schema import EventSummary
from weaver.spinner.webex import WebexProvenanceStore
from weaver.webex.review_rule import CorrectionStatus
from weaver.wiki.compiler import Summary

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
