"""The scheduler only registers due work as jobs, and never registers it twice.

A schedule is due when registered and then once per interval. While its
previous job is unfinished a due tick reuses that job instead of adding a
second copy. After downtime the missed slots collapse into one job. When two
schedulers run, only the one holding the scheduler lock registers anything.
Restarting the scheduler keeps each schedule's next run.
"""

from datetime import timedelta

import psycopg
import pytest

from weaver.db import locks
from weaver.jobs.scheduler import Schedule, Scheduler

DIGEST = Schedule(
    "daily-digest", timedelta(hours=1), "digest.build", payload={"scope": "day"}
)
WIKI = Schedule("wiki-sweep", timedelta(minutes=10), "wiki.sweep", lane="wiki")


def jobs(database):
    with database.connection() as conn:
        return conn.execute(
            "SELECT kind, lane, payload, state, dedupe_key FROM job ORDER BY id"
        ).fetchall()


def finish_all(database):
    with database.connection() as conn:
        conn.execute(
            "UPDATE job SET state = 'succeeded', finished_at = created_at"
            " WHERE state = 'queued'"
        )


@pytest.fixture
def scheduler(database):
    scheduler = Scheduler(database, [DIGEST, WIKI])
    scheduler.register()
    return scheduler


def test_a_new_schedule_registers_its_job_on_the_first_tick(database, scheduler):
    scheduler.tick()

    assert jobs(database) == [
        {
            "kind": "digest.build",
            "lane": "default",
            "payload": {"scope": "day"},
            "state": "queued",
            "dedupe_key": "schedule:daily-digest",
        },
        {
            "kind": "wiki.sweep",
            "lane": "wiki",
            "payload": {},
            "state": "queued",
            "dedupe_key": "schedule:wiki-sweep",
        },
    ]


def test_a_schedule_is_not_registered_again_before_its_interval(
    database, scheduler, db_clock
):
    scheduler.tick()
    finish_all(database)
    db_clock.advance(minutes=59)

    scheduler.tick()

    assert [job["kind"] for job in jobs(database)] == [
        "digest.build",
        "wiki.sweep",
        "wiki.sweep",
    ]


def test_a_due_tick_reuses_the_unfinished_job_instead_of_adding_one(
    database, scheduler, db_clock
):
    first = scheduler.tick()
    db_clock.advance(hours=1)

    second = scheduler.tick()

    assert sorted(second) == sorted(first)
    assert len(jobs(database)) == 2


def test_missed_slots_after_downtime_become_one_job(database, scheduler, db_clock):
    scheduler.tick()
    finish_all(database)
    db_clock.advance(hours=5, minutes=30)

    scheduler.tick()
    finish_all(database)
    db_clock.advance(minutes=29)
    scheduler.tick()

    digests = [job for job in jobs(database) if job["kind"] == "digest.build"]
    assert len(digests) == 2


def test_the_next_run_follows_the_original_slots(database, scheduler, db_clock):
    scheduler.tick()
    finish_all(database)
    db_clock.advance(hours=5, minutes=30)
    scheduler.tick()
    finish_all(database)

    db_clock.advance(minutes=30)
    scheduler.tick()

    digests = [job for job in jobs(database) if job["kind"] == "digest.build"]
    assert len(digests) == 3


def test_a_scheduler_without_the_lock_registers_nothing(database, scheduler):
    with psycopg.connect(database.url) as other:
        other.execute(
            "SELECT pg_advisory_xact_lock(%s, %s)", (locks.NAMESPACE, locks.SCHEDULER)
        )
        assert scheduler.tick() == []
    assert jobs(database) == []

    assert len(scheduler.tick()) == 2


def test_restarting_the_scheduler_keeps_the_next_run(database, scheduler, db_clock):
    scheduler.tick()
    finish_all(database)
    db_clock.advance(minutes=30)

    restarted = Scheduler(database, [DIGEST])
    restarted.register()
    restarted.tick()

    assert [job["kind"] for job in jobs(database)] == ["digest.build", "wiki.sweep"]


def test_schedules_need_unique_names_and_positive_intervals(database):
    with pytest.raises(ValueError, match="unique"):
        Scheduler(database, [DIGEST, DIGEST])
    with pytest.raises(ValueError, match="positive"):
        Schedule("never", timedelta(0), "noop")
