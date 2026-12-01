"""A subscription CLI backlog is summarized in batches, so it spends fewer calls.

With a subscription CLI backend (a daily call allowance), a ``source.summarize``
job that finds at least ``llm.batch_summary_min_backlog`` (5) ready summaries
of its channel takes up to ``llm.batch_summary_max_sources`` (5) of them into
one ``loom.summary_batch`` call: a backlog of N costs ⌈N/5⌉ calls instead of N.
Each Source still gets exactly one review package, its own stages, progress
item and ``runtime_source`` row, and its job ends ``succeeded`` in the unit
that stores it. API backends, a threshold of 0, smaller backlogs and Sources
that do not fit a batch (a long script, a policy refusal, a package already
stored) are summarized one by one. A Source the batch call rejects, and every
Source of a batch call that failed as a whole, is summarized alone from then
on; two whole failures in a day pause batching until local midnight. A limit
closes the gate and the batch's Sources wait for it. Adopted jobs belong to
the adopting job: no other lane or worker takes them, they share its
heartbeat, and they return to the queue if it dies before its commit.
"""

import math
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from server.tests.work.helpers import (
    advance,
    gate,
    jobs,
    packages,
    rig,
    runtime_row,
    send,
    stages,
)

from weaver.jobs.queue import JobQueue
from weaver.llm.errors import InvalidJson, LlmError, RateLimited, UsageLimited
from weaver.llm.policy import LlmPolicy
from weaver.runtime.ledger import RuntimeLedger
from weaver.runtime.progress import PipelineJournal
from weaver.work.sources import SUMMARIZE

BATCH = "loom.summary_batch"
SINGLE = "loom.summary"


def text(n: int) -> str:
    return f"합성 회의 메모 {n}번: 검색 시안을 금요일에 검토하기로 했다."


def backlog(config, database, count: int, *, first: int = 0) -> list[str]:
    """``count`` captures (distinct texts); their Source IDs, oldest first."""
    return [
        send(config, database, text(n), n=n).source_id
        for n in range(first, first + count)
    ]


def batch_rows(database) -> int:
    with database.connection() as conn:
        row = conn.execute(
            "SELECT count(*) AS n FROM llm_call WHERE purpose = %s", (BATCH,)
        ).fetchone()
    return int(row["n"])


def assert_reviewed_once(database, ids: list[str]) -> None:
    for sid in ids:
        assert packages(database, sid) == 1
        assert runtime_row(database, sid)["status"] == "done"
        assert ("summarize", "done") in stages(database, sid)
        assert PipelineJournal(database).get(sid).status == "review"
    assert {job["state"] for job in jobs(database, SUMMARIZE)} == {"succeeded"}


@pytest.mark.parametrize("count", [5, 6, 12])
def test_a_backlog_of_five_or_more_costs_one_call_per_five_sources(
    database, tmp_path, count
):
    config, server, llm = rig(database, tmp_path, backend="claude_cli")
    ids = backlog(config, database, count)
    server.drain()
    assert len(llm.calls) == math.ceil(count / 5)
    assert [len(batch) for batch in llm.batches] == {
        5: [5],
        6: [5],
        12: [5, 5, 2],
    }[count]
    assert llm.calls.count(SINGLE) == (1 if count == 6 else 0)
    # One llm_call row (and one daily slot) per batch call.
    assert batch_rows(database) == len(llm.batches)
    assert_reviewed_once(database, ids)


def test_fewer_than_five_waiting_are_summarized_one_by_one(database, tmp_path):
    config, server, llm = rig(database, tmp_path, backend="claude_cli")
    ids = backlog(config, database, 4)
    server.drain()
    assert llm.calls == [SINGLE] * 4
    assert_reviewed_once(database, ids)


def test_a_threshold_of_zero_turns_batching_off(database, tmp_path):
    config, server, llm = rig(
        database,
        tmp_path,
        backend="claude_cli",
        extra="batch_summary_min_backlog = 0\n",
    )
    backlog(config, database, 5)
    server.drain()
    assert llm.calls == [SINGLE] * 5


def test_an_api_backend_never_batches(database, tmp_path):
    config, server, llm = rig(database, tmp_path, backend="anthropic")
    ids = backlog(config, database, 5)
    server.drain()
    assert llm.calls == [SINGLE] * 5
    assert_reviewed_once(database, ids)


def test_a_long_script_is_summarized_on_its_own(database, tmp_path):
    config, server, llm = rig(database, tmp_path, backend="claude_cli")
    server.services.sources.drafts.revision_threshold = 60
    long = send(config, database, text(9) + " 추가 설명" * 10, n=9).source_id
    ids = backlog(config, database, 5)
    server.drain()
    assert [sorted(batch) for batch in llm.batches] == [sorted(ids)]
    # The long one is polished and summarized alone, as a single Source is.
    assert sorted(llm.calls) == sorted([BATCH, "loom.polish", SINGLE])
    assert_reviewed_once(database, [long, *ids])


def test_a_source_the_policy_refuses_stays_out_of_the_batch(database, tmp_path):
    blocked: set[str] = set()

    class Origin:
        def resolve(self, source_id):
            return None if source_id in blocked else ("share_text", None)

    policy = LlmPolicy(Origin(), shared_sources=lambda: (), webex_present=lambda: False)
    config, server, llm = rig(database, tmp_path, backend="claude_cli", policy=policy)
    refused = send(config, database, text(9), n=9).source_id
    blocked.add(refused)
    ids = backlog(config, database, 5)
    server.drain()
    assert llm.calls == [BATCH]
    assert sorted(llm.batches[0]) == sorted(ids)
    [held] = [j for j in jobs(database, SUMMARIZE) if j["source_id"] == refused]
    assert (held["state"], held["hold_reason"]) == ("held", "policy")
    assert packages(database, refused) == 0


def test_a_source_with_a_stored_package_is_not_summarized_again(database, tmp_path):
    config, server, llm = rig(database, tmp_path, backend="claude_cli")
    [first] = backlog(config, database, 1, first=9)
    server.drain()
    ids = backlog(config, database, 5)
    with database.uow() as uow:  # its summary runs again (a rerun)
        uow.jobs.enqueue(SUMMARIZE, lane="llm", source_id=first)
    server.drain()
    assert llm.calls == [SINGLE, BATCH]
    assert sorted(llm.batches[0]) == sorted(ids)
    assert_reviewed_once(database, [first, *ids])


@pytest.mark.parametrize("rejected", [0, 3], ids=["the-adopting-job", "a-sibling"])
def test_a_source_the_batch_rejects_is_summarized_alone_and_never_rebatched(
    database, tmp_path, rejected
):
    config, server, llm = rig(database, tmp_path, backend="claude_cli")
    ids = backlog(config, database, 5)
    llm.drop = {ids[rejected]}
    server.drain()
    assert llm.calls == [BATCH, SINGLE]
    assert_reviewed_once(database, ids)
    assert RuntimeLedger(database).batch_fallback_ids() == {ids[rejected]}


def test_a_failed_batch_goes_one_by_one_and_two_in_a_day_pause_batching(
    database, tmp_path
):
    config, server, llm = rig(database, tmp_path, backend="claude_cli")
    ids = backlog(config, database, 15)
    llm.fail(InvalidJson(), None, None, None, None, None, InvalidJson())
    server.drain()
    assert llm.calls.count(BATCH) == 2
    assert llm.calls.count(SINGLE) == 15
    assert_reviewed_once(database, ids)
    ledger = RuntimeLedger(database)
    assert len(ledger.batch_fallback_ids()) == 10
    today = database.clock().astimezone(ZoneInfo("Asia/Seoul")).date().isoformat()
    assert ledger.batch_paused(today)
    # The batch's failure spent none of the Sources' own allowance.
    assert {runtime_row(database, sid)["attempts"] for sid in ids} == {1}


def test_the_daily_pause_ends_at_local_midnight(database, tmp_path):
    config, server, llm = rig(database, tmp_path, backend="claude_cli")
    seoul = ZoneInfo("Asia/Seoul")
    now = database.clock().astimezone(seoul)
    midnight = datetime(now.year, now.month, now.day, tzinfo=seoul) + timedelta(1)
    advance(database, (midnight - now).total_seconds() - 60)  # 23:59
    day = database.clock().astimezone(seoul).date().isoformat()
    ledger = RuntimeLedger(database)
    ledger.record_batch_result(day, frozenset(), whole_failure=True)
    ledger.record_batch_result(day, frozenset(), whole_failure=True)
    backlog(config, database, 5)
    server.drain()
    assert llm.calls == [SINGLE] * 5
    advance(database, 60)  # 00:00 the next day
    backlog(config, database, 5, first=10)
    server.drain()
    assert llm.calls[5:] == [BATCH]


def claim_and_draft(server, database):
    """Claim the oldest summary and run its handler without committing (as a
    worker that dies between the batch call and the commit)."""
    with database.uow() as uow:
        job = uow.jobs.claim(server.worker.worker_id, kinds=[SUMMARIZE])
    assert job is not None
    commit = server.services.sources.summarize(job)
    assert commit is not None
    return job, commit


def summaries(config, database, server, count: int) -> list[str]:
    ids = backlog(config, database, count)
    while len(jobs(database, SUMMARIZE)) < count:  # interpret, not summarize
        server.worker.run_once(lane="default")
    return ids


def test_a_worker_dying_after_the_batch_call_requeues_its_sources(database, tmp_path):
    config, server, llm = rig(database, tmp_path, backend="claude_cli")
    ids = summaries(config, database, server, 5)
    claim_and_draft(server, database)  # the commit never happens
    assert {job["state"] for job in jobs(database, SUMMARIZE)} == {"running"}
    assert all(packages(database, sid) == 0 for sid in ids)
    # Every adopted job goes stale with the adopting job's heartbeat.
    advance(database, timedelta(minutes=3).total_seconds())
    server.drain()
    assert llm.calls == [BATCH] + [SINGLE] * 5  # they now go one by one
    assert_reviewed_once(database, ids)


def test_no_other_lane_or_restarted_worker_takes_an_adopted_source(database, tmp_path):
    config, server, llm = rig(database, tmp_path, backend="claude_cli")
    ids = summaries(config, database, server, 5)
    job, commit = claim_and_draft(server, database)
    with database.uow() as uow:
        # Even without the llm lane's limit, nothing of the batch is free.
        unlimited = JobQueue(uow.conn, uow.clock, lane_limits={})
        assert unlimited.claim("other-lane", kinds=[SUMMARIZE]) is None
    # The adopting job's heartbeat keeps its adopted jobs alive too.
    advance(database, 100)
    with database.uow() as uow:
        assert uow.jobs.heartbeat(job.id, server.worker.worker_id)
    advance(database, 100)
    with database.uow() as uow:
        assert uow.jobs.reclaim_stale(timedelta(minutes=2)) == []
    with database.uow() as uow:
        commit(uow)
        uow.jobs.complete(job.id, server.worker.worker_id)
    server.drain()  # a restarted worker finds nothing left
    assert llm.calls == [BATCH]
    assert_reviewed_once(database, ids)


def review_events(database, sid: str) -> int:
    with database.connection() as conn:
        row = conn.execute(
            "SELECT count(*) AS n FROM outbox_event WHERE topic = 'review.created'"
            " AND payload->>'source_id' = %s",
            (sid,),
        ).fetchone()
    return int(row["n"])


def test_a_source_lost_to_the_batch_before_its_commit_is_announced_once(
    database, tmp_path
):
    """An adopted job reclaimed before the commit stores nothing of the batch:
    no package and no ``review.created``; it is reviewed (and announced) alone."""
    config, server, llm = rig(database, tmp_path, backend="claude_cli")
    ids = summaries(config, database, server, 5)
    job, commit = claim_and_draft(server, database)
    lost = next(j for j in jobs(database, SUMMARIZE) if j["source_id"] == ids[2])
    with database.uow() as uow:  # as a reclaim does
        uow.jobs.release_adopted(job.id, server.worker.worker_id, [lost["id"]])
    with database.uow() as uow:
        commit(uow)
        uow.jobs.complete(job.id, server.worker.worker_id)
    assert packages(database, ids[2]) == 0
    assert review_events(database, ids[2]) == 0
    server.drain()
    assert llm.calls == [BATCH, SINGLE]
    assert_reviewed_once(database, ids)
    assert [review_events(database, sid) for sid in ids] == [1] * 5


def test_a_batch_call_cut_short_by_the_stop_is_not_a_batch_failure(database, tmp_path):
    """Stopping the worker mid-call neither counts toward the day's pause nor
    sends the Sources one by one; they wait for the restart, attempts intact."""
    config, server, llm = rig(database, tmp_path, backend="claude_cli")
    ids = summaries(config, database, server, 5)
    llm.during = server.worker.stop
    llm.fail(LlmError())
    server.worker.run_once("llm")
    assert llm.calls == [BATCH]
    assert RuntimeLedger(database).batch_fallback_ids() == set()
    assert {(j["state"], j["attempts"]) for j in jobs(database, SUMMARIZE)} == {
        ("queued", 0)
    }
    assert all(packages(database, sid) == 0 for sid in ids)


@pytest.mark.parametrize(
    ("error", "seconds"), [(RateLimited, 300), (UsageLimited, 3600)]
)
def test_a_limited_batch_call_closes_the_gate_and_its_sources_wait(
    database, tmp_path, error, seconds
):
    config, server, llm = rig(database, tmp_path, backend="claude_cli")
    ids = backlog(config, database, 5)
    llm.fail(error())
    server.drain()
    assert llm.calls == [BATCH]
    assert gate(database)["state"] == "closed"
    states = {(j["state"], j["hold_reason"], j["attempts"]) for j in jobs(database)}
    assert {s for s in states if s[0] != "succeeded"} == {
        ("held", "gate", 0),
        ("queued", None, 0),
    }
    assert {runtime_row(database, sid)["status"] for sid in ids} == {"waiting_llm"}
    assert RuntimeLedger(database).batch_fallback_ids() == set()
    advance(database, seconds)
    server.tick()  # the probe reopens the gate; the backlog batches again
    assert llm.calls == [BATCH, BATCH]
    assert_reviewed_once(database, ids)


def test_the_policy_is_what_the_individual_path_checks_after_a_refused_batch(
    database, tmp_path
):
    """A batch the policy refuses as a whole returns every Source to its own
    checks (the batch's provenance is wider than each Source's)."""
    calls = {"n": 0}

    class Origin:
        def resolve(self, source_id):
            return ("share_text", None)

    policy = LlmPolicy(Origin(), shared_sources=lambda: (), webex_present=lambda: False)
    original = policy.prepare

    def prepare(system, user):
        if system:  # the batch call itself (eligibility checks pass "")
            calls["n"] += 1
            if calls["n"] == 1:
                from weaver.llm.policy import PolicyBlocked

                raise PolicyBlocked()
        return original(system, user)

    policy.prepare = prepare  # type: ignore[method-assign]
    config, server, llm = rig(database, tmp_path, backend="claude_cli", policy=policy)
    ids = backlog(config, database, 5)
    server.drain()
    assert llm.calls == [SINGLE] * 5
    assert RuntimeLedger(database).batch_fallback_ids() == set(ids)
    assert_reviewed_once(database, ids)
