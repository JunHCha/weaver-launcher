"""A worker step claims briefly, works outside any transaction, then commits once.

The claim is committed before the handler starts, so slow work (an LLM call)
never holds a transaction open. The handler's results, the follow-up job it
registers, its events and the job's completion are stored in one Unit of Work:
if that commit fails nothing of it is kept and the job is retried. A handler
can hold its job or fail it for good, from its body or from its commit. A job
held for a closed LLM gate that reopened meanwhile goes back to the queue. A
job that another worker reclaimed while the handler ran keeps none of the late
result. A database outage pauses the worker loop instead of ending it.
"""

import threading
import time
from datetime import timedelta

import psycopg
import pytest

from weaver.events.outbox import read_events
from weaver.jobs.queue import JobQueue
from weaver.jobs.worker import HoldJob, LlmGateClosed, PermanentJobError, Worker
from weaver.tracking.llm import LlmGate


@pytest.fixture
def results(database):
    """A stand-in domain table written by handlers' commit callbacks."""
    with database.connection() as conn:
        conn.execute("CREATE TABLE result (source_id text PRIMARY KEY, body text)")
    return database


def enqueue(database, kind="interpret", **options):
    with database.uow() as uow:
        return uow.jobs.enqueue(kind, **options).id


def jobs(database):
    with database.connection() as conn:
        rows = conn.execute("SELECT id FROM job ORDER BY id").fetchall()
        queue = JobQueue(conn, database.clock)
        return [queue.get(row["id"]) for row in rows]


def stored(database):
    with database.connection() as conn:
        rows = conn.execute("SELECT source_id, body FROM result").fetchall()
        return rows, [(e.topic, e.subject_id) for e in read_events(conn, 0)]


def save_and_continue(job):
    def commit(uow):
        uow.conn.execute(
            "INSERT INTO result (source_id, body) VALUES (%s, 'interpreted')",
            (job.source_id,),
        )
        uow.jobs.enqueue("summarize", lane="llm", source_id=job.source_id)
        uow.publish("source.interpreted", subject_id=job.source_id)

    return commit


def test_results_follow_up_job_and_event_commit_with_completion(results):
    job_id = enqueue(results, source_id="src-1")
    worker = Worker(results, {"interpret": save_and_continue}, worker_id="w1")

    assert worker.run_once().id == job_id

    first, follow_up = jobs(results)
    assert (first.state, first.locked_by) == ("succeeded", None)
    assert (follow_up.kind, follow_up.lane, follow_up.source_id, follow_up.state) == (
        "summarize",
        "llm",
        "src-1",
        "queued",
    )
    assert stored(results) == (
        [{"source_id": "src-1", "body": "interpreted"}],
        [("source.interpreted", "src-1")],
    )


def test_the_handler_runs_after_the_claim_is_committed(results):
    job_id = enqueue(results, source_id="src-1")
    seen = []

    def observe(job):
        # Another connection sees the claim: no transaction is held open.
        with results.connection() as conn:
            seen.append(JobQueue(conn, results.clock).get(job.id).state)

    Worker(results, {"interpret": observe}, worker_id="w1").run_once()

    assert seen == ["running"]
    assert jobs(results)[0].id == job_id


def test_a_failing_commit_keeps_nothing_and_retries_the_job(results):
    enqueue(results, source_id="src-1")

    def broken(job):
        def commit(uow):
            save_and_continue(job)(uow)
            raise RuntimeError("disk full")

        return commit

    Worker(results, {"interpret": broken}, worker_id="w1").run_once()

    [job] = jobs(results)
    assert (job.state, job.last_error) == ("queued", "RuntimeError: disk full")
    assert stored(results) == ([], [])


def test_a_handler_error_is_retried_with_its_message(results):
    enqueue(results, max_attempts=2)

    def flaky(job):
        raise TimeoutError("model did not answer")

    Worker(results, {"interpret": flaky}, worker_id="w1").run_once()

    [job] = jobs(results)
    assert (job.state, job.attempts, job.last_error) == (
        "queued",
        1,
        "TimeoutError: model did not answer",
    )


def test_a_permanent_error_fails_the_job_at_once(results):
    enqueue(results, max_attempts=5)

    def invalid(job):
        raise PermanentJobError("payload has no source")

    Worker(results, {"interpret": invalid}, worker_id="w1").run_once()

    [job] = jobs(results)
    assert (job.state, job.last_error) == (
        "failed",
        "PermanentJobError: payload has no source",
    )


def test_a_handler_can_hold_its_job_without_spending_an_attempt(results):
    enqueue(results, lane="llm", max_attempts=1)

    def gated(job):
        raise HoldJob("usage limit until 09:00")

    Worker(results, {"interpret": gated}, worker_id="w1").run_once()

    [job] = jobs(results)
    assert (job.state, job.attempts, job.last_error) == (
        "held",
        0,
        "usage limit until 09:00",
    )


def test_a_result_arriving_after_the_job_was_reclaimed_is_discarded(results, db_clock):
    job_id = enqueue(results, source_id="src-1")

    def stalls(job):
        db_clock.advance(minutes=5)
        with results.uow() as uow:
            uow.jobs.reclaim_stale(timedelta(minutes=2))
        return save_and_continue(job)

    Worker(
        results, {"interpret": stalls}, worker_id="w1", heartbeat_interval=60
    ).run_once()

    [job] = jobs(results)
    assert (job.id, job.state, job.last_error) == (
        job_id,
        "queued",
        "heartbeat lost: w1",
    )
    assert stored(results) == ([], [])


def test_a_long_handler_keeps_its_claim_with_heartbeats(results, db_clock):
    job_id = enqueue(results)
    refreshed = threading.Event()

    def long_running(job):
        db_clock.advance(minutes=10)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with results.connection() as conn:
                current = JobQueue(conn, results.clock).get(job.id)
            if current.heartbeat_at == db_clock.now:
                refreshed.set()
                break
            time.sleep(0.01)
        with results.uow() as uow:
            assert uow.jobs.reclaim_stale(timedelta(minutes=2)) == []

    Worker(
        results,
        {"interpret": long_running},
        worker_id="w1",
        heartbeat_interval=0.02,
        stale_after=timedelta(minutes=2),
    ).run_once()

    assert refreshed.is_set()
    assert jobs(results)[0].id == job_id
    assert jobs(results)[0].state == "succeeded"


def test_an_idle_worker_claims_nothing(results):
    enqueue(results, kind="not.handled.here")

    assert Worker(results, {"interpret": save_and_continue}).run_once() is None
    assert jobs(results)[0].state == "queued"


def test_a_running_worker_returns_after_stop(results):
    worker = Worker(results, {"interpret": save_and_continue}, poll_interval=0.01)
    thread = threading.Thread(target=worker.run)
    thread.start()

    worker.stop()
    thread.join(timeout=5)

    assert not thread.is_alive()


@pytest.mark.parametrize(
    ("raised", "state", "attempts"),
    [
        (HoldJob("usage limit"), "held", 0),
        (PermanentJobError("payload has no source"), "failed", 1),
    ],
)
def test_the_commit_callback_can_hold_or_fail_the_job_like_the_handler(
    results, raised, state, attempts
):
    enqueue(results, source_id="src-1", max_attempts=5)

    def decides_late(job):
        def commit(uow):
            save_and_continue(job)(uow)
            raise raised

        return commit

    Worker(results, {"interpret": decides_late}, worker_id="w1").run_once()

    [job] = jobs(results)
    assert (job.state, job.attempts) == (state, attempts)
    assert stored(results) == ([], [])


def test_a_job_held_for_a_closed_gate_stays_held_while_it_is_closed(results):
    enqueue(results, lane="llm", max_attempts=1)

    def hits_the_limit(job):
        with results.uow() as uow:
            LlmGate(uow.conn, uow.clock).close("usage limit")
        raise LlmGateClosed("usage limit")

    Worker(results, {"interpret": hits_the_limit}, worker_id="w1").run_once()

    [job] = jobs(results)
    assert (job.state, job.attempts) == ("held", 0)


def test_a_job_held_for_a_gate_that_reopened_returns_to_the_queue(results):
    enqueue(results, lane="llm", max_attempts=1)

    def gated(job):
        raise LlmGateClosed("usage limit")

    Worker(results, {"interpret": gated}, worker_id="w1").run_once()

    [job] = jobs(results)
    assert (job.state, job.attempts) == ("queued", 0)


def test_the_worker_keeps_running_after_a_database_error(results, monkeypatch):
    job_id = enqueue(results, source_id="src-1")
    worker = Worker(results, poll_interval=0.01, worker_id="w1")

    def finish(job):
        worker.stop()
        return save_and_continue(job)

    worker.register("interpret", finish)
    real_uow = results.uow
    failures = iter([psycopg.OperationalError("server closed the connection")])

    def flaky_uow():
        failure = next(failures, None)
        if failure is not None:
            raise failure
        return real_uow()

    monkeypatch.setattr(results, "uow", flaky_uow)
    thread = threading.Thread(target=worker.run)
    thread.start()
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert [(job.id, job.state) for job in jobs(results)][0] == (job_id, "succeeded")
