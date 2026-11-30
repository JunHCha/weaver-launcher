"""Scheduler: turns due schedules into jobs; it never runs work itself.

Each schedule has a name, an interval and the job it registers. ``tick`` runs
in one Unit of Work under a transaction-level advisory lock, so concurrent
schedulers take turns and a second one simply skips the tick. A due schedule
registers its job with the dedupe key ``schedule:<name>`` (no second copy while
one is unfinished) and moves ``next_run_at`` past now, skipping missed slots
instead of bursting after downtime. A new schedule is due at registration;
re-registering keeps the stored next run.
"""

import logging
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from weaver.db import locks
from weaver.db.database import Database
from weaver.jobs.queue import DEFAULT_LANE

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Schedule:
    name: str
    every: timedelta
    kind: str
    lane: str = DEFAULT_LANE
    payload: Mapping[str, object] = field(default_factory=dict)
    max_attempts: int = 3

    def __post_init__(self) -> None:
        if self.every <= timedelta(0):
            raise ValueError(f"schedule {self.name}: interval must be positive")

    @property
    def dedupe_key(self) -> str:
        return f"schedule:{self.name}"


class Scheduler:
    def __init__(
        self,
        database: Database,
        schedules: Sequence[Schedule],
        *,
        poll_interval: float = 5.0,
    ) -> None:
        names = [schedule.name for schedule in schedules]
        if len(set(names)) != len(names):
            raise ValueError("schedule names must be unique")
        self.database = database
        self.schedules = {schedule.name: schedule for schedule in schedules}
        self.poll_interval = poll_interval
        self._stopping = threading.Event()

    def register(self) -> None:
        """Store each schedule; existing rows keep their next run time."""
        with self.database.uow() as uow:
            now = uow.clock()
            for schedule in self.schedules.values():
                uow.conn.execute(
                    "INSERT INTO schedule (name, interval_seconds, next_run_at)"
                    " VALUES (%s, %s, %s) ON CONFLICT (name)"
                    " DO UPDATE SET interval_seconds = EXCLUDED.interval_seconds",
                    (schedule.name, schedule.every.total_seconds(), now),
                )

    def tick(self) -> list[int]:
        """Enqueue every due schedule; return the job IDs created or matched.

        Returns an empty list without doing anything when another scheduler
        holds the tick lock.
        """
        with self.database.uow() as uow:
            row = uow.conn.execute(
                "SELECT pg_try_advisory_xact_lock(%s, %s) AS locked",
                (locks.NAMESPACE, locks.SCHEDULER),
            ).fetchone()
            if row is None or not row["locked"]:
                return []
            now = uow.clock()
            due = uow.conn.execute(
                "SELECT name, next_run_at FROM schedule"
                " WHERE name = ANY(%s) AND next_run_at <= %s"
                " ORDER BY next_run_at, name FOR UPDATE",
                (list(self.schedules), now),
            ).fetchall()
            job_ids: list[int] = []
            for item in due:
                schedule = self.schedules[item["name"]]
                enqueued = uow.jobs.enqueue(
                    schedule.kind,
                    lane=schedule.lane,
                    payload=schedule.payload,
                    max_attempts=schedule.max_attempts,
                    dedupe_key=schedule.dedupe_key,
                )
                job_ids.append(enqueued.id)
                uow.conn.execute(
                    "UPDATE schedule SET next_run_at = %s, last_enqueued_at = %s,"
                    " last_job_id = %s WHERE name = %s",
                    (
                        _next_run(item["next_run_at"], schedule.every, now),
                        now,
                        enqueued.id,
                        schedule.name,
                    ),
                )
            return job_ids

    def stop(self) -> None:
        self._stopping.set()

    def run(self) -> None:
        self.register()
        while not self._stopping.is_set():
            try:
                self.tick()
            except Exception as error:
                logger.warning("scheduler tick failed: %s", type(error).__name__)
            self._stopping.wait(self.poll_interval)


def _next_run(previous: datetime, every: timedelta, now: datetime) -> datetime:
    missed = (now - previous) // every
    return previous + every * (missed + 1)
