"""Outbox rows written inside a Unit of Work, and replay after a sequence.

``seq`` comes from a single counter row updated in the writing transaction.
That row lock is held until COMMIT, so sequence numbers become visible in
order and without gaps: a reader that has seen ``n`` can never later find a
committed event below ``n``. The ``NOTIFY`` carries only the newest ``seq``;
listeners always re-read the table, so a lost notification loses nothing.

Old events are pruned (``prune_events``, the daily ``outbox.prune`` job) from
the low end only, and the highest pruned ``seq`` is kept in
``outbox_sequence.pruned_through``. A subscriber resuming from below it has
missed events that no longer exist; ``Truncated`` tells it so.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg.types.json import Jsonb

from weaver.db.conn import Conn

CHANNEL = "weaver_events"


@dataclass(frozen=True)
class NewEvent:
    topic: str
    subject_id: str | None
    payload: dict[str, object]


@dataclass(frozen=True)
class Truncated:
    """Events ``after_seq + 1`` up to ``through`` were pruned before delivery."""

    after_seq: int
    through: int


@dataclass(frozen=True)
class Event:
    seq: int
    topic: str
    subject_id: str | None
    payload: dict[str, Any]
    created_at: datetime


def append_events(conn: Conn, events: Sequence[NewEvent], now: datetime) -> list[int]:
    """Write events in order inside the caller's transaction; return their seqs."""
    if not events:
        return []
    row = conn.execute(
        "UPDATE outbox_sequence SET last_seq = last_seq + %s RETURNING last_seq",
        (len(events),),
    ).fetchone()
    assert row is not None, "outbox_sequence row is created by migration 0001"
    last = int(row["last_seq"])
    first = last - len(events) + 1
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO outbox_event (seq, topic, subject_id, payload, created_at)"
            " VALUES (%s, %s, %s, %s, %s)",
            [
                (
                    first + index,
                    event.topic,
                    event.subject_id,
                    Jsonb(event.payload),
                    now,
                )
                for index, event in enumerate(events)
            ],
        )
    conn.execute("SELECT pg_notify(%s, %s)", (CHANNEL, str(last)))
    return list(range(first, last + 1))


def read_events(conn: Conn, after_seq: int, *, limit: int = 500) -> list[Event]:
    """Committed events with ``seq > after_seq`` in ascending order."""
    rows = conn.execute(
        "SELECT seq, topic, subject_id, payload, created_at FROM outbox_event"
        " WHERE seq > %s ORDER BY seq LIMIT %s",
        (after_seq, limit),
    ).fetchall()
    return [Event(**row) for row in rows]


def head_seq(conn: Conn) -> int:
    """The newest committed ``seq`` (0 when no event was ever written)."""
    row = conn.execute("SELECT last_seq FROM outbox_sequence").fetchone()
    assert row is not None
    return int(row["last_seq"])


def pruned_through(conn: Conn) -> int:
    """The highest ``seq`` deleted by pruning (0 when nothing was pruned)."""
    row = conn.execute("SELECT pruned_through FROM outbox_sequence").fetchone()
    assert row is not None
    return int(row["pruned_through"])


def prune_events(conn: Conn, before: datetime) -> int:
    """Delete the oldest events, up to the last one created before ``before``.

    Only a prefix of the sequence is removed, so delivery stays gap-free above
    ``pruned_through``. Returns how many events were deleted.
    """
    row = conn.execute(
        "SELECT max(seq) AS through FROM outbox_event WHERE created_at < %s",
        (before,),
    ).fetchone()
    if row is None or row["through"] is None:
        return 0
    through = int(row["through"])
    deleted = conn.execute(
        "DELETE FROM outbox_event WHERE seq <= %s", (through,)
    ).rowcount
    conn.execute(
        "UPDATE outbox_sequence SET pruned_through = greatest(pruned_through, %s)",
        (through,),
    )
    return deleted
