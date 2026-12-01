"""``weaver worker`` and ``weaver scheduler`` run until SIGTERM and stop cleanly.

The worker runs queued jobs, at most one worker per database: a second one
exits at once with a message and status 3, before running anything. The
scheduler registers its schedules and turns due ones into jobs. Among them
``outbox.prune``: every day at 03:30 in the configured timezone it deletes
outbox events older than ``[database] outbox_retention_days``; ``jobs.prune``
at 03:40 deletes jobs finished more than seven days ago that belong to no
Source, keeping a review's apply job and a failure still waiting for a person;
the Source
chain's repair runs every five minutes, the capture staging collection daily
and the abandoned LLM call records are closed hourly. Each process logs to
its own file in ``log_root``.
"""

import logging
import os
import signal
import sys
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from datetime import time as clock_time
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from typer.testing import CliRunner

from weaver.app import cli
from weaver.config import DatabaseSettings, load_config
from weaver.events.outbox import read_events
from weaver.jobs import service
from weaver.jobs.scheduler import DailyAt
from weaver.jobs.worker import WorkerLock

ROOTS = ("sync_root", "archive_root", "vault_root", "state_root", "log_root")
CHANNELS = ("outbox", "receipts", "proposals", "decisions")
LONG_AGO = datetime(2000, 1, 1, tzinfo=UTC)


def write_config(root: Path, url: str, extra: str = "") -> Path:
    for key in ROOTS:
        (root / key).mkdir(exist_ok=True)
    for channel in CHANNELS:
        (root / "sync_root" / channel).mkdir(exist_ok=True)
    path = root / "config.toml"
    path.write_text(
        "\n".join(f'{key} = "{key}"' for key in ROOTS)
        + f'\n[time]\ntimezone = "Asia/Seoul"\n[database]\nurl = "{url}"\n'
        + extra
    )
    return path


@pytest.fixture
def process_state():
    """Give a command fresh weaver log handlers and restore what it changes."""
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    weaver = logging.getLogger("weaver")
    handlers, level, hook = list(weaver.handlers), weaver.level, sys.excepthook
    weaver.handlers = []
    yield saved
    for handler in list(weaver.handlers):
        weaver.removeHandler(handler)
        handler.close()
    weaver.handlers, sys.excepthook = handlers, hook
    weaver.setLevel(level)
    for sig, handler in saved.items():
        signal.signal(sig, handler)


def terminate_when(condition, saved, timeout=20.0):
    """SIGTERM this process once the command's handler is installed and
    ``condition`` holds; never while the default handler would kill pytest."""

    def watch():
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            installed = signal.getsignal(signal.SIGTERM) is not saved[signal.SIGTERM]
            if installed and condition():
                os.kill(os.getpid(), signal.SIGTERM)
                return
            time.sleep(0.02)

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    return thread


def test_the_worker_runs_jobs_until_sigterm(
    database, db_clock, tmp_path, process_state
):
    db_clock.now = LONG_AGO
    with database.uow() as uow:
        uow.publish("review.approved", subject_id="old")
        job_id = uow.jobs.enqueue(service.OUTBOX_PRUNE, run_after=LONG_AGO).id
    config = write_config(tmp_path, database.url)

    def pruned():
        with database.connection() as conn:
            row = conn.execute("SELECT state FROM job WHERE id = %s", (job_id,))
            return row.fetchone()["state"] == "succeeded"

    watcher = terminate_when(pruned, process_state)
    result = CliRunner().invoke(cli, ["worker", "--config", str(config)])
    watcher.join(5)

    assert result.exit_code == 0, result.output
    with database.connection() as conn:
        # Only the old event went; the worker's start may announce its gate.
        assert [e for e in read_events(conn, 0) if e.subject_id == "old"] == []
    log = (tmp_path / "log_root" / "weaver-worker.log").read_text()
    assert "started" in log and "stopped" in log
    assert not (tmp_path / "log_root" / "weaver.log").exists()


def test_a_second_worker_on_one_database_exits_without_running(
    database, tmp_path, process_state
):
    with database.uow() as uow:
        job_id = uow.jobs.enqueue(service.OUTBOX_PRUNE, run_after=LONG_AGO).id
    config = write_config(tmp_path, database.url)

    with WorkerLock(database.url):
        result = CliRunner().invoke(cli, ["worker", "--config", str(config)])

    assert result.exit_code == 3
    assert "another weaver worker is running" in result.output
    with database.connection() as conn:
        row = conn.execute("SELECT state FROM job WHERE id = %s", (job_id,))
        assert row.fetchone()["state"] == "queued"


def test_the_scheduler_registers_its_schedules_until_sigterm(
    database, tmp_path, process_state
):
    config = write_config(tmp_path, database.url)

    def registered():
        with database.connection() as conn:
            return conn.execute("SELECT 1 FROM schedule").fetchone() is not None

    watcher = terminate_when(registered, process_state)
    result = CliRunner().invoke(cli, ["scheduler", "--config", str(config)])
    watcher.join(5)

    assert result.exit_code == 0, result.output
    with database.connection() as conn:
        row = conn.execute(
            "SELECT name, daily_at, timezone FROM schedule WHERE name = 'outbox.prune'"
        ).fetchone()
        names = {r["name"] for r in conn.execute("SELECT name FROM schedule")}
    assert names == {
        "outbox.prune",
        "jobs.prune",
        "pipeline.reconcile",
        "capture.staging_gc",
        "llm.close_abandoned",
        "action.derive",
        "alert.retention",
    }  # wiki.compile (interval and daily) only with [wiki] enabled
    assert row == {
        "name": "outbox.prune",
        "daily_at": clock_time(3, 30),
        "timezone": "Asia/Seoul",
    }
    assert (tmp_path / "log_root" / "weaver-scheduler.log").is_file()


def settings_for(tmp_path, url, extra=""):
    return load_config(write_config(tmp_path, url, extra), environ={})


def test_outbox_prune_runs_daily_at_half_past_three_in_the_configured_zone(
    tmp_path,
):
    settings = settings_for(tmp_path, "postgresql://localhost/weaver")

    schedule = {s.name: s for s in service.build_schedules(settings)}["outbox.prune"]

    assert (schedule.name, schedule.kind, schedule.lane) == (
        "outbox.prune",
        "outbox.prune",
        "default",
    )
    assert schedule.daily_at == DailyAt(clock_time(3, 30), ZoneInfo("Asia/Seoul"))


def test_the_outbox_prune_job_keeps_events_within_the_retention(
    database, db_clock, tmp_path
):
    settings = replace(
        settings_for(tmp_path, database.url),
        database=DatabaseSettings(database.url, outbox_retention_days=7),
    )
    with database.uow() as uow:
        uow.publish("review.approved", subject_id="eight days old")
    db_clock.advance(days=1)
    with database.uow() as uow:
        uow.publish("review.approved", subject_id="seven days old")
    db_clock.advance(days=7)
    with database.uow() as uow:
        uow.jobs.enqueue(service.OUTBOX_PRUNE)

    assert service.build_worker(database, settings).run_once() is not None

    with database.connection() as conn:
        kept = [event.subject_id for event in read_events(conn, 0)]
    assert kept == ["seven days old"]


def finished(uow, kind, *, source_id=None, failed=False):
    job = uow.jobs.enqueue(kind, source_id=source_id).id
    assert uow.jobs.claim("w", kinds=[kind]).id == job
    if failed:
        uow.jobs.fail(job, "w", "RuntimeError: synthetic", retry=False)
    else:
        uow.jobs.complete(job, "w")
    return job


def test_the_jobs_prune_keeps_every_job_a_lineage_or_a_person_needs(
    database, db_clock, tmp_path
):
    from weaver.loom.summary_state import SummaryJournal

    settings = settings_for(tmp_path, database.url)
    with database.uow() as uow:
        passed = finished(uow, "pipeline.reconcile")
        failed = finished(uow, "alert.detect", failed=True)
        sourced = finished(uow, "source.summarize", source_id="src-1")
        unhandled = finished(uow, "action.derive", failed=True)
        uow.conn.execute(
            "UPDATE job SET exhaustion_unhandled = true WHERE id = %s", (unhandled,)
        )
        applied = finished(uow, "review.apply")
        journal = SummaryJournal(uow)
        journal.record_applied("pkg-1", 1, "{}", "{}")
        journal.link_apply("pkg-1", 1, applied)
        waiting = uow.jobs.enqueue(
            "wiki.compile", run_after=db_clock() + timedelta(days=30)
        ).id
    db_clock.advance(days=7, minutes=1)
    with database.uow() as uow:
        recent = finished(uow, "pipeline.reconcile")
        uow.jobs.enqueue(service.JOBS_PRUNE)

    assert service.build_worker(database, settings).run_once() is not None

    with database.connection() as conn:
        left = {row["id"] for row in conn.execute("SELECT id FROM job").fetchall()}
    assert passed not in left and failed not in left
    assert {sourced, unhandled, applied, waiting, recent} <= left


def test_jobs_prune_runs_daily_at_twenty_to_four_in_the_configured_zone(tmp_path):
    settings = settings_for(tmp_path, "postgresql://localhost/weaver")

    schedule = {s.name: s for s in service.build_schedules(settings)}["jobs.prune"]

    assert (schedule.kind, schedule.lane) == ("jobs.prune", "default")
    assert schedule.daily_at == DailyAt(clock_time(3, 40), ZoneInfo("Asia/Seoul"))
