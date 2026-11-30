"""Read-only archive policy adapter; Webex Space IDs come from its private store.

Shared dictionary prose lacks complete per-entry lineage. Check the superset
of approved/prepared review and Fabric origins; unprocessed raw captures are
not shared context. Wiki also supplies its private page/section origins.
The archive index and Webex provenance are read from PostgreSQL; Fabric,
review and dictionary state still from their SQLite files.
"""

import sqlite3
from contextlib import closing
from pathlib import Path

from weaver.archive import ArchiveIndex, SourceNotFound
from weaver.config import ServerConfig
from weaver.context import ContextDictionary
from weaver.db.database import Database
from weaver.readonly import connect_snapshot
from weaver.schema import ReviewPackage, Source, ThreadDraft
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
        snapshot: bool = False,
        state_root: Path | None = None,
    ) -> None:
        self.archive = archive
        self.webex = webex
        self.snapshot = snapshot
        self.state_root = state_root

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
        if self.state_root is None:
            return {}
        path = self.state_root / "fabric.sqlite3"
        if not path.is_file():
            return {}
        db = (
            connect_snapshot(path)
            if self.snapshot
            else sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        )
        human: set[str] = set()
        nonhuman: set[str] = set()
        with closing(db):
            for (raw,) in db.execute("SELECT payload FROM threads"):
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
    config: ServerConfig, database: Database, *, snapshot: bool = False
) -> LlmPolicy:
    """``snapshot`` reads the SQLite state (Fabric, reviews, dictionary) as an
    immutable snapshot; PostgreSQL reads are always consistent."""
    resolver = ArchiveProvenanceResolver(
        ArchiveIndex(database),
        WebexProvenanceStore(database),
        snapshot=snapshot,
        state_root=config.state_root,
    )

    def shared_sources() -> tuple[str, ...]:
        ids: set[str] = set()
        fabric = config.state_root / "fabric.sqlite3"
        if fabric.is_file():
            db = (
                connect_snapshot(fabric)
                if snapshot
                else sqlite3.connect(f"{fabric.resolve().as_uri()}?mode=ro", uri=True)
            )
            with closing(db):
                # Fabric stores drafts; the append sequence lives in its own column.
                ids.update(
                    ThreadDraft.model_validate_json(raw).source_id
                    for (raw,) in db.execute("SELECT payload FROM threads")
                )
        reviews = config.state_root / "summary.sqlite3"
        if reviews.is_file():
            db = (
                connect_snapshot(reviews)
                if snapshot
                else sqlite3.connect(f"{reviews.resolve().as_uri()}?mode=ro", uri=True)
            )
            with closing(db):
                ids.update(
                    ReviewPackage.model_validate_json(raw).source_id
                    for (raw,) in db.execute(
                        "SELECT p.package FROM packages p JOIN reviews r "
                        "ON p.id=r.id AND p.revision=r.revision "
                        "WHERE r.stage IN ('PREPARED','APPLIED') "
                        "AND json_extract(r.verdict, '$.action') IN ('approve','edit')"
                    )
                )
        dictionary = config.state_root / "context.sqlite3"
        if dictionary.is_file():
            origins, unknown = ContextDictionary.open_readonly(
                dictionary
            ).policy_origins()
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
