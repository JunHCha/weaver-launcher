"""Append-only PostgreSQL storage for version 2 Threads."""

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

from pydantic import BaseModel, ConfigDict, model_validator

from weaver.db.conn import Conn
from weaver.db.store import Store
from weaver.schema import Thread, ThreadDraft

if TYPE_CHECKING:
    from .state import TagState


class FabricError(Exception):
    """Fabric storage error."""


class ThreadConflict(FabricError):
    """A thread identifier was reused with different content."""


class InvalidReference(FabricError):
    """A thread references an invalid target."""


class ThreadQuery(BaseModel):
    """Filters over occurrence time and the append sequence.

    ``실행`` Threads record what an Action did; they are not business facts, so
    readers skip them unless they set ``include_executions`` or ask for that
    kind. Wiki, Digest, queries and the pipeline map therefore never see them.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    include_executions: bool = False
    after_seq: int = 0
    since: datetime | None = None
    until: datetime | None = None
    kind: str | None = None
    tag: str | None = None

    @model_validator(mode="after")
    def validate_range(self) -> "ThreadQuery":
        if self.after_seq < 0:
            raise ValueError("after_seq must be nonnegative")
        if any(
            t is not None and t.utcoffset() is None for t in (self.since, self.until)
        ):
            raise ValueError("timestamps must be timezone-aware")
        if self.since and self.until and self.since > self.until:
            raise ValueError("since must not be after until")
        return self


class Fabric(Protocol):
    """Append-only thread log."""

    def append(self, threads: list[ThreadDraft]) -> list[Thread]: ...
    def entries(self, query: ThreadQuery) -> list[Thread]: ...


def _time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _head(conn: Conn) -> int:
    row = conn.execute(
        "SELECT COALESCE(max(seq), 0) AS head FROM fabric_thread"
    ).fetchone()
    assert row is not None
    return int(row["head"])


def _epoch_in(conn: Conn) -> str:
    # The epoch is written with the first Thread; an empty log has no
    # bookmark to protect, so a constant stands in until then.
    row = conn.execute("SELECT value FROM fabric_meta WHERE key='epoch'").fetchone()
    return "empty" if row is None else str(row["value"])


def _canonical(item: ThreadDraft) -> str:
    data = item.model_dump(mode="json")
    data["occurred_at"] = _time(item.occurred_at)
    data["recorded_at"] = _time(item.recorded_at)
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def effective_tags(rows: list[Thread]) -> dict[str, list[str]]:
    """Each Thread's tags after the tag corrections among ``rows`` (sorted by
    occurrence, recording, sequence) that no Thread in ``rows`` retracts. A
    subset gives a Thread its full answer when it holds the Thread, every
    correction of it and every Thread retracting one of those."""
    retracted = {t.retracts for t in rows if t.retracts is not None}
    effective = {t.thread_id: list(dict.fromkeys(t.tags)) for t in rows}
    for t in rows:
        if (
            t.correction is not None
            and t.thread_id not in retracted
            and t.retracts is None
        ):
            tags = effective.get(t.correction.target)
            if tags is None:
                continue
            tags[:] = [tag for tag in tags if tag not in t.correction.remove]
            tags.extend(tag for tag in t.correction.add if tag not in tags)
    return effective


class FabricStore(Store):
    """The Thread log in PostgreSQL (``fabric_thread``).

    Every write holds the ``fabric`` store lock until it commits and issues
    ``seq`` as ``max(seq) + 1`` under it, so seqs have no gaps and a reader
    never sees a higher seq before a lower one: a consumer that bookmarks the
    last seq it read can never skip a Thread (ADR-033).
    """

    lock_name = "fabric"

    def append(self, threads: list[ThreadDraft]) -> list[Thread]:
        """Append all drafts atomically; identical retries return original seqs."""
        with self._write() as conn:
            return self._append_in(conn, threads)

    def epoch(self) -> str:
        """A durable generation ID, replaced together with the Fabric database."""
        with self._read() as conn:
            return _epoch_in(conn)

    def read_snapshot(self) -> tuple[list[Thread], str]:
        """Read the full log and its generation at one point in time."""
        with self._snapshot() as conn:
            return self._entries_in(
                conn, ThreadQuery(include_executions=True)
            ), _epoch_in(conn)

    def head(self) -> int:
        """The highest seq (0 for an empty log). seqs have no gaps, so it
        changes with every append (cache key)."""
        with self._read() as conn:
            return _head(conn)

    def payloads(self) -> list[tuple[int, str]]:
        """Every stored (seq, payload) in seq order, without validating them.

        For readers that must report damaged rows instead of failing on them.
        """
        with self._read() as conn:
            rows = conn.execute(
                "SELECT seq, payload FROM fabric_thread ORDER BY seq"
            ).fetchall()
        return [(int(row["seq"]), str(row["payload"])) for row in rows]

    def edit(self, build: Callable[[list[Thread]], list[ThreadDraft]]) -> list[Thread]:
        """Validate against the entire log and append under the same write lock.

        ``build`` runs inside the write transaction: it must not call other
        stores or do slow I/O.
        """
        with self._write() as conn:
            return self._append_in(
                conn,
                build(self._entries_in(conn, ThreadQuery(include_executions=True))),
            )

    def web_edit(
        self, build: Callable[[list[Thread], set[str]], list[ThreadDraft]]
    ) -> list[Thread]:
        """Build against current effective rows and append under one write lock.

        Provenance lives beside the immutable payload, without changing the shared
        Thread schema. Older or non-web corrections are deliberately unmarked.
        Like ``edit``, ``build`` must not call other stores.
        """
        with self._write() as conn:
            marked = {
                str(row["thread_id"])
                for row in conn.execute(
                    "SELECT thread_id FROM fabric_web_tag_correction"
                ).fetchall()
            }
            drafts = build(
                self._entries_in(conn, ThreadQuery(include_executions=True)), marked
            )
            result = self._append_in(conn, drafts)
            if drafts:
                conn.cursor().executemany(
                    "INSERT INTO fabric_web_tag_correction (thread_id) VALUES (%s)"
                    " ON CONFLICT DO NOTHING",
                    [(row.thread_id,) for row in result if row.correction is not None],
                )
            return result

    def _append_in(self, conn: Conn, threads: list[ThreadDraft]) -> list[Thread]:
        batch: dict[str, tuple[ThreadDraft, str]] = {}
        for supplied in threads:
            item = ThreadDraft.model_validate(supplied.model_dump(mode="python"))
            payload = _canonical(item)
            if item.thread_id in batch and batch[item.thread_id][1] != payload:
                raise ThreadConflict(item.thread_id)
            batch[item.thread_id] = (item, payload)
        self._validate_references(conn, batch)
        result: dict[str, Thread] = {}
        head: int | None = None
        for key, (item, payload) in batch.items():
            row = conn.execute(
                "SELECT seq, payload FROM fabric_thread WHERE thread_id=%s", (key,)
            ).fetchone()
            if row is not None:
                if (
                    _canonical(ThreadDraft.model_validate_json(row["payload"]))
                    != payload
                ):
                    raise ThreadConflict(key)
                seq = int(row["seq"])
            else:
                if head is None:
                    # Under the store lock: no other writer can take this seq,
                    # and ours becomes visible before any later one is issued.
                    head = _head(conn)
                    # A log with Threads always has a generation, even if an
                    # import left it out.
                    conn.execute(
                        "INSERT INTO fabric_meta (key, value) VALUES ('epoch', %s)"
                        " ON CONFLICT (key) DO NOTHING",
                        ("fab_" + uuid.uuid4().hex,),
                    )
                head += 1
                seq = head
                conn.execute(
                    "INSERT INTO fabric_thread (seq, thread_id, payload)"
                    " VALUES (%s, %s, %s)",
                    (seq, key, payload),
                )
            result[key] = Thread.model_validate({**item.model_dump(), "seq": seq})
        return [result[t.thread_id] for t in threads]

    @staticmethod
    def _validate_references(
        conn: Conn, batch: dict[str, tuple[ThreadDraft, str]]
    ) -> None:
        targets = {key: item for key, (item, _) in batch.items()}
        edges: dict[str, set[str]] = {key: set() for key in batch}
        for key, (item, _) in batch.items():
            refs = [
                ("resolves", item.resolves),
                ("blocked_by", item.blocked_by),
                ("retracts", item.retracts),
                ("correction", item.correction.target if item.correction else None),
                ("executes", item.executes),
                ("updates", item.updates),
                ("amends", item.amends),
            ]
            for field, target_id in refs:
                if target_id is None:
                    continue
                if target_id == key:
                    raise InvalidReference(f"{field}: self reference")
                if target_id not in targets:
                    row = conn.execute(
                        "SELECT payload FROM fabric_thread WHERE thread_id=%s",
                        (target_id,),
                    ).fetchone()
                    if row is None:
                        raise InvalidReference(f"{field}: missing target")
                    targets[target_id] = ThreadDraft.model_validate_json(row["payload"])
                if target_id in batch:
                    edges[key].add(target_id)
                target = targets[target_id]
                if field in ("resolves", "blocked_by") and target.kind != "요청":
                    raise InvalidReference(f"{field}: target is not a request")
                if field == "retracts" and (
                    target.kind == "거절" or target.retracts is not None
                ):
                    raise InvalidReference("retracts: invalid target")
                if field == "amends" and (
                    target.kind != "요청" or target.retracts is not None
                ):
                    raise InvalidReference("amends: target is not a request fact")
                if field == "updates" and target.kind != "일정":
                    raise InvalidReference("updates: target is not a schedule")
                if field == "executes" and target.kind in ("실행", "태그정정", "거절"):
                    raise InvalidReference("executes: target is not a business fact")
        remaining = {key: set(value) for key, value in edges.items()}
        while remaining:
            ready = {key for key, value in remaining.items() if not value}
            if not ready:
                raise InvalidReference("reference cycle")
            remaining = {
                key: value - ready
                for key, value in remaining.items()
                if key not in ready
            }

    def entries(self, query: ThreadQuery) -> list[Thread]:
        """Read immutable facts in occurrence, recording, sequence order."""
        query = ThreadQuery.model_validate(query.model_dump())
        with self._read() as conn:
            return self._entries_in(conn, query)

    @staticmethod
    def _entries_in(conn: Conn, query: ThreadQuery) -> list[Thread]:
        rows = conn.execute("SELECT seq, payload FROM fabric_thread").fetchall()
        result = [
            Thread.model_validate({**json.loads(row["payload"]), "seq": row["seq"]})
            for row in rows
        ]
        result.sort(key=lambda t: (t.occurred_at, t.recorded_at, t.seq))
        effective = effective_tags(result)
        result = [t.model_copy(update={"tags": effective[t.thread_id]}) for t in result]
        result = [
            t
            for t in result
            if t.seq > query.after_seq
            and (t.kind != "실행" or query.include_executions or query.kind == "실행")
            and (query.kind is None or t.kind == query.kind)
            and (query.since is None or t.occurred_at >= query.since)
            and (query.until is None or t.occurred_at < query.until)
            and (query.tag is None or query.tag in t.tags)
        ]
        return sorted(result, key=lambda t: (t.occurred_at, t.recorded_at, t.seq))

    def state(self, tag: str) -> "TagState":
        """Return the current deterministic state for one exact tag."""
        from .state import project

        return project(tag, self.entries(ThreadQuery()))

    def contact_statistics(
        self, tag: str, *, since: datetime | None = None, until: datetime | None = None
    ) -> "ContactStatistics":
        """Count active events for a tag and find their latest occurrence."""
        snapshot = self.entries(ThreadQuery())
        retracted = {t.retracts for t in snapshot if t.retracts is not None}
        events = [
            t
            for t in snapshot
            if tag in t.tags
            and t.thread_id not in retracted
            and t.retracts is None
            and t.kind not in ("태그정정", "거절", "실행")
            and (since is None or t.occurred_at >= since)
            and (until is None or t.occurred_at < until)
        ]
        return ContactStatistics(
            len(events), max((t.occurred_at for t in events), default=None)
        )


@dataclass(frozen=True)
class ContactStatistics:
    """Number of active events and latest occurrence in the selected interval."""

    count: int
    latest: datetime | None
