"""Registered work runs once, in order, within each lane's limit, and survives crashes.

A job registered twice under one dedupe key exists once until it finishes. A
job waits for its ``run_after`` time, is handed to exactly one worker at a time
(rows another transaction is claiming are skipped, not waited on), and the
``llm`` and ``wiki`` lanes run one job at a time across all workers. A failure
is retried with growing backoff, capped at an hour, until ``max_attempts`` and
then stays failed. A deferred job runs again at the time it named without
spending an attempt. A held job keeps its attempt and runs again only when
resumed; every hold has a reason, and resuming by reason leaves the other
holds alone. A job held for the LLM gate is never left held once the gate
reopened. A worker that stops sending heartbeats loses its job to the queue,
and its late result is refused. A heartbeat never deadlocks the commit of the
job it keeps alive.
"""

import threading
import time
from datetime import timedelta

import psycopg
import pytest

from weaver.jobs.queue import JobQueue, LostJob, adopted_owner
from weaver.tracking.llm import LlmGate


def enqueue(database, kind="digest.build", **options):
    with database.uow() as uow:
        return uow.jobs.enqueue(kind, **options)


def claim(database, worker="w1", **options):
    with database.uow() as uow:
        return uow.jobs.claim(worker, **options)


def job(database, job_id):
    with database.connection() as conn:
        return JobQueue(conn, database.clock).get(job_id)


def test_registering_the_same_dedupe_key_twice_keeps_one_unfinished_job(database):
    first = enqueue(database, dedupe_key="digest:2026-11-30")
    second = enqueue(database, dedupe_key="digest:2026-11-30")

    assert first.created is True
    assert second.created is False
    assert second.id == first.id


def test_a_finished_job_does_not_block_registering_its_dedupe_key_again(database):
    first = enqueue(database, dedupe_key="digest:2026-11-30")
    claimed = claim(database)
    with database.uow() as uow:
        uow.jobs.complete(claimed.id, "w1")

    again = enqueue(database, dedupe_key="digest:2026-11-30")

    assert again.created is True
    assert again.id != first.id


def test_a_job_is_not_claimed_before_its_run_after_time(database, db_clock):
    later = db_clock.now + timedelta(minutes=5)
    registered = enqueue(database, run_after=later)

    assert claim(database) is None
    db_clock.advance(minutes=5)
    assert claim(database).id == registered.id


def test_ready_jobs_are_claimed_oldest_first(database, db_clock):
    first = enqueue(database, kind="first")
    db_clock.advance(seconds=1)
    second = enqueue(database, kind="second")

    assert [claim(database).id, claim(database).id] == [first.id, second.id]
    assert claim(database) is None


def test_claiming_records_the_worker_and_spends_an_attempt(database, db_clock):
    registered = enqueue(database, payload={"day": "2026-11-30"}, source_id="src-1")

    claimed = claim(database, worker="host:1")

    assert (claimed.id, claimed.state, claimed.locked_by, claimed.attempts) == (
        registered.id,
        "running",
        "host:1",
        1,
    )
    assert claimed.payload == {"day": "2026-11-30"}
    assert claimed.source_id == "src-1"
    assert claimed.heartbeat_at == db_clock.now


def test_claim_can_be_limited_to_the_kinds_a_worker_handles(database):
    enqueue(database, kind="wiki.compile")
    wanted = enqueue(database, kind="digest.build")

    assert claim(database, kinds=["digest.build"]).id == wanted.id
    assert claim(database, kinds=["digest.build"]) is None


def test_a_job_being_claimed_by_another_transaction_is_skipped(database):
    locked = enqueue(database, kind="first")
    free = enqueue(database, kind="second")

    with psycopg.connect(database.url) as other:
        other.execute("SELECT id FROM job WHERE id = %s FOR UPDATE", (locked.id,))
        assert claim(database).id == free.id
    assert claim(database).id == locked.id


def test_claim_can_be_limited_to_lanes(database):
    enqueue(database, kind="summarize", lane="llm")
    wanted = enqueue(database, kind="digest.build")

    assert claim(database, lanes=["default"]).id == wanted.id
    assert claim(database, lanes=["default", "wiki"]) is None


def test_concurrent_workers_never_claim_the_same_job(database):
    registered = {enqueue(database, kind=f"job-{n}").id for n in range(12)}
    workers = 4
    barrier = threading.Barrier(workers)
    claimed: list[int] = []
    errors: list[BaseException] = []

    def drain(worker: str) -> None:
        barrier.wait()
        try:
            while (found := claim(database, worker=worker)) is not None:
                claimed.append(found.id)
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=drain, args=(f"w{n}",)) for n in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert sorted(claimed) == sorted(registered)


@pytest.mark.parametrize("lane", ["llm", "wiki"])
def test_single_runner_lanes_run_one_job_at_a_time(database, lane):
    first = enqueue(database, kind="first", lane=lane)
    second = enqueue(database, kind="second", lane=lane)
    other = enqueue(database, kind="other")

    assert claim(database, worker="w1").id == first.id
    assert claim(database, worker="w2").id == other.id
    assert claim(database, worker="w3") is None

    with database.uow() as uow:
        uow.jobs.complete(first.id, "w1")
    assert claim(database, worker="w3").id == second.id


def test_the_default_lane_runs_jobs_in_parallel(database):
    first = enqueue(database, kind="first")
    second = enqueue(database, kind="second")

    assert {claim(database, worker="w1").id, claim(database, worker="w2").id} == {
        first.id,
        second.id,
    }


def test_a_failed_job_is_retried_after_a_growing_backoff(database, db_clock):
    registered = enqueue(database, max_attempts=3)
    claim(database)
    with database.uow() as uow:
        failed = uow.jobs.fail(registered.id, "w1", "TimeoutError: model")

    assert (failed.state, failed.last_error) == ("queued", "TimeoutError: model")
    assert failed.run_after == db_clock.now + timedelta(seconds=30)
    db_clock.advance(seconds=29)
    assert claim(database) is None
    db_clock.advance(seconds=1)
    claim(database)
    with database.uow() as uow:
        failed = uow.jobs.fail(registered.id, "w1", "TimeoutError: model")
    assert failed.run_after == db_clock.now + timedelta(seconds=60)


def test_a_job_that_used_every_attempt_stays_failed(database, db_clock):
    registered = enqueue(database, max_attempts=2)
    for _ in range(2):
        claim(database)
        with database.uow() as uow:
            last = uow.jobs.fail(registered.id, "w1", "ValueError: bad")
        db_clock.advance(hours=1)

    assert (last.state, last.attempts, last.finished_at) == (
        "failed",
        2,
        db_clock.now - timedelta(hours=1),
    )
    assert claim(database) is None


def test_an_operator_retry_queues_a_failed_job_with_every_attempt(database):
    registered = enqueue(database, max_attempts=1, dedupe_key="apply:pkg")
    claim(database)
    with database.uow() as uow:
        uow.jobs.fail(registered.id, "w1", "boom")
        retried = uow.jobs.retry(registered.id)
    assert (retried.state, retried.attempts, retried.last_error) == (
        "queued",
        0,
        None,
    )
    assert claim(database).id == registered.id


def test_only_a_failed_job_without_an_unfinished_twin_is_retried(database):
    queued = enqueue(database)
    with pytest.raises(ValueError, match="only a failed job"), database.uow() as uow:
        uow.jobs.retry(queued.id)
    first = enqueue(database, kind="apply", max_attempts=1, dedupe_key="apply:pkg")
    claim(database, kinds=["apply"])
    with database.uow() as uow:
        uow.jobs.fail(first.id, "w1", "boom")
    enqueue(database, kind="apply", dedupe_key="apply:pkg")  # registered again
    with pytest.raises(ValueError, match="same key"), database.uow() as uow:
        uow.jobs.retry(first.id)


def test_a_permanent_failure_is_not_retried(database):
    registered = enqueue(database, max_attempts=5)
    claim(database)

    with database.uow() as uow:
        failed = uow.jobs.fail(registered.id, "w1", "bad payload", retry=False)

    assert (failed.state, failed.attempts) == ("failed", 1)


def test_a_held_job_keeps_its_attempt_until_resumed(database):
    registered = enqueue(database, lane="llm", max_attempts=1)
    claim(database)

    with database.uow() as uow:
        held = uow.jobs.hold(
            registered.id, "w1", reason="manual", detail="waiting for a person"
        )
    assert (held.state, held.hold_reason, held.attempts, held.last_error) == (
        "held",
        "manual",
        0,
        "waiting for a person",
    )
    assert claim(database) is None

    with database.uow() as uow:
        assert uow.jobs.resume(registered.id) is True
    assert claim(database).attempts == 1


def test_a_deferred_job_runs_again_at_its_time_without_spending_an_attempt(
    database, db_clock
):
    registered = enqueue(database, max_attempts=1)
    claim(database)
    later = db_clock.now + timedelta(hours=8)

    with database.uow() as uow:
        deferred = uow.jobs.defer(registered.id, "w1", later, "page being edited")

    assert (deferred.state, deferred.attempts, deferred.run_after) == (
        "queued",
        0,
        later,
    )
    db_clock.advance(hours=7, minutes=59)
    assert claim(database) is None
    db_clock.advance(minutes=1)
    assert claim(database).attempts == 1


def test_a_hold_needs_a_known_reason(database):
    registered = enqueue(database)
    claim(database)

    with pytest.raises(ValueError, match="hold reason"), database.uow() as uow:
        uow.jobs.hold(registered.id, "w1", reason="later", detail="")


def test_resuming_by_reason_leaves_jobs_held_for_another_reason(database):
    policy = enqueue(database, kind="summarize", lane="llm")
    claim(database)
    with database.uow() as uow:
        uow.jobs.hold(policy.id, "w1", reason="policy", detail="blocked channel")
    manual = enqueue(database, kind="digest.build")
    claim(database)
    with database.uow() as uow:
        uow.jobs.hold(manual.id, "w1", reason="manual", detail="paused")

    with database.uow() as uow:
        assert uow.jobs.resume(policy.id, reason="manual") is False
        assert uow.jobs.resume_lane("llm", reason="gate") == 0
        assert uow.jobs.resume_held("manual") == 1

    assert (job(database, policy.id).state, job(database, manual.id).state) == (
        "held",
        "queued",
    )
    with database.uow() as uow:
        assert uow.jobs.resume(policy.id) is True
    assert job(database, policy.id).hold_reason is None


def test_a_held_job_still_blocks_its_dedupe_key(database):
    registered = enqueue(database, dedupe_key="summary:src-1")
    claim(database)
    with database.uow() as uow:
        uow.jobs.hold(registered.id, "w1", reason="manual", detail="waiting")

    assert enqueue(database, dedupe_key="summary:src-1").id == registered.id


def test_a_job_whose_heartbeat_stopped_returns_to_the_queue(database, db_clock):
    registered = enqueue(database, max_attempts=3)
    claim(database, worker="crashed")
    db_clock.advance(minutes=3)

    with database.uow() as uow:
        assert uow.jobs.reclaim_stale(timedelta(minutes=2)) == [registered.id]

    requeued = job(database, registered.id)
    assert (requeued.state, requeued.locked_by, requeued.last_error) == (
        "queued",
        None,
        "heartbeat lost: crashed",
    )
    assert claim(database, worker="w2").id == registered.id


def test_a_fresh_heartbeat_keeps_the_job_with_its_worker(database, db_clock):
    registered = enqueue(database)
    claim(database, worker="w1")
    db_clock.advance(minutes=1, seconds=30)
    with database.uow() as uow:
        assert uow.jobs.heartbeat(registered.id, "w1") is True
    db_clock.advance(minutes=1, seconds=30)

    with database.uow() as uow:
        assert uow.jobs.reclaim_stale(timedelta(minutes=2)) == []
    assert job(database, registered.id).locked_by == "w1"


def wait_until_a_session_waits_for_a_row_lock(conn) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        row = conn.execute(
            "SELECT count(*) AS n FROM pg_locks WHERE NOT granted"
        ).fetchone()
        if row["n"]:
            return
        time.sleep(0.02)
    raise AssertionError("no session waited for a lock")


def test_a_heartbeat_during_the_adopting_jobs_commit_waits_for_it(database):
    """The commit finishes the adopted jobs, then the adopting one; a heartbeat
    arriving in between waits instead of deadlocking (and aborting) it."""
    adopter = enqueue(database, kind="source.summarize")
    adopted = enqueue(database, kind="source.summarize")
    claim(database)
    with database.uow() as uow:
        uow.jobs.adopt(adopter.id, "w1", "source.summarize", [adopted.id])
    beats: list[bool] = []

    def beat() -> None:
        with database.uow() as uow:
            beats.append(uow.jobs.heartbeat(adopter.id, "w1"))

    with database.uow() as commit:
        commit.jobs.complete(adopted.id, adopted_owner("w1", adopter.id))
        beater = threading.Thread(target=beat)
        beater.start()
        wait_until_a_session_waits_for_a_row_lock(commit.conn)
        commit.jobs.complete(adopter.id, "w1")
    beater.join(timeout=10)

    assert beats == [False]  # the job finished; nothing is left to keep alive
    assert {job(database, i).state for i in (adopter.id, adopted.id)} == {"succeeded"}


def test_a_lost_job_past_its_last_attempt_fails_instead_of_rerunning(
    database, db_clock
):
    registered = enqueue(database, max_attempts=1)
    claim(database, worker="crashed")
    db_clock.advance(minutes=3)

    with database.uow() as uow:
        uow.jobs.reclaim_stale(timedelta(minutes=2))

    assert job(database, registered.id).state == "failed"
    assert claim(database) is None


def test_the_late_result_of_a_reclaimed_job_is_refused(database, db_clock):
    registered = enqueue(database)
    claim(database, worker="slow")
    db_clock.advance(minutes=3)
    with database.uow() as uow:
        uow.jobs.reclaim_stale(timedelta(minutes=2))
    claim(database, worker="w2")

    with database.uow() as uow:
        assert uow.jobs.heartbeat(registered.id, "slow") is False
    with pytest.raises(LostJob), database.uow() as uow:
        uow.jobs.complete(registered.id, "slow")
    assert job(database, registered.id).locked_by == "w2"


def test_max_attempts_must_allow_at_least_one_run(database):
    with pytest.raises(ValueError, match="max_attempts"):
        enqueue(database, max_attempts=0)


def test_the_backoff_stops_growing_at_its_cap(database, db_clock):
    registered = enqueue(database, max_attempts=10_000)
    claim(database)
    with database.connection() as conn:
        conn.execute("UPDATE job SET attempts = 5000 WHERE id = %s", (registered.id,))

    with database.uow() as uow:
        failed = uow.jobs.fail(registered.id, "w1", "TimeoutError: model")

    assert failed.run_after == db_clock.now + timedelta(hours=1)


def close_gate(database):
    with database.uow() as uow:
        LlmGate(uow.conn, uow.clock).close("usage limit")


def test_a_job_is_held_for_the_gate_only_while_the_gate_is_closed(database):
    registered = enqueue(database, lane="llm")
    claim(database)
    close_gate(database)

    with database.uow() as uow:
        held = uow.jobs.hold_for_gate(registered.id, "w1", "usage limit")

    assert (held.state, held.hold_reason, held.attempts) == ("held", "gate", 0)


def test_a_gate_hold_after_the_gate_reopened_requeues_the_job(database):
    registered = enqueue(database, lane="llm")
    claim(database)

    with database.uow() as uow:
        requeued = uow.jobs.hold_for_gate(registered.id, "w1", "usage limit")

    assert (requeued.state, requeued.attempts) == ("queued", 0)
    assert claim(database, worker="w2").id == registered.id


def test_a_gate_hold_racing_a_reopen_never_leaves_the_job_held(database):
    registered = enqueue(database, lane="llm")
    claim(database)
    close_gate(database)
    outcome: list[str] = []

    def hold() -> None:
        with database.uow() as uow:
            outcome.append(
                uow.jobs.hold_for_gate(registered.id, "w1", "usage limit").state
            )

    with database.uow() as reopening:
        LlmGate(reopening.conn, reopening.clock).reopen()
        holder = threading.Thread(target=hold)
        holder.start()
        holder.join(timeout=0.3)
        assert holder.is_alive()  # waits for the reopen to commit
    holder.join(timeout=10)

    assert outcome == ["queued"]
    assert job(database, registered.id).state == "queued"


def test_a_reopen_racing_a_gate_hold_requeues_the_held_job(database):
    registered = enqueue(database, lane="llm")
    claim(database)
    close_gate(database)
    resumed: list[int] = []

    def reopen() -> None:
        with database.uow() as uow:
            resumed.append(LlmGate(uow.conn, uow.clock).reopen())

    with database.uow() as holding:
        holding.jobs.hold_for_gate(registered.id, "w1", "usage limit")
        opener = threading.Thread(target=reopen)
        opener.start()
        opener.join(timeout=0.3)
        assert opener.is_alive()  # waits for the hold to commit
    opener.join(timeout=10)

    assert resumed == [1]
    assert job(database, registered.id).state == "queued"
