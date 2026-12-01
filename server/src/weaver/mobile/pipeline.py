"""Read-only pipeline journal access for the phone (ADR-049).

The ``pipeline_item`` table is the source.
"""

import logging
import threading
from dataclasses import dataclass

import psycopg
from pydantic import ValidationError

from weaver.db.database import Database
from weaver.runtime.progress import PipelineJournal
from weaver.schema import PipelineItem

from .errors import ApiError
from .store import canonical, content_hash

logger = logging.getLogger("weaver.mobile")


def pipeline_payload(item: PipelineItem) -> dict[str, object]:
    """The v2 wire form: default-valued optional keys are omitted."""
    payload = item.model_dump(mode="json")
    if not item.capture_hosts or set(item.capture_hosts) == {"unknown"}:
        payload.pop("capture_hosts", None)
    for key, empty in (
        ("summary", not item.summary),
        ("counterpart", item.counterpart is None),
        ("related_tags", not item.related_tags),
        ("wiki_edit", item.wiki_edit is None),
    ):
        if empty:
            payload.pop(key, None)
    return payload


@dataclass(frozen=True)
class PipelineEntry:
    source_id: str
    revision: int
    payload: dict[str, object]
    etag: str


class PipelineUnavailable(Exception):
    """The progress database cannot be read right now; the caller keeps its state."""


@dataclass(frozen=True)
class PipelineSnapshot:
    entries: list[PipelineEntry]
    by_id: dict[str, PipelineEntry]
    # Rows that failed validation. They exist, so a feed must not tombstone them.
    skipped: frozenset[str]


class PipelineReadModel:
    def __init__(self, database: Database) -> None:
        self.journal = PipelineJournal(database)
        self._lock = threading.Lock()
        self._cache: tuple[tuple[int, int], PipelineSnapshot] | None = None

    def snapshot(self) -> PipelineSnapshot:
        """Items ordered by source_id; reparsed only when the journal changed.

        One broken row is skipped (and logged by ID and error type, never its
        content); an unreadable database raises PipelineUnavailable.
        """
        with self._lock:
            try:
                key = self.journal.change_key()
                if self._cache is not None and self._cache[0] == key:
                    return self._cache[1]
                rows = self.journal.payloads()
            except psycopg.Error as error:
                logger.warning("pipeline read failed: %s", type(error).__name__)
                raise PipelineUnavailable from error
            entries: list[PipelineEntry] = []
            skipped: set[str] = set()
            for source_id, raw in rows:
                try:
                    item = PipelineItem.model_validate_json(raw)
                    payload = pipeline_payload(item)
                except (ValidationError, ValueError, TypeError) as error:
                    skipped.add(str(source_id))
                    logger.warning(
                        "pipeline row skipped: %s %s",
                        source_id,
                        type(error).__name__,
                    )
                    continue
                entries.append(
                    PipelineEntry(
                        item.source_id,
                        item.revision,
                        payload,
                        content_hash(canonical(payload)),
                    )
                )
            snapshot = PipelineSnapshot(
                entries, {e.source_id: e for e in entries}, frozenset(skipped)
            )
            self._cache = (key, snapshot)
            return snapshot

    def _served(self) -> PipelineSnapshot:
        try:
            return self.snapshot()
        except PipelineUnavailable:
            raise ApiError(503, "pipeline_unavailable", retryable=True) from None

    def get(self, source_id: str) -> PipelineEntry:
        entry = self._served().by_id.get(source_id)
        if entry is None:
            raise ApiError(404, "pipeline_not_found")
        return entry

    def page(self, cursor: str | None, limit: int) -> dict[str, object]:
        entries = self._served().entries
        # The cursor pins the exact list it was cut from; any change restarts it.
        generation = content_hash(canonical([[e.source_id, e.etag] for e in entries]))
        offset = 0
        if cursor is not None:
            parts = cursor.split(":")
            if len(parts) != 2 or not parts[1].isdigit():
                raise ApiError(422, "invalid_cursor")
            offset = int(parts[1])
            if parts[0] != generation or offset > len(entries):
                raise ApiError(410, "cursor_expired")
        end = offset + limit
        return {
            "items": [e.payload for e in entries[offset:end]],
            "next_cursor": f"{generation}:{end}" if end < len(entries) else None,
        }
