"""A worker step claims briefly, works outside any transaction, then commits once.

The claim is committed before the handler starts, so slow work (an LLM call)
never holds a transaction open. The handler's results, the follow-up job it
registers, its events and the job's completion are stored in one Unit of Work:
if that commit fails nothing of it is kept and the job is retried. A handler
can defer its job without spending an attempt, hold it for a reason, or fail it
for good, from its body or from its commit. A job held for a closed LLM gate
that reopened meanwhile goes back to the queue. When a job fails for good, its
kind's exhausted callback commits together with the failure or not at all. A
job that another worker reclaimed while the handler ran keeps none of the late
result. Jobs adopted by a job that does not complete go back to the queue at
once, with their attempt. A database outage pauses the worker loop instead of ending it.

A running worker gives each lane its own threads, so a long LLM job never
delays default work. Once stopped it claims nothing new, waits a bounded time
for running jobs, and stops by itself when it loses its single-worker lock.
"""

import threading
import time
from datetime import timedelta

import psycopg
import pytest

from weaver.events.outbox import read_events
from weaver.jobs.queue import JobQueue
from weaver.jobs.worker import (
    Defer,
    HoldJob,
    LlmGateClosed,
    PermanentJobError,
    Worker,
    WorkerAlreadyRunning,
    WorkerLock,
)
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
        raise HoldJob("waiting for a person", reason="manual")

    Worker(results, {"interpret": gated}, worker_id="w1").run_once()

    [job] = jobs(results)
    assert (job.state, job.hold_reason, job.attempts, job.last_error) == (
        "held",
        "manual",
        0,
        "waiting for a person",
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
        (HoldJob("usage limit", reason="manual"), "held", 0),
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


@pytest.mark.parametrize(
    ("where", "raised", "state"),
    [
        ("handler", RuntimeError("timeout"), "queued"),
        ("handler", HoldJob("refused", reason="policy"), "held"),
        ("handler", PermanentJobError("bad input"), "failed"),
        ("commit", RuntimeError("store busy"), "queued"),
    ],
)
def test_jobs_adopted_by_a_job_that_does_not_complete_return_to_the_queue_at_once(
    results, where, raised, state
):
    """No adopted job waits for the adopting job's heartbeat to go stale."""
    first = enqueue(results, source_id="src-1", max_attempts=5)
    others = [enqueue(results, source_id=f"src-{n}") for n in (2, 3)]

    def adopts_then_raises(job):
        with results.uow() as uow:
            uow.jobs.adopt(job.id, job.locked_by, "interpret", others)
        if where == "handler":
            raise raised

        def commit(uow):
            raise raised

        return commit

    Worker(results, {"interpret": adopts_then_raises}, worker_id="w1").run_once()

    adopter, *adopted = jobs(results)
    assert (adopter.id, adopter.state) == (first, state)
    assert [(j.state, j.attempts, j.locked_by) for j in adopted] == [
        ("queued", 0, None),
        ("queued", 0, None),
    ]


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


def wait_for(condition, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


def state(database, job_id):
    with database.connection() as conn:
        return JobQueue(conn, database.clock).get(job_id).state


@pytest.fixture
def running_worker(results):
    """Start ``Worker.run`` in a thread; stop and join it after the test."""
    started = []

    def start(worker):
        thread = threading.Thread(target=worker.run, daemon=True)
        thread.start()
        started.append((worker, thread))
        return thread

    yield start
    for worker, thread in started:
        worker.stop()
        thread.join(timeout=10)


def test_a_default_job_completes_while_an_llm_job_is_running(results, running_worker):
    summary = enqueue(results, kind="summarize", lane="llm")
    release = threading.Event()

    def slow_model(job):
        release.wait(10)

    worker = Worker(
        results,
        {"summarize": slow_model, "interpret": save_and_continue},
        poll_interval=0.01,
    )
    running_worker(worker)
    assert wait_for(lambda: state(results, summary) == "running")

    interpret = enqueue(results, source_id="src-1")

    assert wait_for(lambda: state(results, interpret) == "succeeded")
    assert state(results, summary) == "running"
    release.set()
    assert wait_for(lambda: state(results, summary) == "succeeded")


def test_a_worker_runs_only_the_lanes_it_is_given(results, running_worker):
    wiki = enqueue(results, lane="wiki", source_id="src-1")
    default = enqueue(results, source_id="src-2")
    worker = Worker(
        results,
        {"interpret": save_and_continue},
        lanes={"default": 1},
        poll_interval=0.01,
    )
    running_worker(worker)

    assert wait_for(lambda: state(results, default) == "succeeded")
    assert state(results, wiki) == "queued"


def test_a_stopped_worker_finishes_its_running_job_and_claims_no_more(
    results, running_worker
):
    first = enqueue(results, kind="summarize", lane="llm")
    release = threading.Event()

    def slow_model(job):
        release.wait(10)

    worker = Worker(
        results, {"summarize": slow_model}, poll_interval=0.01, shutdown_grace=10
    )
    thread = running_worker(worker)
    assert wait_for(lambda: state(results, first) == "running")

    worker.stop()
    second = enqueue(results, kind="summarize", lane="llm")
    release.set()
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert (state(results, first), state(results, second)) == ("succeeded", "queued")


def test_a_stop_waits_only_the_grace_period_for_a_running_job(results):
    job_id = enqueue(results, kind="summarize", lane="llm")
    release = threading.Event()

    def stuck_model(job):
        release.wait(10)

    worker = Worker(
        results, {"summarize": stuck_model}, poll_interval=0.01, shutdown_grace=0.2
    )
    thread = threading.Thread(target=worker.run, daemon=True)
    thread.start()
    assert wait_for(lambda: state(results, job_id) == "running")

    worker.stop()
    thread.join(timeout=5)

    # The job stays claimed; its heartbeat ends with the process and a later
    # start reclaims it.
    assert not thread.is_alive()
    assert state(results, job_id) == "running"
    release.set()


def test_a_deferred_job_waits_without_spending_an_attempt(results, db_clock):
    job_id = enqueue(results, max_attempts=1)
    tomorrow = db_clock.now + timedelta(days=1)

    def waits_for_a_person(job):
        raise Defer(tomorrow, "page is being edited")

    Worker(results, {"interpret": waits_for_a_person}, worker_id="w1").run_once()

    [job] = jobs(results)
    assert (job.id, job.state, job.attempts, job.run_after, job.last_error) == (
        job_id,
        "queued",
        0,
        tomorrow,
        "page is being edited",
    )


def test_a_policy_hold_is_kept_with_its_reason(results):
    enqueue(results, lane="llm")

    def refused(job):
        raise HoldJob("channel not allowed", reason="policy")

    Worker(results, {"interpret": refused}, worker_id="w1").run_once()

    [job] = jobs(results)
    assert (job.state, job.hold_reason, job.attempts) == ("held", "policy", 0)


@pytest.fixture
def operations(results):
    """A stand-in for the phone operation a job's failure must report."""
    with results.connection() as conn:
        conn.execute("CREATE TABLE operation (job_id bigint PRIMARY KEY, state text)")
    return results


def mark_operation_failed(uow, job):
    uow.conn.execute(
        "INSERT INTO operation (job_id, state) VALUES (%s, %s)",
        (job.id, f"failed: {job.last_error}"),
    )


def operation_states(database):
    with database.connection() as conn:
        return conn.execute("SELECT job_id, state FROM operation").fetchall()


@pytest.mark.parametrize(
    ("raised", "max_attempts"),
    [(TimeoutError("model did not answer"), 1), (PermanentJobError("bad"), 5)],
)
def test_the_exhausted_callback_commits_with_the_failure(
    operations, raised, max_attempts
):
    job_id = enqueue(operations, max_attempts=max_attempts)

    def fails(job):
        raise raised

    worker = Worker(operations, worker_id="w1")
    worker.register("interpret", fails, on_exhausted=mark_operation_failed)
    worker.run_once()

    assert state(operations, job_id) == "failed"
    message = f"{type(raised).__name__}: {raised}"
    assert operation_states(operations) == [
        {"job_id": job_id, "state": f"failed: {message}"}
    ]


def test_the_exhausted_callback_does_not_run_while_attempts_remain(operations):
    job_id = enqueue(operations, max_attempts=2)

    def fails(job):
        raise TimeoutError("model did not answer")

    worker = Worker(operations, worker_id="w1")
    worker.register("interpret", fails, on_exhausted=mark_operation_failed)
    worker.run_once()

    assert state(operations, job_id) == "queued"
    assert operation_states(operations) == []


def timeout(job):
    raise TimeoutError("model did not answer")


def flaky_report(failures):
    """on_exhausted that fails ``failures`` times, then records the operation."""
    remaining = [failures]

    def report(uow, job):
        mark_operation_failed(uow, job)
        if remaining[0] > 0:
            remaining[0] -= 1
            raise RuntimeError("operation store unavailable")

    return report


def test_a_job_whose_exhausted_callback_fails_does_not_block_its_lane(operations):
    stuck = enqueue(operations, kind="summarize", lane="llm", max_attempts=1)
    worker = Worker(operations, worker_id="w1")
    worker.register("summarize", timeout, on_exhausted=flaky_report(99))
    worker.register("interpret", save_and_continue)
    worker.run_once()
    following = enqueue(operations, lane="llm", source_id="src-1")

    assert worker.run_once().id == following
    assert state(operations, following) == "succeeded"
    [job] = [j for j in jobs(operations) if j.id == stuck]
    assert (job.state, job.hold_reason, job.exhaust_failures) == ("held", "exhaust", 1)
    assert operation_states(operations) == []


def test_an_exhausted_callback_is_retried_with_backoff_and_commits_with_the_failure(
    operations, db_clock
):
    job_id = enqueue(operations, max_attempts=1)
    worker = Worker(operations, worker_id="w1")
    worker.register("interpret", timeout, on_exhausted=flaky_report(1))
    worker.run_once()

    worker.settle_exhaustions()  # not due yet: no second run
    db_clock.advance(seconds=29)
    worker.settle_exhaustions()
    assert state(operations, job_id) == "held"
    assert operation_states(operations) == []

    db_clock.advance(seconds=1)
    worker.settle_exhaustions()

    [job] = jobs(operations)
    assert (job.state, job.last_error, job.exhaustion_unhandled) == (
        "failed",
        "TimeoutError: model did not answer",
        False,
    )
    assert operation_states(operations) == [
        {"job_id": job_id, "state": "failed: TimeoutError: model did not answer"}
    ]


def test_a_job_whose_exhausted_callback_keeps_failing_fails_without_it(
    operations, db_clock
):
    job_id = enqueue(operations, max_attempts=1)
    worker = Worker(operations, worker_id="w1")
    worker.register("interpret", timeout, on_exhausted=flaky_report(99))
    worker.run_once()  # first callback failure
    for _ in range(2):
        db_clock.advance(hours=1)
        worker.settle_exhaustions()

    [job] = jobs(operations)
    assert (job.state, job.exhaust_failures, job.exhaustion_unhandled) == (
        "failed",
        3,
        True,
    )
    assert job.last_error == (
        "on_exhausted failed 3 times; failed without it: "
        "TimeoutError: model did not answer"
    )
    assert operation_states(operations) == []
    with operations.connection() as conn:
        events = [(e.topic, e.subject_id) for e in read_events(conn, 0)]
        unhandled = JobQueue(conn, operations.clock).unhandled_exhaustions()
    assert events == [("job.exhaustion_unhandled", str(job_id))]
    assert [found.id for found in unhandled] == [job_id]


def test_the_exhausted_callback_runs_when_the_last_attempt_lost_its_heartbeat(
    operations, db_clock
):
    job_id = enqueue(operations, max_attempts=1)
    with operations.uow() as uow:
        uow.jobs.claim("crashed")
    db_clock.advance(minutes=3)

    worker = Worker(operations, worker_id="w2")
    worker.register("interpret", save_and_continue, on_exhausted=mark_operation_failed)
    worker.run_once()

    assert operation_states(operations) == [
        {"job_id": job_id, "state": "failed: heartbeat lost: crashed"}
    ]


def test_a_second_worker_lock_on_one_database_is_refused(database):
    with WorkerLock(database.url) as first:
        with pytest.raises(WorkerAlreadyRunning):
            WorkerLock(database.url).acquire()
        assert first.held()
    with WorkerLock(database.url) as again:
        assert again.held()


def test_a_worker_that_lost_its_lock_stops_claiming_and_returns(results):
    lock = WorkerLock(results.url)
    lock.acquire()
    worker = Worker(
        results, {"interpret": save_and_continue}, poll_interval=0.01, owner=lock.held
    )
    thread = threading.Thread(target=worker.run, daemon=True)
    thread.start()
    try:
        with results.connection() as conn:
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_locks"
                " WHERE locktype = 'advisory' AND objid = 3 AND objsubid = 2"
            )
        thread.join(timeout=10)
        later = enqueue(results, source_id="src-1")

        assert not thread.is_alive()
        assert worker.lost_ownership
        assert state(results, later) == "queued"
    finally:
        lock.release()


def test_a_defer_into_the_past_still_waits_the_minimum_delay(results, db_clock):
    job_id = enqueue(results, max_attempts=1)

    def defers_to_now(job):
        raise Defer(db_clock.now - timedelta(hours=1))

    Worker(
        results,
        {"interpret": defers_to_now},
        worker_id="w1",
        min_defer=timedelta(seconds=5),
    ).run_once()

    [job] = jobs(results)
    assert (job.id, job.state, job.run_after, job.defers) == (
        job_id,
        "queued",
        db_clock.now + timedelta(seconds=5),
        1,
    )


def test_a_job_deferred_too_often_in_a_row_counts_as_failed_once(results, db_clock):
    enqueue(results, max_attempts=3)

    def always_later(job):
        raise Defer(db_clock.now)

    worker = Worker(results, {"interpret": always_later}, worker_id="w1", max_defers=2)
    for _ in range(3):
        db_clock.advance(minutes=1)
        worker.run_once()

    [job] = jobs(results)
    assert (job.state, job.attempts, job.defers, job.last_error) == (
        "queued",
        1,
        0,
        "_TooManyDefers: deferred 2 times in a row",
    )


def test_a_handler_raising_a_base_exception_fails_the_job_and_the_lane_goes_on(
    results, running_worker
):
    import asyncio

    cancelled = enqueue(results, kind="summarize", max_attempts=3)

    def cancels(job):
        raise asyncio.CancelledError()

    worker = Worker(
        results,
        {"summarize": cancels, "interpret": save_and_continue},
        lanes={"default": 1},
        poll_interval=0.01,
    )
    running_worker(worker)
    following = enqueue(results, source_id="src-1")

    assert wait_for(lambda: state(results, following) == "succeeded")
    [job] = [j for j in jobs(results) if j.id == cancelled]
    assert (job.state, job.attempts, job.last_error) == (
        "queued",
        1,
        "CancelledError: ",
    )


def test_an_interrupt_in_a_handler_fails_the_job_and_stops_the_worker(results):
    enqueue(results, max_attempts=3)

    def interrupted(job):
        raise KeyboardInterrupt()

    worker = Worker(results, {"interpret": interrupted}, worker_id="w1")
    worker.run_once()

    [job] = jobs(results)
    assert (job.state, job.attempts) == ("queued", 1)
    assert worker.stopping


def test_a_lane_thread_that_dies_stops_the_worker(results, monkeypatch):
    class Fatal(BaseException):
        pass

    worker = Worker(results, {"interpret": save_and_continue}, poll_interval=0.01)

    def broken(*args, **kwargs):
        raise Fatal()

    monkeypatch.setattr(worker, "_step", broken)
    thread = threading.Thread(target=worker.run, daemon=True)
    thread.start()
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert worker.lane_failed


def test_a_lock_check_that_does_not_answer_counts_as_a_lost_lock(database):
    lock = WorkerLock(database.url, check_timeout=0.1)
    lock.acquire()
    try:
        # The lock's connection is busy (as with a silently dropped network).
        busy = threading.Thread(
            target=lambda: lock._conn.execute("SELECT pg_sleep(1)"), daemon=True
        )
        busy.start()
        time.sleep(0.05)

        assert lock.held() is False
        busy.join(5)
        assert lock.held() is True
    finally:
        lock.release()
