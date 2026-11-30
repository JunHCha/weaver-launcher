"""The ``job`` table: idempotent registration, exclusive claims and retries.

Life cycle::

    queued --claim--> running --complete--> succeeded
                         |  \\--fail (attempts left)--> queued (after backoff)
                         |   \\-fail (no attempts left / permanent)--> failed
                         |--hold--> held --resume--> queued
                         \\-heartbeat lost--> queued, or failed past max_attempts

``claim`` increments ``attempts``; holding a job gives the attempt back because
a closed gate is not the job's failure. ``llm`` and ``wiki`` lanes run at most
one job at a time across all workers, and the ``llm`` lane is not claimed while
``llm_gate`` is closed. Methods that finish a running job require the claiming
worker to still own it and raise ``LostJob`` otherwise, which rolls back the
whole Unit of Work so a reclaimed job's late result is discarded.

All methods run on the caller's connection; inside a Unit of Work they share its
transaction. Times come from the injected clock, never from ``now()``.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from psycopg.types.json import Jsonb

from weaver.db import locks
from weaver.db.clock import Clock
from weaver.db.conn import Conn

JobState = Literal["queued", "running", "succeeded", "failed", "held"]
DEFAULT_LANE = "default"
LANE_LIMITS: Mapping[str, int] = {"llm": 1, "wiki": 1}
_UNFINISHED = "('queued', 'running', 'held')"
_MAX_ERROR = 4000
_MAX_BACKOFF_DOUBLINGS = 20


class LostJob(RuntimeError):
    """The job is no longer running under this worker (reclaimed or finished)."""


@dataclass(frozen=True)
class Job:
    id: int
    kind: str
    lane: str
    payload: dict[str, Any]
    source_id: str | None
    state: JobState
    run_after: datetime
    attempts: int
    max_attempts: int
    locked_by: str | None
    heartbeat_at: datetime | None
    last_error: str | None
    dedupe_key: str | None
    created_at: datetime
    finished_at: datetime | None


@dataclass(frozen=True)
class Enqueued:
    id: int
    created: bool


class JobQueue:
    def __init__(
        self,
        conn: Conn,
        clock: Clock,
        *,
        lane_limits: Mapping[str, int] = LANE_LIMITS,
        backoff: timedelta = timedelta(seconds=30),
        max_backoff: timedelta = timedelta(hours=1),
    ) -> None:
        self.conn = conn
        self.clock = clock
        self.lane_limits = dict(lane_limits)
        self.backoff = backoff
        self.max_backoff = max_backoff

    def enqueue(
        self,
        kind: str,
        *,
        lane: str = DEFAULT_LANE,
        payload: Mapping[str, object] | None = None,
        source_id: str | None = None,
        run_after: datetime | None = None,
        max_attempts: int = 3,
        dedupe_key: str | None = None,
    ) -> Enqueued:
        """Register a job, or return the unfinished job with the same dedupe key."""
        if max_attempts < 1:
            raise ValueError("max_attempts: expected >= 1")
        now = self.clock()
        values = (
            kind,
            lane,
            Jsonb(dict(payload or {})),
            source_id,
            run_after or now,
            max_attempts,
            dedupe_key,
            now,
        )
        insert = (
            "INSERT INTO job (kind, lane, payload, source_id, state, run_after,"
            " max_attempts, dedupe_key, created_at)"
            " VALUES (%s, %s, %s, %s, 'queued', %s, %s, %s, %s)"
        )
        if dedupe_key is None:
            row = self.conn.execute(insert + " RETURNING id", values).fetchone()
            assert row is not None
            return Enqueued(int(row["id"]), True)
        for _ in range(5):
            row = self.conn.execute(
                insert + " ON CONFLICT (dedupe_key) WHERE dedupe_key IS NOT NULL"
                f" AND state IN {_UNFINISHED} DO NOTHING RETURNING id",
                values,
            ).fetchone()
            if row is not None:
                return Enqueued(int(row["id"]), True)
            existing = self.conn.execute(
                f"SELECT id FROM job WHERE dedupe_key = %s AND state IN {_UNFINISHED}",
                (dedupe_key,),
            ).fetchone()
            if existing is not None:
                return Enqueued(int(existing["id"]), False)
            # The conflicting job finished between the two statements; retry.
        raise RuntimeError("enqueue: dedupe key kept changing state")

    def get(self, job_id: int) -> Job | None:
        row = self.conn.execute("SELECT * FROM job WHERE id = %s", (job_id,)).fetchone()
        return None if row is None else Job(**row)

    def claim(
        self, worker_id: str, *, kinds: Collection[str] | None = None
    ) -> Job | None:
        """Take the oldest ready job this worker can run, or None."""
        now = self.clock()
        with self.conn.transaction():
            blocked: list[str] = []
            for lane, limit in sorted(self.lane_limits.items()):
                # Serialize the count-then-claim per limited lane until commit.
                self.conn.execute(
                    "SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
                    (locks.LANE_NAMESPACE, lane),
                )
                row = self.conn.execute(
                    "SELECT count(*) AS running FROM job"
                    " WHERE lane = %s AND state = 'running'",
                    (lane,),
                ).fetchone()
                assert row is not None
                if row["running"] >= limit:
                    blocked.append(lane)
            gate = self.conn.execute("SELECT state FROM llm_gate").fetchone()
            if gate is not None and gate["state"] == "closed":
                blocked.append("llm")
            query = (
                "SELECT id FROM job WHERE state = 'queued' AND run_after <= %s"
                " AND lane <> ALL(%s)"
            )
            params: list[object] = [now, blocked]
            if kinds is not None:
                query += " AND kind = ANY(%s)"
                params.append(list(kinds))
            query += " ORDER BY run_after, id LIMIT 1 FOR UPDATE SKIP LOCKED"
            row = self.conn.execute(query, params).fetchone()
            if row is None:
                return None
            claimed = self.conn.execute(
                "UPDATE job SET state = 'running', attempts = attempts + 1,"
                " locked_by = %s, heartbeat_at = %s WHERE id = %s RETURNING *",
                (worker_id, now, row["id"]),
            ).fetchone()
            assert claimed is not None
            return Job(**claimed)

    def heartbeat(self, job_id: int, worker_id: str) -> bool:
        """Refresh ownership; False once the job was reclaimed or finished."""
        row = self.conn.execute(
            "UPDATE job SET heartbeat_at = %s"
            " WHERE id = %s AND state = 'running' AND locked_by = %s RETURNING id",
            (self.clock(), job_id, worker_id),
        ).fetchone()
        return row is not None

    def complete(self, job_id: int, worker_id: str) -> None:
        self._finish_owned(
            job_id,
            worker_id,
            "state = 'succeeded', finished_at = %(now)s, last_error = NULL",
            {},
        )

    def fail(
        self, job_id: int, worker_id: str, error: str, *, retry: bool = True
    ) -> Job:
        """Requeue after backoff while attempts remain; otherwise mark failed."""
        current = self._owned(job_id, worker_id)
        now = self.clock()
        message = error[:_MAX_ERROR]
        if retry and current.attempts < current.max_attempts:
            doublings = min(current.attempts - 1, _MAX_BACKOFF_DOUBLINGS)
            delay = min(self.backoff * (2**doublings), self.max_backoff)
            return self._finish_owned(
                job_id,
                worker_id,
                "state = 'queued', run_after = %(run_after)s, last_error = %(error)s",
                {"run_after": now + delay, "error": message},
            )
        return self._finish_owned(
            job_id,
            worker_id,
            "state = 'failed', finished_at = %(now)s, last_error = %(error)s",
            {"error": message},
        )

    def hold(self, job_id: int, worker_id: str, reason: str) -> Job:
        """Park a running job (e.g. a closed LLM gate) without spending an attempt."""
        return self._finish_owned(
            job_id,
            worker_id,
            "state = 'held', attempts = attempts - 1, last_error = %(error)s",
            {"error": reason[:_MAX_ERROR]},
        )

    def hold_for_gate(self, job_id: int, worker_id: str, reason: str) -> Job:
        """Hold a job because the LLM gate is closed, checked under the gate lock.

        ``LlmGate.reopen`` updates the same row before requeueing held jobs, so
        the two serialize: if the gate is open by now the job goes straight
        back to the queue (attempt returned) instead of staying held forever.
        """
        gate = self.conn.execute("SELECT state FROM llm_gate FOR UPDATE").fetchone()
        if gate is not None and gate["state"] == "closed":
            return self.hold(job_id, worker_id, reason)
        return self._finish_owned(
            job_id,
            worker_id,
            "state = 'queued', attempts = attempts - 1, run_after = %(now)s,"
            " last_error = %(error)s",
            {"error": reason[:_MAX_ERROR]},
        )

    def resume(self, job_id: int) -> bool:
        row = self.conn.execute(
            "UPDATE job SET state = 'queued', run_after = %s"
            " WHERE id = %s AND state = 'held' RETURNING id",
            (self.clock(), job_id),
        ).fetchone()
        return row is not None

    def resume_lane(self, lane: str) -> int:
        cursor = self.conn.execute(
            "UPDATE job SET state = 'queued', run_after = %s"
            " WHERE lane = %s AND state = 'held'",
            (self.clock(), lane),
        )
        return cursor.rowcount

    def reclaim_stale(self, timeout: timedelta) -> list[int]:
        """Return running jobs whose heartbeat is older than ``timeout`` to the
        queue, or fail them when they have used every attempt."""
        now = self.clock()
        rows = self.conn.execute(
            "UPDATE job SET"
            " state = CASE WHEN attempts >= max_attempts"
            "   THEN 'failed' ELSE 'queued' END,"
            " finished_at = CASE WHEN attempts >= max_attempts"
            "   THEN %(now)s ELSE NULL END,"
            " last_error = 'heartbeat lost: ' || locked_by,"
            " run_after = %(now)s, locked_by = NULL, heartbeat_at = NULL"
            " WHERE id IN (SELECT id FROM job WHERE state = 'running'"
            "   AND heartbeat_at < %(cutoff)s FOR UPDATE SKIP LOCKED)"
            " RETURNING id",
            {"now": now, "cutoff": now - timeout},
        ).fetchall()
        return sorted(int(row["id"]) for row in rows)

    def _owned(self, job_id: int, worker_id: str) -> Job:
        row = self.conn.execute(
            "SELECT * FROM job WHERE id = %s AND state = 'running'"
            " AND locked_by = %s FOR UPDATE",
            (job_id, worker_id),
        ).fetchone()
        if row is None:
            raise LostJob(f"job {job_id} is not running under {worker_id}")
        return Job(**row)

    def _finish_owned(
        self, job_id: int, worker_id: str, assignments: str, params: dict[str, object]
    ) -> Job:
        row = self.conn.execute(
            f"UPDATE job SET {assignments}, locked_by = NULL, heartbeat_at = NULL"
            " WHERE id = %(id)s AND state = 'running' AND locked_by = %(worker)s"
            " RETURNING *",
            {"id": job_id, "worker": worker_id, "now": self.clock(), **params},
        ).fetchone()
        if row is None:
            raise LostJob(f"job {job_id} is not running under {worker_id}")
        return Job(**row)
