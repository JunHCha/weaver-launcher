"""Read-only archive policy adapter; Webex Space IDs come from its private store.

Shared dictionary prose lacks complete per-entry lineage. Check the superset
of approved/prepared review and Fabric origins; unprocessed raw captures are
not shared context. Wiki also supplies its private page/section origins.
Everything is read from PostgreSQL; a failed read raises, so the policy treats
it as unknown lineage and never as permission.
"""

import json

from weaver.archive import ArchiveIndex, SourceNotFound
from weaver.config import ServerConfig
from weaver.context import ContextDictionary
from weaver.db.database import Database, UnitOfWork
from weaver.fabric import FabricStore
from weaver.loom.summary_state import SummaryJournal
from weaver.schema import Source, ThreadDraft
from weaver.spinner.webex import WebexProvenanceStore

from .policy import (
    ALLOWED_CHANNELS,
    UNKNOWN_DICTIONARY_SOURCE,
    UNKNOWN_LINEAGE,
    UNKNOWN_WIKI_SOURCE,
    LlmPolicy,
)


class ArchiveProvenanceResolver:
    def __init__(
        self,
        archive: ArchiveIndex,
        webex: WebexProvenanceStore,
        *,
        fabric: FabricStore | None = None,
    ) -> None:
        self.archive = archive
        self.webex = webex
        self.fabric = fabric

    def _webex_space(self, source: Source) -> str | None:
        """Space ID from Webex's private store."""
        value = self.webex.get(source.source_id)
        if value is None:
            return None
        if value.sha256 != source.sha256:
            return None  # lineage of different content: unknown
        return value.space_id

    def has_webex_source(self) -> bool:
        # An unreadable index raises: unknown, never proof of no Webex.
        return self.archive.has_webex_source()

    def normalize_sources(self, source_ids: frozenset[str]) -> dict[str, str]:
        """Human-only Fabric IDs without an archived Source have unknown lineage.

        Wiki observations and phone decisions predate any origin marker. Inspect
        all references rather than guessing from IDs or trusting one human row.
        An archived Source always retains its original policy classification.
        """
        # These sets live for this evaluation only. Missing/read-failed archive
        # state must raise, before any human ID can be treated as non-Webex.
        archived = set(self.archive.source_ids())
        if self.fabric is None:
            return {}
        human: set[str] = set()
        nonhuman: set[str] = set()
        for _, raw in self.fabric.payloads():
            thread = ThreadDraft.model_validate_json(raw)
            (human if thread.actor == "human" else nonhuman).add(thread.source_id)
        return {
            sid: UNKNOWN_WIKI_SOURCE
            for sid in source_ids & (human - nonhuman - archived - UNKNOWN_LINEAGE)
        }

    def resolve(self, source_id: str) -> tuple[str, str | None] | None:
        try:
            source = self.archive.get(source_id)
        except SourceNotFound:
            return None
        captures = self.archive.capture_manifests(source_id)
        # Content dedup must not erase a second, differently classified origin.
        if not captures or any(c.channel != source.channel for c in captures):
            return None
        if source.channel == "webex":
            space_id = self._webex_space(source)
            return ("webex", space_id) if space_id else None
        if source.channel not in ALLOWED_CHANNELS:
            return None
        return source.channel, None

    def source_ids(self) -> tuple[str, ...]:
        return tuple(self.archive.source_ids())


def configured_policy(
    config: ServerConfig, database: Database | UnitOfWork
) -> LlmPolicy:
    """The central LLM gate over this server's archive, Fabric, reviews and
    dictionary (ADR-046)."""
    fabric = FabricStore(database)
    resolver = ArchiveProvenanceResolver(
        ArchiveIndex(database), WebexProvenanceStore(database), fabric=fabric
    )

    def shared_sources() -> tuple[str, ...]:
        # Fabric stores drafts; the append sequence lives in its own column.
        ids = {
            ThreadDraft.model_validate_json(raw).source_id
            for _, raw in fabric.payloads()
        }
        ids.update(
            package.source_id
            for package, verdict in SummaryJournal(database).decided_packages()
            if json.loads(verdict).get("action") in ("approve", "edit")
        )
        origins, unknown = ContextDictionary(database, archive=None).policy_origins()
        ids.update(origins)
        if unknown:
            ids.add(UNKNOWN_DICTIONARY_SOURCE)
        return tuple(sorted(ids))

    return LlmPolicy(
        resolver,
        settings=config.privacy,
        # An empty tuple means no Space is excluded; a missing Space ID or
        # unresolvable Webex Source is still denied by the resolver.
        excluded_space_ids=frozenset(config.shepherds.webex.exclude_space_ids),
        shared_sources=shared_sources,
        webex_present=resolver.has_webex_source,
        normalize_sources=resolver.normalize_sources,
    )
