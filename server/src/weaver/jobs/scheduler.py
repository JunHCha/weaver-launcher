"""Scheduler: turns due schedules into jobs; it never runs work itself.

A schedule runs either every ``every`` (an interval) or once a day at a local
time (``daily_at``: a wall-clock time in an IANA timezone). ``tick`` runs in one
Unit of Work under a transaction-level advisory lock, so concurrent schedulers
take turns and a second one simply skips the tick. A due schedule registers
its job with its dedupe key (``schedule:<name>`` unless the schedule names
another), so no second copy is added while one is unfinished, and moves
``next_run_at`` past now: missed runs after downtime collapse into one job
instead of bursting.

A new interval schedule is due at registration; a new daily schedule first
runs at its next local time. Re-registering keeps the stored next run unless
the daily time or timezone changed (then the new rule's first run applies) or
the interval changed (then whichever comes first). A clock that moves back
never repeats a run already registered: the next run only moves forward. Daily times follow the zone's offset on
each date: a time skipped by a daylight-saving jump runs at the instant the
wall clock would have shown without the jump (02:30 becomes 03:30), and a time
repeated when clocks go back runs at its first occurrence only, so every local
date gets exactly one run.

``watchers`` are conditions rather than times: each runs inside the same tick
Unit of Work (under the same lock) and registers whatever jobs it finds due,
returning their IDs. The LLM gate's ``llm.gate_probe`` is one (see
``weaver.work.gate.gate_watcher``).
"""

import logging
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from weaver.db import locks
from weaver.db.database import Database, UnitOfWork
from weaver.jobs.queue import DEFAULT_LANE

#: Registers the jobs a condition makes due; returns their IDs.
Watcher = Callable[[UnitOfWork], list[int]]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DailyAt:
    """A wall-clock time of day in a timezone."""

    at: time
    zone: ZoneInfo

    def __post_init__(self) -> None:
        if self.at.tzinfo is not None:
            raise ValueError("daily time must be naive; the zone is separate")

    def next_after(self, moment: datetime) -> datetime:
        """The first run strictly after ``moment`` (aware), in UTC."""
        day = moment.astimezone(self.zone).date()
        for offset in range(3):
            # fold=0: the first of a repeated time; a skipped time keeps the
            # offset before the jump, which lands just after it.
            local = datetime.combine(day + timedelta(days=offset), self.at, self.zone)
            instant = local.astimezone(UTC)
            if instant > moment:
                return instant
        raise AssertionError("a daily time recurs within three local dates")


@dataclass(frozen=True)
class Schedule:
    name: str
    every: timedelta | None
    kind: str
    lane: str = DEFAULT_LANE
    payload: Mapping[str, object] = field(default_factory=dict)
    max_attempts: int = 3
    daily_at: DailyAt | None = None
    #: The registered job's dedupe key; ``schedule:<name>`` when None.
    dedupe: str | None = None

    def __post_init__(self) -> None:
        if (self.every is None) == (self.daily_at is None):
            raise ValueError(f"schedule {self.name}: give either every or daily_at")
        if self.every is not None and self.every <= timedelta(0):
            raise ValueError(f"schedule {self.name}: interval must be positive")

    @classmethod
    def daily(
        cls,
        name: str,
        at: time,
        zone: ZoneInfo,
        kind: str,
        *,
        lane: str = DEFAULT_LANE,
        payload: Mapping[str, object] | None = None,
        max_attempts: int = 3,
        dedupe: str | None = None,
    ) -> "Schedule":
        return cls(
            name,
            None,
            kind,
            lane=lane,
            payload=dict(payload or {}),
            max_attempts=max_attempts,
            daily_at=DailyAt(at, zone),
            dedupe=dedupe,
        )

    @property
    def dedupe_key(self) -> str:
        return self.dedupe or f"schedule:{self.name}"

    def first_run(self, now: datetime) -> datetime:
        return now if self.daily_at is None else self.daily_at.next_after(now)

    def next_run(self, previous: datetime, now: datetime) -> datetime:
        """The next run after a tick at ``now`` handled the one at ``previous``
        (never before ``previous``, even if the clock moved back)."""
        if self.daily_at is not None:
            return self.daily_at.next_after(max(now, previous))
        assert self.every is not None
        missed = (now - previous) // self.every
        return previous + self.every * (missed + 1)


class Scheduler:
    def __init__(
        self,
        database: Database,
        schedules: Sequence[Schedule],
        *,
        poll_interval: float = 5.0,
        watchers: Sequence[Watcher] = (),
    ) -> None:
        names = [schedule.name for schedule in schedules]
        if len(set(names)) != len(names):
            raise ValueError("schedule names must be unique")
        self.database = database
        self.schedules = {schedule.name: schedule for schedule in schedules}
        self.poll_interval = poll_interval
        self.watchers = list(watchers)
        self._stopping = threading.Event()

    def register(self) -> None:
        """Store each schedule; existing rows keep their next run time unless
        the daily time or timezone changed."""
        with self.database.uow() as uow:
            now = uow.clock()
            for schedule in self.schedules.values():
                daily = schedule.daily_at
                every = schedule.every
                uow.conn.execute(
                    "INSERT INTO schedule (name, interval_seconds, daily_at, timezone,"
                    " next_run_at) VALUES (%s, %s, %s, %s, %s)"
                    " ON CONFLICT (name) DO UPDATE SET"
                    " interval_seconds = EXCLUDED.interval_seconds,"
                    " daily_at = EXCLUDED.daily_at, timezone = EXCLUDED.timezone,"
                    " next_run_at = CASE"
                    "   WHEN schedule.daily_at IS DISTINCT FROM EXCLUDED.daily_at"
                    "   OR schedule.timezone IS DISTINCT FROM EXCLUDED.timezone"
                    "   THEN EXCLUDED.next_run_at"
                    "   WHEN schedule.interval_seconds"
                    "     IS DISTINCT FROM EXCLUDED.interval_seconds"
                    "   THEN least(schedule.next_run_at, EXCLUDED.next_run_at)"
                    "   ELSE schedule.next_run_at END",
                    (
                        schedule.name,
                        None if every is None else every.total_seconds(),
                        None if daily is None else daily.at,
                        None if daily is None else daily.zone.key,
                        schedule.first_run(now),
                    ),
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
                        schedule.next_run(item["next_run_at"], now),
                        now,
                        enqueued.id,
                        schedule.name,
                    ),
                )
            for watcher in self.watchers:
                job_ids.extend(watcher(uow))
            return job_ids

    def stop(self) -> None:
        self._stopping.set()

    @property
    def stopping(self) -> bool:
        return self._stopping.is_set()

    def run(self) -> None:
        """Register, then tick until ``stop``; database errors (also while
        registering) are logged and retried after ``poll_interval``."""
        registered = False
        while not self._stopping.is_set():
            try:
                if not registered:
                    self.register()
                    registered = True
                self.tick()
            except Exception as error:
                logger.warning("scheduler tick failed: %s", type(error).__name__)
            self._stopping.wait(self.poll_interval)
