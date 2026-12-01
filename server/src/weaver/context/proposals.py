"""Location proposals: suggested tree nodes that wait for a person's decision.

A proposal is deduplicated by fingerprint. A rejected one is never proposed
again; accepting one (creating the node, moving Threads) is the caller's job.
"""

import hashlib
import json
import logging
import unicodedata
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from weaver.context import DictionarySnapshot
from weaver.db.conn import Conn
from weaver.db.store import Store
from weaver.schema.models import LocationProposal

logger = logging.getLogger(__name__)
Kind = Literal["location", "unclassified"]
Reason = Literal["unknown_path", "project_promotion", "reextract_unclassified"]
Status = Literal["pending", "accepted", "rejected"]


class ProposalDraft(BaseModel):
    """The arguments of ``LocationProposals.propose``, kept until Fabric commits."""

    kind: Kind
    reason: Reason
    sphere: str
    path: str | None = None
    parent: str | None = None
    fallback: str
    thread_ids: list[str]
    source_ids: list[str]
    key: str | None = None


def nearest_parent(dictionary: DictionarySnapshot, path: str) -> str | None:
    """The closest existing tree ancestor of ``path`` in the dictionary."""
    parts = [p for p in unicodedata.normalize("NFC", path).split("/") if p]
    for end in range(len(parts) - 1, 0, -1):
        entry = dictionary.resolve("/".join(parts[:end]))
        if entry is not None and entry.source == "tree":
            return entry.name
    return None


def _fingerprint(
    kind: str, path: str | None, sphere: str, reason: str, key: str | None
) -> str:
    parts = (
        [kind, reason, key or ""] if kind == "unclassified" else [kind, path or sphere]
    )
    return hashlib.sha256(
        json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


class LocationProposals(Store):
    """Proposals in PostgreSQL (``proposal_location``)."""

    lock_name = "proposals"

    def propose(
        self,
        *,
        kind: Kind,
        reason: Reason,
        sphere: str,
        path: str | None,
        fallback: str,
        thread_ids: list[str],
        source_ids: list[str],
        now: datetime,
        parent: str | None = None,
        key: str | None = None,
    ) -> LocationProposal | None:
        """Record or merge a pending proposal; None when it was rejected before."""
        path = unicodedata.normalize("NFC", path) if path else None
        fingerprint = _fingerprint(kind, path, sphere, reason, key)
        with self._write() as conn:
            row = conn.execute(
                "SELECT payload FROM proposal_location WHERE fingerprint=%s",
                (fingerprint,),
            ).fetchone()
            if row is None:
                created = LocationProposal(
                    schema_version=2,
                    proposal_id="prp_" + fingerprint[:32],
                    kind=kind,
                    reason=reason,
                    sphere=sphere,
                    path=path,
                    parent=parent,
                    fallback=fallback,
                    thread_ids=list(dict.fromkeys(thread_ids)),
                    source_ids=list(dict.fromkeys(source_ids)),
                    count=max(1, len(set(thread_ids))),
                    status="pending",
                    created_at=now,
                    updated_at=now,
                )
                _save(conn, fingerprint, created)
                return created
            current = LocationProposal.model_validate_json(row["payload"])
            if current.status == "rejected":
                return None
            if current.status == "accepted":
                if set(thread_ids) - set(current.thread_ids):
                    logger.info("new evidence for an accepted location proposal")
                return current
            threads = list(dict.fromkeys([*current.thread_ids, *thread_ids]))
            sources = list(dict.fromkeys([*current.source_ids, *source_ids]))
            if threads == current.thread_ids and sources == current.source_ids:
                return current
            merged = current.model_copy(
                update={
                    "thread_ids": threads,
                    "source_ids": sources,
                    "count": max(1, len(threads)),
                    "updated_at": max(now, current.updated_at),
                }
            )
            _save(conn, fingerprint, merged)
            return merged

    def _list(self, status: Status | None) -> list[LocationProposal]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT payload FROM proposal_location"
                " WHERE (%(status)s::text IS NULL OR status=%(status)s)"
                ' ORDER BY updated_at DESC, proposal_id COLLATE "C"',
                {"status": status},
            ).fetchall()
        return [LocationProposal.model_validate_json(r["payload"]) for r in rows]

    def pending(self) -> list[LocationProposal]:
        return self._list("pending")

    def list(self, status: Status | None = None) -> list[LocationProposal]:
        return self._list(status)

    def get(self, proposal_id: str) -> LocationProposal | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT payload FROM proposal_location WHERE proposal_id=%s",
                (proposal_id,),
            ).fetchone()
        return LocationProposal.model_validate_json(row["payload"]) if row else None

    def decide(
        self,
        proposal_id: str,
        status: Literal["accepted", "rejected"],
        now: datetime,
    ) -> LocationProposal:
        """Mark a pending proposal; repeating the same decision is a no-op."""
        with self._write() as conn:
            row = conn.execute(
                "SELECT fingerprint, payload FROM proposal_location"
                " WHERE proposal_id=%s",
                (proposal_id,),
            ).fetchone()
            if row is None:
                raise KeyError(proposal_id)
            current = LocationProposal.model_validate_json(row["payload"])
            if current.status == status:
                return current
            if current.status != "pending":
                raise ValueError("proposal already decided")
            decided = current.model_copy(
                update={"status": status, "updated_at": max(now, current.updated_at)}
            )
            _save(conn, row["fingerprint"], decided)
            return decided


def _save(conn: Conn, fingerprint: str, item: LocationProposal) -> None:
    conn.execute(
        "INSERT INTO proposal_location"
        " (fingerprint, proposal_id, status, updated_at, payload)"
        " VALUES (%s, %s, %s, %s, %s) ON CONFLICT (fingerprint) DO UPDATE SET"
        " proposal_id=excluded.proposal_id, status=excluded.status,"
        " updated_at=excluded.updated_at, payload=excluded.payload",
        (
            fingerprint,
            item.proposal_id,
            item.status,
            item.updated_at,
            item.model_dump_json(),
        ),
    )
