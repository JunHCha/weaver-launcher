"""``pipeline_stage_run``: one row per attempt of a stage for a source.

The newest attempt of a (source, stage) pair is its current state. ``waiting``
opens an attempt unless one is already open; ``start`` turns an open waiting or
held attempt into running and otherwise starts a new attempt (an attempt left
running by a crashed worker is closed as ``interrupted`` first); ``begin``, a
job handler's first step, keeps an attempt its own job already runs or resumes
one it parked, keeping its start. ``done``, ``failed`` and ``held`` close or
park the open attempt; ``recode`` renames a failed attempt's error. Every
change takes a transaction-level advisory lock on the source, so two units
creating the first attempt of a stage at once serialize instead of colliding.

``StageRuns`` writes only inside a Unit of Work, and every transition (a new
attempt, or an attempt whose state changes) publishes ``stage.changed``
(subject: the source; payload: stage, state, attempt) in that same unit, so a
transition is announced exactly when it commits and never when it rolls back.
``recode`` changes no state and publishes nothing. ``StageHistory`` reads.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal, get_args

from weaver.db import locks
from weaver.db.conn import Conn

if TYPE_CHECKING:
    from weaver.db.database import UnitOfWork

Stage = Literal[
    "collect", "interpret", "summarize", "review", "approve", "fabric", "wiki"
]
StageState = Literal["waiting", "running", "done", "failed", "held"]
STAGES: tuple[Stage, ...] = get_args(Stage)
STAGE_STATES: tuple[StageState, ...] = get_args(StageState)
_OPEN = ("waiting", "running", "held")


class StageNotOpen(LookupError):
    """No waiting, running or held attempt exists for this source and stage."""


@dataclass(frozen=True)
class StageRun:
    source_id: str
    stage: Stage
    attempt: int
    state: StageState
    started_at: datetime | None
    finished_at: datetime | None
    updated_at: datetime
    error_code: str | None
    error_detail: str | None
    job_id: int | None


_COLUMNS = (
    "source_id, stage, attempt, state, started_at, finished_at, updated_at,"
    " error_code, error_detail, job_id"
)


class StageHistory:
    """Reads of ``pipeline_stage_run`` on any connection."""

    def __init__(self, conn: Conn) -> None:
        self.conn = conn

    def for_source(self, source_id: str) -> list[StageRun]:
        """Every attempt for the source, in pipeline order then attempt order."""
        rows = self.conn.execute(
            f"SELECT {_COLUMNS} FROM pipeline_stage_run WHERE source_id = %s"
            " ORDER BY array_position(%s, stage), attempt",
            (source_id, list(STAGES)),
        ).fetchall()
        return [StageRun(**row) for row in rows]

    def summary(self) -> dict[Stage, dict[StageState, int]]:
        """Sources per stage and current state (newest attempt only)."""
        counts: dict[Stage, dict[StageState, int]] = {
            stage: dict.fromkeys(STAGE_STATES, 0) for stage in STAGES
        }
        rows = self.conn.execute(
            "SELECT stage, state, count(*) AS n FROM ("
            " SELECT DISTINCT ON (source_id, stage) stage, state"
            " FROM pipeline_stage_run ORDER BY source_id, stage, attempt DESC"
            ") latest GROUP BY stage, state"
        ).fetchall()
        for row in rows:
            counts[row["stage"]][row["state"]] = int(row["n"])
        return counts


class StageRuns(StageHistory):
    """Stage transitions in ``uow``, each published as ``stage.changed``."""

    def __init__(self, uow: "UnitOfWork") -> None:
        super().__init__(uow.conn)
        self.uow = uow
        self.clock = uow.clock

    def waiting(
        self, source_id: str, stage: Stage, *, job_id: int | None = None
    ) -> StageRun:
        current = self._current(source_id, stage)
        if current is not None and current.state in _OPEN:
            return current
        return self._insert(source_id, stage, current, "waiting", job_id)

    def start(
        self, source_id: str, stage: Stage, *, job_id: int | None = None
    ) -> StageRun:
        current = self._current(source_id, stage)
        now = self.clock()
        if current is not None and current.state in ("waiting", "held"):
            return self._update(
                current,
                "state = 'running', started_at = %(now)s,"
                " job_id = COALESCE(%(job_id)s, job_id),"
                " error_code = NULL, error_detail = NULL",
                {"now": now, "job_id": job_id},
            )
        if current is not None and current.state == "running":
            self._update(
                current,
                "state = 'failed', finished_at = %(now)s, error_code = 'interrupted'",
                {"now": now},
            )
        return self._insert(source_id, stage, current, "running", job_id)

    def begin(self, source_id: str, stage: Stage, *, job_id: int) -> StageRun:
        """A job's handler starts the stage: ``start``, except for an attempt
        of this same job. One it already runs (a reclaimed or deferred job)
        stays as it is; one it parked (``held``, released by the gate or the
        policy) runs again with its first ``started_at``. A rerun neither adds
        an attempt nor restarts the attempt's duration."""
        current = self._current(source_id, stage)
        if current is not None and current.job_id == job_id:
            if current.state == "running":
                return current
            if current.state == "held":
                return self._update(
                    current,
                    "state = 'running', started_at = COALESCE(started_at, %(now)s),"
                    " error_code = NULL, error_detail = NULL",
                    {"now": self.clock()},
                )
        return self.start(source_id, stage, job_id=job_id)

    def done(self, source_id: str, stage: Stage) -> StageRun:
        return self._close(source_id, stage, "done", None, None)

    def failed(
        self, source_id: str, stage: Stage, *, code: str, detail: str | None = None
    ) -> StageRun:
        return self._close(source_id, stage, "failed", code, detail)

    def recode(self, source_id: str, stage: Stage, *, code: str) -> StageRun:
        """Name the error of the newest attempt, which has already failed (a
        job's final failure after a retry closed its attempt); ``finished_at``
        stays. Raises ``StageNotOpen`` when the newest attempt has not failed."""
        current = self._current(source_id, stage)
        if current is None or current.state != "failed":
            raise StageNotOpen(f"{stage} has no failed attempt for {source_id}")
        return self._update(current, "error_code = %(code)s", {"code": code})

    def held(
        self, source_id: str, stage: Stage, *, code: str, detail: str | None = None
    ) -> StageRun:
        current = self._open(source_id, stage)
        return self._update(
            current,
            "state = 'held', error_code = %(code)s, error_detail = %(detail)s",
            {"code": code, "detail": detail},
        )

    def _current(self, source_id: str, stage: Stage) -> StageRun | None:
        self.conn.execute(
            "SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
            (locks.STAGE_NAMESPACE, source_id),
        )
        row = self.conn.execute(
            f"SELECT {_COLUMNS} FROM pipeline_stage_run"
            " WHERE source_id = %s AND stage = %s"
            " ORDER BY attempt DESC LIMIT 1 FOR UPDATE",
            (source_id, stage),
        ).fetchone()
        return None if row is None else StageRun(**row)

    def _open(self, source_id: str, stage: Stage) -> StageRun:
        current = self._current(source_id, stage)
        if current is None or current.state not in _OPEN:
            raise StageNotOpen(f"{stage} has no open attempt for {source_id}")
        return current

    def _close(
        self,
        source_id: str,
        stage: Stage,
        state: StageState,
        code: str | None,
        detail: str | None,
    ) -> StageRun:
        current = self._open(source_id, stage)
        return self._update(
            current,
            "state = %(state)s, finished_at = %(now)s,"
            " error_code = %(code)s, error_detail = %(detail)s",
            {"state": state, "now": self.clock(), "code": code, "detail": detail},
        )

    def _insert(
        self,
        source_id: str,
        stage: Stage,
        current: StageRun | None,
        state: StageState,
        job_id: int | None,
    ) -> StageRun:
        now = self.clock()
        row = self.conn.execute(
            "INSERT INTO pipeline_stage_run (source_id, stage, attempt, state,"
            " started_at, updated_at, job_id) VALUES (%s, %s, %s, %s, %s, %s, %s)"
            f" RETURNING {_COLUMNS}",
            (
                source_id,
                stage,
                1 if current is None else current.attempt + 1,
                state,
                now if state == "running" else None,
                now,
                job_id,
            ),
        ).fetchone()
        assert row is not None
        run = StageRun(**row)
        self._announce(run)
        return run

    def _update(
        self, current: StageRun, assignments: str, params: dict[str, object]
    ) -> StageRun:
        row = self.conn.execute(
            f"UPDATE pipeline_stage_run SET {assignments}, updated_at = %(updated)s"
            " WHERE source_id = %(source_id)s AND stage = %(stage)s"
            f" AND attempt = %(attempt)s RETURNING {_COLUMNS}",
            {
                **params,
                "updated": self.clock(),
                "source_id": current.source_id,
                "stage": current.stage,
                "attempt": current.attempt,
            },
        ).fetchone()
        assert row is not None
        run = StageRun(**row)
        if run.state != current.state:
            self._announce(run)
        return run

    def _announce(self, run: StageRun) -> None:
        from weaver.events import topics  # topics names the stage types

        payload: topics.StageChangedPayload = {
            "stage": run.stage,
            "state": run.state,
            "attempt": run.attempt,
        }
        self.uow.publish(
            topics.STAGE_CHANGED, subject_id=run.source_id, payload=payload
        )
