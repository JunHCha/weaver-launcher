"""Durable Action outbox in PostgreSQL, separate from the Fabric log.

Fabric holds immutable facts. An Action is a command whose execution state
changes (attempts, results), so it lives here. The outbox is derived: the
engine can enqueue the same Actions again from Fabric, and idempotency keys
make a replay a no-op. Tables: ``action_outbox`` and ``action_meta``.
"""

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import TypeAdapter

from weaver.db.conn import Conn
from weaver.db.store import Store, storable
from weaver.schema import CalendarPayload
from weaver.schema.models import ActionKind

type Status = Literal["pending", "completed", "failed", "skipped"]
TERMINAL: tuple[Status, ...] = ("completed", "failed", "skipped")


def action_id_for(key: str) -> str:
    """Stable ID derived from the idempotency key, so a rebuilt outbox agrees."""
    return "act_" + hashlib.sha256(key.encode()).hexdigest()[:32]


def execution_thread_id(action_id: str) -> str:
    """The Fabric ``실행`` Thread that records this Action's result."""
    return "exe_" + action_id.removeprefix("act_")


@dataclass(frozen=True)
class NewAction:
    """An Action to enqueue. ``status`` is not pending only when a recorded
    execution already exists for it (a rebuilt outbox must not run it again).
    """

    kind: ActionKind
    thread_id: str
    seq: int
    source_id: str
    payload: CalendarPayload
    lineage: str
    position: int
    status: Status = "pending"
    attempts: int = 0
    error: str | None = None
    external_id: str | None = None

    @property
    def idempotency_key(self) -> str:
        return f"{self.kind}:{self.lineage}:{self.position}"

    @property
    def action_id(self) -> str:
        return action_id_for(self.idempotency_key)


@dataclass(frozen=True)
class ActionRecord:
    action_id: str
    idempotency_key: str
    kind: ActionKind
    thread_id: str
    seq: int
    source_id: str
    input_version: int
    payload: CalendarPayload
    lineage: str
    position: int
    status: Status
    attempts: int
    next_attempt_at: float | None
    error: str | None
    external_id: str | None


_COLUMNS = (
    "action_id, idempotency_key, kind, thread_id, seq, source_id, input_version,"
    " payload, lineage, position, status, attempts, next_attempt_at, error,"
    " external_id"
)


_KIND: TypeAdapter[ActionKind] = TypeAdapter(ActionKind)
_STATUS: TypeAdapter[Status] = TypeAdapter(Status)


def _record(row: Mapping[str, Any]) -> ActionRecord:
    return ActionRecord(
        action_id=str(row["action_id"]),
        idempotency_key=str(row["idempotency_key"]),
        kind=_KIND.validate_python(str(row["kind"])),
        thread_id=str(row["thread_id"]),
        seq=int(row["seq"]),
        source_id=str(row["source_id"]),
        input_version=int(row["input_version"]),
        payload=CalendarPayload.model_validate_json(str(row["payload"])),
        lineage=str(row["lineage"]),
        position=int(row["position"]),
        status=_STATUS.validate_python(str(row["status"])),
        attempts=int(row["attempts"]),
        next_attempt_at=(
            None if row["next_attempt_at"] is None else float(row["next_attempt_at"])
        ),
        error=None if row["error"] is None else str(row["error"]),
        external_id=None if row["external_id"] is None else str(row["external_id"]),
    )


def _meta(conn: Conn, key: str) -> int | None:
    row = conn.execute("SELECT value FROM action_meta WHERE key=%s", (key,)).fetchone()
    return None if row is None else int(row["value"])


class ActionOutbox(Store):
    """Actions plus the Fabric cursor the engine has fully processed."""

    lock_name = "action_outbox"

    # ---- cursor and baseline -------------------------------------------------------

    def cursor(self) -> int:
        with self._read() as conn:
            return _meta(conn, "cursor") or 0

    def baseline(self) -> int | None:
        """Fabric head when this outbox was created beside legacy schedule files.

        Schedules at or below it predate the Action path (the old phone flow may
        already have registered them) and are never enqueued. ``None`` means the
        outbox has not been initialized.
        """
        with self._read() as conn:
            return _meta(conn, "baseline")

    def initialize(self, baseline: int) -> None:
        """Record the baseline once; later calls keep the first value."""
        with self._write() as conn:
            if _meta(conn, "baseline") is None:
                conn.execute(
                    "INSERT INTO action_meta VALUES ('baseline', %s)", (baseline,)
                )
                conn.execute(
                    "INSERT INTO action_meta VALUES ('cursor', %s)"
                    " ON CONFLICT (key) DO NOTHING",
                    (baseline,),
                )

    def reset_cursor(self) -> None:
        """Replay Fabric from the start; idempotency keys prevent duplicates."""
        with self._write() as conn:
            _set_cursor(conn, 0)

    # ---- enqueue ---------------------------------------------------------------------

    def commit(self, actions: Sequence[NewAction], cursor: int) -> int:
        """Enqueue the Actions and advance the cursor in one transaction.

        An Action whose idempotency key already exists is left untouched.
        Returns the number of Actions actually inserted.
        """
        inserted = 0
        with self._write() as conn:
            for item in actions:
                cur = conn.execute(
                    f"INSERT INTO action_outbox ({_COLUMNS}) VALUES"
                    " (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL,%s,%s)"
                    " ON CONFLICT (idempotency_key) DO NOTHING",
                    (
                        item.action_id,
                        item.idempotency_key,
                        item.kind,
                        item.thread_id,
                        item.seq,
                        item.source_id,
                        item.position + 1,
                        item.payload.model_dump_json(),
                        item.lineage,
                        item.position,
                        item.status,
                        item.attempts,
                        item.error,
                        item.external_id,
                    ),
                )
                inserted += cur.rowcount
            current = _meta(conn, "cursor") or 0
            _set_cursor(conn, max(current, cursor))
        return inserted

    # ---- queries ---------------------------------------------------------------------

    def get(self, action_id: str) -> ActionRecord | None:
        with self._read() as conn:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM action_outbox WHERE action_id=%s",
                (action_id,),
            ).fetchone()
        return None if row is None else _record(row)

    def lineage(self, lineage: str) -> list[ActionRecord]:
        with self._read() as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM action_outbox WHERE lineage=%s"
                " ORDER BY position",
                (lineage,),
            ).fetchall()
        return [_record(row) for row in rows]

    def all(self) -> list[ActionRecord]:
        with self._read() as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM action_outbox ORDER BY row_id"
            ).fetchall()
        return [_record(row) for row in rows]

    def fingerprint_rows(self) -> list[tuple[object, ...]]:
        """Every Action and cursor/baseline value at one point in time."""
        with self._snapshot() as conn:
            actions = conn.execute(
                f'SELECT {_COLUMNS} FROM action_outbox ORDER BY action_id COLLATE "C"'
            ).fetchall()
            meta = conn.execute(
                'SELECT key, value FROM action_meta ORDER BY key COLLATE "C"'
            ).fetchall()
        return [tuple(row.values()) for row in actions] + [
            tuple(row.values()) for row in meta
        ]

    def dispatchable(
        self, now: float, lineage: str | None = None
    ) -> list[tuple[ActionRecord, str | None]]:
        """Pending Actions the phone may run now, with the event they target.

        Within a lineage Actions run strictly in order, so only the first
        unfinished one is offered. An update or remove also needs the event the
        earlier register created.
        """
        offered: list[tuple[ActionRecord, str | None]] = []
        by_lineage: dict[str, list[ActionRecord]] = {}
        for record in self.lineage(lineage) if lineage is not None else self.all():
            by_lineage.setdefault(record.lineage, []).append(record)
        for records in by_lineage.values():
            records.sort(key=lambda r: r.position)
            event: str | None = None
            for record in records:
                if record.status == "completed" and record.kind != "calendar.remove":
                    event = record.external_id
                if record.status == "completed" and record.kind == "calendar.remove":
                    event = None
                if record.status != "pending":
                    continue
                if record.next_attempt_at is not None and record.next_attempt_at > now:
                    break
                if record.kind == "calendar.register":
                    offered.append((record, None))
                elif event is not None:
                    offered.append((record, event))
                break
        return sorted(offered, key=lambda item: item[0].seq)

    # ---- results ---------------------------------------------------------------------

    def finish(
        self,
        action_id: str,
        *,
        outcome: Literal["completed", "failed"],
        external_id: str | None,
        error: str | None,
        attempts: int,
    ) -> None:
        """Record a terminal result; a later Action that lost its target is skipped."""
        with self._write() as conn:
            conn.execute(
                "UPDATE action_outbox SET status=%s, external_id=%s, error=%s,"
                " attempts=%s, next_attempt_at=NULL"
                " WHERE action_id=%s AND status='pending'",
                # Phone-supplied text: NUL cannot be stored in PostgreSQL text.
                (outcome, storable(external_id), storable(error), attempts, action_id),
            )
            row = conn.execute(
                "SELECT lineage FROM action_outbox WHERE action_id=%s", (action_id,)
            ).fetchone()
            if row is not None and outcome == "failed":
                _skip_orphans(conn, str(row["lineage"]))

    def record_error(self, action_id: str, error: str, next_attempt_at: float) -> None:
        """A server-side failure to record a result; the Action stays pending."""
        with self._write() as conn:
            conn.execute(
                "UPDATE action_outbox SET attempts = attempts + 1, error=%s,"
                " next_attempt_at=%s WHERE action_id=%s AND status='pending'",
                (error, next_attempt_at, action_id),
            )


def _set_cursor(conn: Conn, value: int) -> None:
    conn.execute(
        "INSERT INTO action_meta VALUES ('cursor', %s)"
        " ON CONFLICT (key) DO UPDATE SET value=excluded.value",
        (value,),
    )


def _skip_orphans(conn: Conn, lineage: str) -> None:
    """Mark updates and removes skipped when no event exists to act on."""
    rows = conn.execute(
        "SELECT action_id, kind, status FROM action_outbox WHERE lineage=%s"
        " ORDER BY position",
        (lineage,),
    ).fetchall()
    has_event = False
    for row in rows:
        if row["status"] == "completed":
            has_event = row["kind"] != "calendar.remove"
        elif (
            row["status"] == "pending"
            and row["kind"] != "calendar.register"
            and not has_event
        ):
            conn.execute(
                "UPDATE action_outbox SET status='skipped', error='no_event'"
                " WHERE action_id=%s",
                (row["action_id"],),
            )
