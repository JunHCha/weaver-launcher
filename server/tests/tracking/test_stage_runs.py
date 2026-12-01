"""Each source shows where it is in the pipeline, and its state matches its results.

A stage's state is written in the same Unit of Work as the stage's result, so
a rolled-back result leaves no state behind. Every attempt is kept with its
times and error; the newest attempt is the stage's current state, and the
summary counts sources by that state. An attempt left running by a crashed
worker is closed as interrupted when the stage starts again, and a held stage
resumes the same attempt. Two units touching the same source's stage at once
take turns instead of colliding. Every transition (a new attempt, or an
attempt whose state changes) is announced once as ``stage.changed`` with the
source, stage, state and attempt only, in the same unit: a rolled-back unit
announces nothing, and a call that changes no state announces nothing.
"""

import threading
from datetime import UTC, datetime

import pytest

from weaver.tracking.stages import StageHistory, StageNotOpen, StageRuns

T0 = datetime(2026, 11, 30, 0, 0, tzinfo=UTC)


class _Stages:
    def __init__(self, database):
        self.database = database

    def for_source(self, source_id):
        with self.database.connection() as conn:
            return StageHistory(conn).for_source(source_id)

    def summary(self):
        with self.database.connection() as conn:
            return StageHistory(conn).summary()


def stages(database):
    return _Stages(database)


def view(runs):
    return [
        (r.stage, r.attempt, r.state, r.started_at, r.finished_at, r.error_code)
        for r in runs
    ]


def test_a_stage_moves_from_waiting_to_running_to_done(database, db_clock):
    with database.uow() as uow:
        job_id = uow.jobs.enqueue("interpret", source_id="src-1").id
        StageRuns(uow).waiting("src-1", "interpret", job_id=job_id)
    db_clock.advance(minutes=1)
    with database.uow() as uow:
        StageRuns(uow).start("src-1", "interpret")
    db_clock.advance(minutes=2)
    with database.uow() as uow:
        StageRuns(uow).done("src-1", "interpret")

    [run] = stages(database).for_source("src-1")
    assert view([run]) == [
        ("interpret", 1, "done", T0.replace(minute=1), T0.replace(minute=3), None)
    ]
    assert run.job_id == job_id


def test_a_rolled_back_result_leaves_no_stage_state(database):
    with pytest.raises(RuntimeError), database.uow() as uow:
        StageRuns(uow).start("src-1", "interpret")
        StageRuns(uow).done("src-1", "interpret")
        raise RuntimeError("result could not be saved")

    assert stages(database).for_source("src-1") == []


def test_a_retry_after_failure_is_a_new_attempt_with_the_error_kept(database, db_clock):
    with database.uow() as uow:
        runs = StageRuns(uow)
        runs.start("src-1", "summarize")
        runs.failed("src-1", "summarize", code="timeout", detail="no answer in 300s")
    db_clock.advance(minutes=5)
    with database.uow() as uow:
        StageRuns(uow).start("src-1", "summarize")

    first, second = stages(database).for_source("src-1")
    assert (first.attempt, first.state, first.error_code, first.error_detail) == (
        1,
        "failed",
        "timeout",
        "no answer in 300s",
    )
    assert (second.attempt, second.state, second.started_at) == (
        2,
        "running",
        T0.replace(minute=5),
    )


def test_an_attempt_left_running_by_a_crash_is_closed_as_interrupted(database):
    with database.uow() as uow:
        StageRuns(uow).start("src-1", "wiki")
    with database.uow() as uow:
        StageRuns(uow).start("src-1", "wiki")

    assert [
        (r.attempt, r.state, r.error_code) for r in stages(database).for_source("src-1")
    ] == [(1, "failed", "interrupted"), (2, "running", None)]


def test_a_held_stage_resumes_the_same_attempt(database):
    with database.uow() as uow:
        runs = StageRuns(uow)
        runs.start("src-1", "summarize")
        runs.held("src-1", "summarize", code="llm_gate", detail="usage limit")
    with database.uow() as uow:
        StageRuns(uow).start("src-1", "summarize")

    [run] = stages(database).for_source("src-1")
    assert (run.attempt, run.state, run.error_code) == (1, "running", None)


def test_waiting_twice_keeps_one_open_attempt(database):
    with database.uow() as uow:
        runs = StageRuns(uow)
        runs.waiting("src-1", "fabric")
        runs.waiting("src-1", "fabric")

    assert [(r.attempt, r.state) for r in stages(database).for_source("src-1")] == [
        (1, "waiting")
    ]


def test_finishing_a_stage_that_never_started_is_refused(database):
    with pytest.raises(StageNotOpen), database.uow() as uow:
        StageRuns(uow).done("src-1", "fabric")


def test_a_source_lists_its_stages_in_pipeline_order(database):
    with database.uow() as uow:
        runs = StageRuns(uow)
        for stage in ("wiki", "collect", "interpret"):
            runs.start("src-1", stage)

    assert [r.stage for r in stages(database).for_source("src-1")] == [
        "collect",
        "interpret",
        "wiki",
    ]


def test_the_summary_counts_sources_by_their_newest_attempt(database):
    with database.uow() as uow:
        runs = StageRuns(uow)
        runs.start("src-1", "interpret")
        runs.failed("src-1", "interpret", code="timeout")
        runs.start("src-1", "interpret")
        runs.done("src-1", "interpret")
        runs.start("src-2", "interpret")
        runs.waiting("src-3", "interpret")

    summary = stages(database).summary()

    assert summary["interpret"] == {
        "waiting": 1,
        "running": 1,
        "done": 1,
        "failed": 0,
        "held": 0,
    }
    assert summary["wiki"] == dict.fromkeys(
        ("waiting", "running", "done", "failed", "held"), 0
    )


def test_two_units_opening_the_first_attempt_at_once_take_turns(database):
    errors: list[BaseException] = []

    def second_unit() -> None:
        try:
            with database.uow() as uow:
                StageRuns(uow).waiting("src-1", "interpret")
        except BaseException as error:
            errors.append(error)

    with database.uow() as uow:
        StageRuns(uow).waiting("src-1", "interpret")
        other = threading.Thread(target=second_unit)
        other.start()
        other.join(timeout=0.3)
        assert other.is_alive()  # waits for the first unit to commit
    other.join(timeout=10)

    assert errors == []
    assert [(r.attempt, r.state) for r in stages(database).for_source("src-1")] == [
        (1, "waiting")
    ]


def stage_events(database):
    with database.connection() as conn:
        rows = conn.execute(
            "SELECT subject_id, payload FROM outbox_event"
            " WHERE topic = 'stage.changed' ORDER BY seq"
        ).fetchall()
    return [
        (
            row["subject_id"],
            row["payload"]["stage"],
            row["payload"]["state"],
            row["payload"]["attempt"],
        )
        for row in rows
    ]


def test_every_transition_is_announced_once_in_its_own_unit(database):
    with database.uow() as uow:
        job_id = uow.jobs.enqueue("source.summarize", source_id="src-1").id
        runs = StageRuns(uow)
        runs.waiting("src-1", "summarize", job_id=job_id)
        runs.waiting("src-1", "summarize")  # already open: no change
        runs.begin("src-1", "summarize", job_id=job_id)
        runs.held("src-1", "summarize", code="llm_unavailable")
        runs.held("src-1", "summarize", code="usage_limited")  # still held
        runs.begin("src-1", "summarize", job_id=job_id)
        runs.failed("src-1", "summarize", code="TimeoutError")
        runs.recode("src-1", "summarize", code="RuntimeError")  # no new state
        runs.start("src-1", "summarize")
        runs.start("src-1", "summarize")  # the running attempt was interrupted
        runs.done("src-1", "summarize")

    assert stage_events(database) == [
        ("src-1", "summarize", "waiting", 1),
        ("src-1", "summarize", "running", 1),
        ("src-1", "summarize", "held", 1),
        ("src-1", "summarize", "running", 1),
        ("src-1", "summarize", "failed", 1),
        ("src-1", "summarize", "running", 2),
        ("src-1", "summarize", "failed", 2),
        ("src-1", "summarize", "running", 3),
        ("src-1", "summarize", "done", 3),
    ]


def test_a_rolled_back_unit_announces_no_transition(database):
    with pytest.raises(RuntimeError), database.uow() as uow:
        StageRuns(uow).start("src-1", "interpret")
        raise RuntimeError("result could not be saved")

    assert stage_events(database) == []


def test_a_transition_carries_no_error_text(database):
    with database.uow() as uow:
        StageRuns(uow).start("src-1", "interpret")
        StageRuns(uow).failed(
            "src-1", "interpret", code="ValueError", detail="ERRORMARK bad payload"
        )
    with database.connection() as conn:
        payloads = [
            row["payload"]
            for row in conn.execute("SELECT payload FROM outbox_event").fetchall()
        ]
    assert payloads[-1] == {"stage": "interpret", "state": "failed", "attempt": 1}
    assert "ERRORMARK" not in repr(payloads)
