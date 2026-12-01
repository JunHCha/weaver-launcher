"""The ``job`` table: idempotent registration, exclusive claims and retries.

Life cycle::

    queued --claim--> running --complete--> succeeded
                         |  \\--fail (attempts left)--> queued (after backoff)
                         |   \\-fail (no attempts left / permanent)--> failed
                         |--defer--> queued (at a later run_after)
                         |--hold(reason)--> held --resume--> queued
                         |--last attempt, on_exhausted failed--> held (exhaust)
                         |      --callback succeeds--> failed
                         |      --callback failed too often--> failed (unhandled)
                         \\-heartbeat lost--> queued, or failed past max_attempts
                              (held (exhaust) when the kind has a callback)
    queued --adopt (by a running job of its kind)--> running under that job
                         --complete--> succeeded   --release_adopted--> queued
                         \\-the adopter's heartbeat lost--> as above

``claim`` increments ``attempts``; holding or deferring a job gives the attempt
back because waiting (a closed gate, a policy refusal, a person editing) is not
the job's failure. Every hold has a reason: ``gate`` holds are released by
``LlmGate.reopen`` (through ``resume_held("gate")``), while ``policy`` and
``manual`` holds stay until resumed explicitly. ``llm`` and ``wiki`` lanes run
at most one job at a time across all workers, and the gate-dependent lanes
(``llm`` and ``wiki`` by default) are not claimed while ``llm_gate`` is closed.
Methods that finish a running job require the claiming worker to still own it
and raise ``LostJob`` otherwise, which rolls back the whole Unit of Work so a
reclaimed job's late result is discarded.

All methods run on the caller's connection; inside a Unit of Work they share its
transaction. Times come from the injected clock, never from ``now()``.
"""

import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, get_args

from psycopg.types.json import Jsonb

from weaver.db import locks
from weaver.db.clock import Clock
from weaver.db.conn import Conn

JobState = Literal["queued", "running", "succeeded", "failed", "held"]
#: Why a job is held: ``gate`` (LLM gate closed; released when it reopens),
#: ``policy`` (the LLM policy refused the input) or ``manual``.
HoldReason = Literal["gate", "policy", "manual"]
HOLD_REASONS: tuple[HoldReason, ...] = get_args(HoldReason)
#: Also stored: ``exhaust`` parks a job whose on_exhausted callback is retried.
JobHoldReason = HoldReason | Literal["exhaust"]
DEFAULT_LANE = "default"
LANE_LIMITS: Mapping[str, int] = {"llm": 1, "wiki": 1}
#: Lanes whose jobs call the LLM and so wait while the gate is closed.
GATED_LANES: tuple[str, ...] = ("llm", "wiki")
_UNFINISHED = "('queued', 'running', 'held')"
_MAX_ERROR = 4000
_MAX_BACKOFF_DOUBLINGS = 20

logger = logging.getLogger(__name__)


def _clip(text: str | None) -> str | None:
    return None if text is None else text[:_MAX_ERROR]


def _list(values: Collection[str] | None) -> list[str] | None:
    return None if values is None else list(values)


def adopted_owner(worker_id: str, job_id: int) -> str:
    """``locked_by`` of the jobs adopted by running job ``job_id``."""
    return f"{worker_id}>{job_id}"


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
    hold_reason: JobHoldReason | None
    defers: int
    exhaust_failures: int
    exhaustion_unhandled: bool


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
        gated_lanes: Collection[str] = GATED_LANES,
        backoff: timedelta = timedelta(seconds=30),
        max_backoff: timedelta = timedelta(hours=1),
    ) -> None:
        self.conn = conn
        self.clock = clock
        self.lane_limits = dict(lane_limits)
        self.gated_lanes = sorted(gated_lanes)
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
        self,
        worker_id: str,
        *,
        kinds: Collection[str] | None = None,
        lanes: Collection[str] | None = None,
    ) -> Job | None:
        """Take the oldest ready job this worker can run, or None.

        ``kinds`` and ``lanes`` restrict the candidates (None: any).
        """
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
                blocked.extend(self.gated_lanes)
            query = (
                "SELECT id FROM job WHERE state = 'queued' AND run_after <= %s"
                " AND lane <> ALL(%s)"
            )
            params: list[object] = [now, blocked]
            if kinds is not None:
                query += " AND kind = ANY(%s)"
                params.append(list(kinds))
            if lanes is not None:
                query += " AND lane = ANY(%s)"
                params.append(list(lanes))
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
        """Refresh ownership (and that of the jobs it adopted); False once the
        job was reclaimed or finished.

        Rows are locked in the order the adopting job's commit locks them:
        the adopted jobs by ascending id first, the adopting job last, so a
        heartbeat during that commit waits for it instead of deadlocking.
        """
        now = self.clock()
        self.conn.execute(
            "UPDATE job SET heartbeat_at = %s WHERE id IN (SELECT id FROM job"
            " WHERE state = 'running' AND locked_by = %s ORDER BY id FOR UPDATE)",
            (now, adopted_owner(worker_id, job_id)),
        )
        row = self.conn.execute(
            "UPDATE job SET heartbeat_at = %s WHERE id = %s"
            " AND state = 'running' AND locked_by = %s RETURNING id",
            (now, job_id, worker_id),
        ).fetchone()
        return row is not None

    # ---- adoption: a running job takes over ready jobs of its kind ----------
    #
    # A handler that serves several jobs with one piece of work (one summary
    # call for several Sources) adopts them: they run under
    # ``adopted_owner(worker, job)``, share the adopting job's heartbeat (so a
    # dead worker's adoptions go stale and are reclaimed with it) and are
    # finished with ``complete(id, adopted_owner(...))`` in the adopting job's
    # Unit of Work, or handed back with ``release_adopted``. Lock order: a
    # unit that changes adopted jobs locks their rows by ascending id, and the
    # adopting job's row (if at all) after them, as ``heartbeat`` does; the
    # worker hands the adopted jobs back before it settles a failed or held
    # adopting job.

    def adopt(
        self, job_id: int, worker_id: str, kind: str, ids: Collection[int]
    ) -> list[Job]:
        """Take the ready ``queued`` jobs among ``ids`` (of ``kind``) for the
        running job ``job_id``; jobs claimed or held meanwhile are skipped.
        Each adopted job spends an attempt, as a claim does."""
        self._owned(job_id, worker_id)
        now = self.clock()
        rows = self.conn.execute(
            "UPDATE job SET state = 'running', attempts = attempts + 1,"
            " locked_by = %(owner)s, heartbeat_at = %(now)s"
            " WHERE id IN (SELECT id FROM job WHERE id = ANY(%(ids)s)"
            "   AND id <> %(id)s AND kind = %(kind)s AND state = 'queued'"
            "   AND run_after <= %(now)s AND attempts < max_attempts"
            "   ORDER BY id FOR UPDATE SKIP LOCKED)"
            " RETURNING *",
            {
                "owner": adopted_owner(worker_id, job_id),
                "now": now,
                "ids": sorted(ids),
                "id": job_id,
                "kind": kind,
            },
        ).fetchall()
        adopted = {int(row["id"]): Job(**row) for row in rows}
        return [adopted[i] for i in ids if i in adopted]

    def release_adopted(
        self, job_id: int, worker_id: str, ids: Collection[int] | None = None
    ) -> int:
        """Requeue jobs adopted by ``job_id`` (all, or ``ids``) at once, with
        their attempt given back; return how many."""
        cursor = self.conn.execute(
            "UPDATE job SET state = 'queued', attempts = attempts - 1,"
            " run_after = %s, locked_by = NULL, heartbeat_at = NULL"
            " WHERE id IN (SELECT id FROM job WHERE state = 'running'"
            "   AND locked_by = %s AND (%s::bigint[] IS NULL OR id = ANY(%s))"
            "   ORDER BY id FOR UPDATE)",
            (
                self.clock(),
                adopted_owner(worker_id, job_id),
                None if ids is None else sorted(ids),
                None if ids is None else sorted(ids),
            ),
        )
        return cursor.rowcount

    def annotate(self, ids: Collection[int], values: Mapping[str, object]) -> int:
        """Merge ``values`` into the payload of the ``queued`` jobs among ``ids``."""
        cursor = self.conn.execute(
            "UPDATE job SET payload = payload || %s"
            " WHERE id = ANY(%s) AND state = 'queued'",
            (Jsonb(dict(values)), sorted(ids)),
        )
        return cursor.rowcount

    def retry(self, job_id: int) -> Job:
        """Queue a failed job again with all its attempts (an operator's
        explicit retry). ``ValueError`` unless it is failed, or while another
        unfinished job holds its dedupe key."""
        job = self.get(job_id)
        if job is None or job.state != "failed":
            raise ValueError("only a failed job can be retried")
        if job.dedupe_key is not None:
            other = self.conn.execute(
                f"SELECT id FROM job WHERE dedupe_key = %s AND state IN {_UNFINISHED}",
                (job.dedupe_key,),
            ).fetchone()
            if other is not None:
                raise ValueError(f"job {other['id']} with the same key is unfinished")
        row = self.conn.execute(
            "UPDATE job SET state = 'queued', attempts = 0, run_after = %s,"
            " last_error = NULL, finished_at = NULL, hold_reason = NULL,"
            " locked_by = NULL, heartbeat_at = NULL, defers = 0,"
            " exhaust_failures = 0, exhaustion_unhandled = false"
            " WHERE id = %s AND state = 'failed' RETURNING *",
            (self.clock(), job_id),
        ).fetchone()
        if row is None:
            raise ValueError("only a failed job can be retried")
        return Job(**row)

    def complete(self, job_id: int, worker_id: str) -> None:
        self._finish_owned(
            job_id,
            worker_id,
            "state = 'succeeded', finished_at = %(now)s, last_error = NULL",
            {},
        )

    def fail(
        self,
        job_id: int,
        worker_id: str,
        error: str,
        *,
        retry: bool = True,
        run_after: datetime | None = None,
    ) -> Job:
        """Requeue after backoff while attempts remain; otherwise mark failed.

        ``run_after`` replaces the queue's own backoff for this retry (a
        handler that keeps its own retry schedule, see ``RetryAt``).
        """
        current = self._owned(job_id, worker_id)
        now = self.clock()
        message = error[:_MAX_ERROR]
        if retry and current.attempts < current.max_attempts:
            if run_after is None:
                doublings = min(current.attempts - 1, _MAX_BACKOFF_DOUBLINGS)
                run_after = now + min(self.backoff * (2**doublings), self.max_backoff)
            return self._finish_owned(
                job_id,
                worker_id,
                "state = 'queued', run_after = %(run_after)s, last_error = %(error)s,"
                " defers = 0",
                {"run_after": run_after, "error": message},
            )
        return self._finish_owned(
            job_id,
            worker_id,
            "state = 'failed', finished_at = %(now)s, last_error = %(error)s,"
            " defers = 0",
            {"error": message},
        )

    def defer(
        self,
        job_id: int,
        worker_id: str,
        run_after: datetime,
        detail: str = "",
        *,
        min_delay: timedelta = timedelta(0),
    ) -> Job:
        """Run the job again at ``run_after`` (at least ``min_delay`` from now)
        without spending an attempt; counts toward ``defers``."""
        return self._finish_owned(
            job_id,
            worker_id,
            "state = 'queued', attempts = attempts - 1, run_after = %(run_after)s,"
            " last_error = %(error)s, defers = defers + 1",
            {
                "run_after": max(run_after, self.clock() + min_delay),
                "error": detail[:_MAX_ERROR] or None,
            },
        )

    # ---- exhaustion: the last attempt failed and on_exhausted must run ------

    def park_exhausted(
        self,
        job_id: int,
        worker_id: str | None,
        error: str | None,
        *,
        failures: int,
        retry_at: datetime,
    ) -> Job:
        """Hold a job whose on_exhausted callback failed until ``retry_at``.

        Works on the job running under ``worker_id`` or one already parked;
        the attempt stays spent and no lane is occupied meanwhile.
        """
        return self._exhausting(
            job_id,
            worker_id,
            "state = 'held', hold_reason = 'exhaust', run_after = %(retry_at)s,"
            " exhaust_failures = %(failures)s,"
            " last_error = coalesce(%(error)s, last_error)",
            {"retry_at": retry_at, "failures": failures, "error": _clip(error)},
        )

    def finish_exhausted(
        self, job_id: int, worker_id: str | None, error: str | None = None
    ) -> Job:
        """Record the failure after on_exhausted ran in this transaction."""
        return self._exhausting(
            job_id,
            worker_id,
            "state = 'failed', hold_reason = NULL, finished_at = %(now)s,"
            " defers = 0, last_error = coalesce(%(error)s, last_error)",
            {"error": _clip(error)},
        )

    def abandon_exhausted(
        self, job_id: int, worker_id: str | None, error: str, *, failures: int
    ) -> Job:
        """Fail the job without its on_exhausted callback (it kept failing)."""
        return self._exhausting(
            job_id,
            worker_id,
            "state = 'failed', hold_reason = NULL, finished_at = %(now)s,"
            " defers = 0, exhaustion_unhandled = true, last_error = %(error)s,"
            " exhaust_failures = %(failures)s",
            {"error": _clip(error), "failures": failures},
        )

    def due_exhaustions(
        self, kinds: Collection[str] | None = None, *, limit: int = 20
    ) -> list[Job]:
        """Parked exhaustions whose callback retry is due, oldest first."""
        rows = self.conn.execute(
            "SELECT * FROM job WHERE state = 'held' AND hold_reason = 'exhaust'"
            " AND run_after <= %s AND (%s::text[] IS NULL OR kind = ANY(%s))"
            " ORDER BY run_after, id LIMIT %s",
            (self.clock(), _list(kinds), _list(kinds), limit),
        ).fetchall()
        return [Job(**row) for row in rows]

    def unhandled_exhaustions(self, kind: str | None = None) -> list[Job]:
        """Failed jobs whose on_exhausted never succeeded (for repair jobs)."""
        rows = self.conn.execute(
            "SELECT * FROM job WHERE exhaustion_unhandled"
            " AND (%s::text IS NULL OR kind = %s) ORDER BY id",
            (kind, kind),
        ).fetchall()
        return [Job(**row) for row in rows]

    def _exhausting(
        self,
        job_id: int,
        worker_id: str | None,
        assignments: str,
        params: dict[str, object],
    ) -> Job:
        row = self.conn.execute(
            f"UPDATE job SET {assignments}, locked_by = NULL, heartbeat_at = NULL"
            " WHERE id = %(id)s AND ((state = 'running' AND locked_by = %(worker)s)"
            " OR (state = 'held' AND hold_reason = 'exhaust')) RETURNING *",
            {"id": job_id, "worker": worker_id, "now": self.clock(), **params},
        ).fetchone()
        if row is None:
            raise LostJob(f"job {job_id} is no longer awaiting its exhaustion")
        return Job(**row)

    def hold(
        self, job_id: int, worker_id: str, *, reason: HoldReason, detail: str
    ) -> Job:
        """Park a running job until it is resumed, without spending an attempt.

        A ``gate`` hold goes through ``hold_for_gate`` so it is never left held
        behind a gate that already reopened.
        """
        if reason not in HOLD_REASONS:
            raise ValueError(f"unknown hold reason: {reason}")
        if reason == "gate":
            return self.hold_for_gate(job_id, worker_id, detail)
        return self._park(job_id, worker_id, reason, detail)

    def hold_for_gate(self, job_id: int, worker_id: str, detail: str) -> Job:
        """Hold a job because the LLM gate is closed, checked under the gate lock.

        ``LlmGate.reopen`` updates the same row before requeueing gate holds,
        so the two serialize: if the gate is open by now the job goes straight
        back to the queue (attempt returned) instead of staying held forever.
        """
        gate = self.conn.execute("SELECT state FROM llm_gate FOR UPDATE").fetchone()
        if gate is not None and gate["state"] == "closed":
            return self._park(job_id, worker_id, "gate", detail)
        return self._finish_owned(
            job_id,
            worker_id,
            "state = 'queued', attempts = attempts - 1, run_after = %(now)s,"
            " last_error = %(error)s",
            {"error": detail[:_MAX_ERROR]},
        )

    def resume(self, job_id: int, *, reason: HoldReason | None = None) -> bool:
        """Requeue one held job; with ``reason``, only a job held for it.

        An ``exhaust`` hold is never resumed: its last attempt is spent.
        """
        row = self.conn.execute(
            "UPDATE job SET state = 'queued', hold_reason = NULL, run_after = %s"
            " WHERE id = %s AND state = 'held' AND hold_reason <> 'exhaust'"
            " AND (%s::text IS NULL OR hold_reason = %s) RETURNING id",
            (self.clock(), job_id, reason, reason),
        ).fetchone()
        return row is not None

    def resume_held(
        self,
        reason: HoldReason,
        *,
        lane: str | None = None,
        source_ids: Collection[str] | None = None,
    ) -> int:
        """Requeue every job held for ``reason`` (in ``lane``, for
        ``source_ids``); return how many."""
        cursor = self.conn.execute(
            "UPDATE job SET state = 'queued', hold_reason = NULL, run_after = %s"
            " WHERE state = 'held' AND hold_reason = %s"
            " AND (%s::text IS NULL OR lane = %s)"
            " AND (%s::text[] IS NULL OR source_id = ANY(%s))",
            (
                self.clock(),
                reason,
                lane,
                lane,
                _list(source_ids),
                _list(source_ids),
            ),
        )
        return cursor.rowcount

    def resume_lane(self, lane: str, *, reason: HoldReason) -> int:
        return self.resume_held(reason, lane=lane)

    def reclaim_stale(
        self, timeout: timedelta, *, exhaust_kinds: Collection[str] = ()
    ) -> list[int]:
        """Return running jobs whose heartbeat is older than ``timeout`` to the
        queue, or fail them when they have used every attempt. A job out of
        attempts whose kind is in ``exhaust_kinds`` (it has an on_exhausted
        callback) is parked as an ``exhaust`` hold instead, so the callback
        runs in its own Unit of Work and never under this statement's locks."""
        now = self.clock()
        rows = self.conn.execute(
            "UPDATE job SET"
            " state = CASE WHEN attempts < max_attempts THEN 'queued'"
            "   WHEN kind = ANY(%(exhaust)s) THEN 'held' ELSE 'failed' END,"
            " hold_reason = CASE WHEN attempts >= max_attempts"
            "   AND kind = ANY(%(exhaust)s) THEN 'exhaust' END,"
            " finished_at = CASE WHEN attempts >= max_attempts"
            "   AND kind <> ALL(%(exhaust)s) THEN %(now)s END,"
            " last_error = 'heartbeat lost: ' || locked_by,"
            " run_after = %(now)s, locked_by = NULL, heartbeat_at = NULL"
            " WHERE id IN (SELECT id FROM job WHERE state = 'running'"
            "   AND heartbeat_at < %(cutoff)s FOR UPDATE SKIP LOCKED)"
            " RETURNING id",
            {"now": now, "cutoff": now - timeout, "exhaust": list(exhaust_kinds)},
        ).fetchall()
        return sorted(int(row["id"]) for row in rows)

    def _park(
        self, job_id: int, worker_id: str, reason: HoldReason, detail: str
    ) -> Job:
        return self._finish_owned(
            job_id,
            worker_id,
            "state = 'held', hold_reason = %(reason)s, attempts = attempts - 1,"
            " last_error = %(error)s",
            {"reason": reason, "error": detail[:_MAX_ERROR]},
        )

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
