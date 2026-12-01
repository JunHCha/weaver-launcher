"""Where each Source stands is decided by its newest stage row and its jobs.

A Source is finished when its newest ``interpret``/``summarize`` row is
``summarize`` done, and has failed for good when that row is ``failed`` and
no ``source.*`` job is left to try again; anything else is unfinished. A
failed attempt whose job is queued again is a retry, never a final failure;
a new ``interpret`` attempt (``sources retry``) makes a finished-as-failed
Source unfinished without deleting anything. The repair
(``pipeline.reconcile``) queues exactly the unfinished Sources that have no
job and no review package, and a capture registers work only for them.
"""

from types import SimpleNamespace

import pytest
from server.tests.work.helpers import job_for, jobs

from weaver.tracking.sources import SourceStates
from weaver.tracking.stages import StageRuns
from weaver.work.reconcile import RECONCILE, orphans, reconcile
from weaver.work.sources import INTERPRET, SUMMARIZE, needs_processing

SID = "src_01ARZ3NDEKTSV4RRFFQ69G5FAV"


def archived(database, *source_ids):
    with database.connection() as conn:
        for sid in source_ids:
            conn.execute(
                "INSERT INTO archive_source (source_id, sha256, payload_ref, channel,"
                " source_json) VALUES (%s, %s, 'unused', 'share_text', '{}')",
                (sid, sid),
            )


def summarize(database, state, *, job=None, code="TransientError"):
    """One summarize attempt ending in ``state``; ``job``: its job's state."""
    with database.uow() as uow:
        stages = StageRuns(uow.conn, uow.clock)
        stages.start(SID, "summarize")
        if state == "done":
            stages.done(SID, "summarize")
        elif state == "held":
            stages.held(SID, "summarize", code=code)
        elif state == "failed":
            stages.failed(SID, "summarize", code=code)
        if job is not None:
            queued = uow.jobs.enqueue(SUMMARIZE, source_id=SID)
            uow.conn.execute(
                "UPDATE job SET state = %s, hold_reason = %s, locked_by = %s,"
                " heartbeat_at = now() WHERE id = %s",
                (
                    job,
                    "gate" if job == "held" else None,
                    "worker" if job == "running" else None,
                    queued.id,
                ),
            )


def state(database):
    found = SourceStates(database).of([SID])
    return found[SID].state if SID in found else None


def unfinished(database):
    with database.uow() as uow:
        return [sid for sid, _ in orphans(uow)]


@pytest.mark.parametrize(
    ("row", "job", "expected", "queued_by_repair"),
    [
        ("done", None, "done", False),
        ("failed", None, "failed", False),
        # A retry closed the attempt failed, but its job runs again.
        ("failed", "queued", "retry", False),
        ("failed", "running", "processing", False),
        ("held", "held", "waiting_llm", False),
        ("held", "queued", "waiting_llm", False),
        ("running", "queued", "processing", False),
        # An unfinished row without a job: the repair gives it one.
        ("running", None, "processing", True),
    ],
)
def test_the_newest_row_and_the_jobs_decide_the_state(
    database, row, job, expected, queued_by_repair
):
    archived(database, SID)
    summarize(database, row, job=job)
    assert state(database) == expected
    assert (SID in unfinished(database)) == queued_by_repair
    with database.uow() as uow:
        assert needs_processing(uow, SID) == queued_by_repair


def test_a_retrying_source_is_final_only_once_its_job_is_gone(database):
    archived(database, SID)
    summarize(database, "failed", job="queued")
    assert state(database) == "retry"
    with database.uow() as uow:
        uow.conn.execute("UPDATE job SET state = 'failed'")
    assert state(database) == "failed"
    assert unfinished(database) == []


def test_a_new_interpret_attempt_makes_a_failed_source_unfinished(database):
    archived(database, SID)
    summarize(database, "failed")
    with database.uow() as uow:
        StageRuns(uow.conn, uow.clock).waiting(SID, "interpret")
    assert state(database) == "processing"
    assert unfinished(database) == [SID]
    with database.uow() as uow:
        runs = StageRuns(uow.conn, uow.clock).for_source(SID)
    assert [(r.stage, r.state) for r in runs] == [
        ("interpret", "waiting"),
        ("summarize", "failed"),
    ]


def test_a_source_with_a_review_package_is_never_queued_by_the_repair(database):
    other = "src_01ARZ3NDEKTSV4RRFFQ69G5FAW"
    archived(database, SID, other)
    with database.connection() as conn:
        conn.execute(
            "INSERT INTO summary_package (id, revision, package, script)"
            " VALUES ('pkg', 1, %s, ''), ('broken', 1, 'not json', '')",
            (f'{{"source_id": "{SID}"}}',),
        )
    # No stage row at all (a lost import), yet its review exists already.
    assert unfinished(database) == [other]
    commit = reconcile(SimpleNamespace())(job_for(RECONCILE, "-"))  # type: ignore[arg-type]
    with database.uow() as uow:
        commit(uow)
    assert [job["source_id"] for job in jobs(database, INTERPRET)] == [other]


def test_sources_without_rows_or_jobs_are_not_listed_and_counts_cover_the_rest(
    database,
):
    archived(database, SID)
    assert SourceStates(database).all() == {}
    summarize(database, "failed", job="queued")
    assert SourceStates(database).counts() == {"retry": 1}
