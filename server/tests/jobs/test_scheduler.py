"""The scheduler only registers due work as jobs, and never registers it twice.

An interval schedule is due when registered and then once per interval. A daily
schedule runs once per local date at its wall-clock time in its timezone:
first at the next such time after registration, at the shifted instant when
daylight saving skips that time and only once when it repeats. While a
schedule's previous job is unfinished a due tick reuses that job instead of
adding a second copy; a schedule may name the dedupe key it shares with other
registrations of the same work. After downtime the missed runs collapse into
one job. When two schedulers run, only the one holding the scheduler lock
registers anything. Restarting the scheduler keeps each schedule's next run,
unless a daily schedule's time changed or a shorter interval brings it
earlier. A clock moving back never repeats a run, and a database that is down
when the scheduler starts only delays it.
"""

import time as time_module
from collections import Counter
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import psycopg
import pytest

from weaver.db import locks
from weaver.jobs.scheduler import Schedule, Scheduler

LOS_ANGELES = ZoneInfo("America/Los_Angeles")
SEOUL = ZoneInfo("Asia/Seoul")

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


def daily_jobs(database, zone):
    with database.connection() as conn:
        rows = conn.execute(
            "SELECT created_at FROM job WHERE kind = 'outbox.prune' ORDER BY id"
        ).fetchall()
    return [row["created_at"].astimezone(zone) for row in rows]


def run_ticks(database, scheduler, db_clock, *, until, step=timedelta(minutes=15)):
    while db_clock.now < until:
        scheduler.tick()
        finish_all(database)
        db_clock.now += step


def prune_at(at, zone):
    return Schedule.daily("outbox-prune", at, zone, "outbox.prune")


def test_a_daily_schedule_first_runs_at_its_next_local_time(database, db_clock):
    # 2026-11-30 00:00 UTC is 09:00 in Seoul: 03:30 has passed today.
    scheduler = Scheduler(database, [prune_at(time(3, 30), SEOUL)])
    scheduler.register()

    run_ticks(database, scheduler, db_clock, until=db_clock.now + timedelta(days=1))

    assert daily_jobs(database, SEOUL) == [datetime(2026, 12, 1, 3, 30, tzinfo=SEOUL)]


def test_a_daily_schedule_collapses_missed_days_into_one_job(database, db_clock):
    scheduler = Scheduler(database, [prune_at(time(3, 30), SEOUL)])
    scheduler.register()
    db_clock.advance(days=3, hours=2)  # the server was off for three runs

    scheduler.tick()
    finish_all(database)
    run_ticks(database, scheduler, db_clock, until=db_clock.now + timedelta(hours=12))

    assert daily_jobs(database, SEOUL) == [datetime(2026, 12, 3, 11, 0, tzinfo=SEOUL)]
    run_ticks(database, scheduler, db_clock, until=db_clock.now + timedelta(days=1))
    assert daily_jobs(database, SEOUL)[1:] == [
        datetime(2026, 12, 4, 3, 30, tzinfo=SEOUL)
    ]


def test_a_daily_time_skipped_by_daylight_saving_runs_once_that_day(database, db_clock):
    # Los Angeles skips 02:00-03:00 on 2026-03-08.
    db_clock.now = datetime(2026, 3, 6, 12, 0, tzinfo=UTC)
    scheduler = Scheduler(database, [prune_at(time(2, 30), LOS_ANGELES)])
    scheduler.register()

    run_ticks(
        database, scheduler, db_clock, until=datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
    )

    runs = daily_jobs(database, LOS_ANGELES)
    assert Counter(run.date().isoformat() for run in runs) == {
        "2026-03-07": 1,
        "2026-03-08": 1,
        "2026-03-09": 1,
        "2026-03-10": 1,
    }
    assert [run.strftime("%H:%M") for run in runs] == [
        "02:30",
        "03:30",
        "02:30",
        "02:30",
    ]


def test_a_daily_time_repeated_by_daylight_saving_runs_once_that_day(
    database, db_clock
):
    # Los Angeles repeats 01:00-02:00 on 2026-11-01.
    db_clock.now = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)
    scheduler = Scheduler(database, [prune_at(time(1, 30), LOS_ANGELES)])
    scheduler.register()

    run_ticks(
        database, scheduler, db_clock, until=datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
    )

    runs = daily_jobs(database, LOS_ANGELES)
    assert Counter(run.date().isoformat() for run in runs) == {
        "2026-10-31": 1,
        "2026-11-01": 1,
        "2026-11-02": 1,
        "2026-11-03": 1,
    }
    assert {run.strftime("%H:%M") for run in runs} == {"01:30"}


def test_changing_the_daily_time_moves_the_next_run(database, db_clock):
    scheduler = Scheduler(database, [prune_at(time(3, 30), SEOUL)])
    scheduler.register()

    moved = Scheduler(database, [prune_at(time(10, 0), SEOUL)])
    moved.register()
    run_ticks(database, moved, db_clock, until=db_clock.now + timedelta(hours=2))

    assert daily_jobs(database, SEOUL) == [datetime(2026, 11, 30, 10, 0, tzinfo=SEOUL)]


def test_a_schedule_can_share_a_dedupe_key_with_other_registrations(database, db_clock):
    with database.uow() as uow:
        registered = uow.jobs.enqueue("wiki.compile", lane="wiki", dedupe_key="wiki")
    scheduler = Scheduler(
        database,
        [
            Schedule(
                "wiki-compile",
                timedelta(minutes=1),
                "wiki.compile",
                lane="wiki",
                dedupe="wiki",
            )
        ],
    )
    scheduler.register()

    assert scheduler.tick() == [registered.id]
    assert len(jobs(database)) == 1


def test_a_schedule_has_exactly_one_rule(database):
    with pytest.raises(ValueError, match="either"):
        Schedule("none", None, "noop")
    with pytest.raises(ValueError, match="naive"):
        Schedule.daily("aware", time(3, tzinfo=UTC), SEOUL, "noop")


def test_a_shorter_interval_brings_the_next_run_earlier(database, db_clock):
    hourly = Schedule("digest", timedelta(hours=6), "digest.build")
    scheduler = Scheduler(database, [hourly])
    scheduler.register()
    scheduler.tick()
    finish_all(database)
    db_clock.advance(minutes=10)

    faster = Scheduler(
        database, [Schedule("digest", timedelta(minutes=5), "digest.build")]
    )
    faster.register()
    faster.tick()

    assert [job["kind"] for job in jobs(database)] == ["digest.build", "digest.build"]


def test_a_clock_moving_back_does_not_repeat_a_daily_run(database, db_clock):
    db_clock.now = datetime(2026, 11, 30, 3, 0, tzinfo=SEOUL)
    scheduler = Scheduler(database, [prune_at(time(3, 30), SEOUL)])
    scheduler.register()
    run_ticks(
        database, scheduler, db_clock, until=datetime(2026, 11, 30, 3, 45, tzinfo=SEOUL)
    )

    db_clock.now = datetime(2026, 11, 30, 3, 0, tzinfo=SEOUL)  # NTP stepped back
    run_ticks(
        database, scheduler, db_clock, until=datetime(2026, 11, 30, 4, 0, tzinfo=SEOUL)
    )

    assert daily_jobs(database, SEOUL) == [datetime(2026, 11, 30, 3, 30, tzinfo=SEOUL)]


def test_a_scheduler_started_while_the_database_is_down_registers_later(
    database, monkeypatch
):
    import threading

    scheduler = Scheduler(database, [DIGEST], poll_interval=0.01)
    real_uow = database.uow
    failures = iter([psycopg.OperationalError("server closed the connection")])

    def flaky_uow():
        failure = next(failures, None)
        if failure is not None:
            raise failure
        return real_uow()

    monkeypatch.setattr(database, "uow", flaky_uow)
    thread = threading.Thread(target=scheduler.run, daemon=True)
    thread.start()
    try:
        deadline = time_module.monotonic() + 10
        while not jobs(database) and time_module.monotonic() < deadline:
            time_module.sleep(0.01)
    finally:
        scheduler.stop()
        thread.join(5)

    assert [job["kind"] for job in jobs(database)] == ["digest.build"]
