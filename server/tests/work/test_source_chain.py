"""A capture becomes exactly one review through a chain of worker jobs.

The manifest request itself registers ``source.interpret`` (no 5-second tick
to wait for); interpreting registers ``source.summarize``; summarizing stores
the review package, the stages and the phone's progress item in one unit and
nothing follows until the person decides. Every step can run again (a lost
worker, a reclaim) and converges on the same single package. Repair
(``pipeline.reconcile``) queues only Sources that are neither final nor
queued, so Sources imported as done or failed are never drafted again.
"""

import json
from datetime import timedelta

import pytest
from server.tests.harness.loop import Server, start
from server.tests.work.helpers import (
    advance,
    jobs,
    open_policy,
    packages,
    rig,
    runtime_row,
    send,
    stages,
)

from weaver.jobs.worker import Worker
from weaver.runtime.ledger import RuntimeLedger
from weaver.runtime.progress import PipelineJournal
from weaver.work.assemble import Plugins
from weaver.work.reconcile import RECONCILE
from weaver.work.sources import INTERPRET, SUMMARIZE


def kinds(database):
    return [
        (job["kind"], job["state"]) for job in jobs(database) if "source" in job["kind"]
    ]


def test_a_capture_queues_its_interpretation_in_the_capture_unit(database, tmp_path):
    config, server, llm = rig(database, tmp_path)
    source = send(config, database)
    # Nothing ran yet: the manifest request alone registered the first job.
    [job] = jobs(database, INTERPRET)
    assert (job["source_id"], job["lane"], job["state"]) == (
        source.source_id,
        "default",
        "queued",
    )
    assert stages(database, source.source_id) == [
        ("collect", "done"),
        ("interpret", "waiting"),
    ]
    item = PipelineJournal(database).get(source.source_id)
    assert (item.location, item.status) == ("spinner", "working")


def test_the_chain_interprets_summarizes_and_waits_for_the_person(database, tmp_path):
    config, server, llm = rig(database, tmp_path)
    source = send(config, database)
    server.drain()
    sid = source.source_id
    assert kinds(database) == [(INTERPRET, "succeeded"), (SUMMARIZE, "succeeded")]
    assert [job["lane"] for job in jobs(database, SUMMARIZE)] == ["llm"]
    assert llm.calls == ["loom.summary"]
    assert packages(database, sid) == 1
    assert stages(database, sid) == [
        ("collect", "done"),
        ("interpret", "done"),
        ("review", "waiting"),
        ("summarize", "done"),
    ]
    assert runtime_row(database, sid)["status"] == "done"
    item = PipelineJournal(database).get(sid)
    assert (item.location, item.status, item.package_revision) == ("user", "review", 1)
    with database.connection() as conn:
        topics = [
            row["topic"]
            for row in conn.execute("SELECT topic FROM outbox_event ORDER BY seq")
        ]
    assert topics == ["source.collected", "source.interpreted", "review.created"]


def test_the_same_capture_sent_again_registers_no_second_job(database, tmp_path):
    config, server, llm = rig(database, tmp_path)
    first = send(config, database)
    again = send(config, database)  # a lost response: the phone sends it again
    assert again.source_id == first.source_id
    assert len(jobs(database, INTERPRET)) == 1
    server.drain()
    send(config, database)  # after it was processed
    assert len(jobs(database, INTERPRET)) == 1
    assert packages(database, first.source_id) == 1


def test_a_second_capture_of_the_same_body_adds_no_job(database, tmp_path):
    config, server, llm = rig(database, tmp_path)
    first = send(config, database, n=1)
    second = send(config, database, n=2)  # another capture of the same text
    assert second.source_id == first.source_id
    assert len(jobs(database, INTERPRET)) == 1


def test_a_rerun_after_the_package_committed_keeps_one_package(database, tmp_path):
    config, server, llm = rig(database, tmp_path)
    source = send(config, database)
    server.drain()
    # The summarize job runs once more (as a reclaimed job would): no LLM call,
    # no second package, the same progress revision.
    revision = PipelineJournal(database).get(source.source_id).revision
    with database.uow() as uow:
        uow.jobs.enqueue(SUMMARIZE, lane="llm", source_id=source.source_id)
    server.drain()
    assert llm.calls == ["loom.summary"]
    assert packages(database, source.source_id) == 1
    assert PipelineJournal(database).get(source.source_id).revision == revision


def test_a_worker_dying_after_the_llm_before_the_commit_converges(database, tmp_path):
    config, server, llm = rig(database, tmp_path)
    source = send(config, database)
    worker = server.worker
    while not jobs(database, SUMMARIZE):  # repair jobs, then interpret
        worker.run_once()

    class Died(BaseException):
        pass

    # The process dies between the paid call and its commit: nothing of the
    # unit is kept and the job stays running under the dead worker.
    real = worker._execute

    def die(job):
        registration = worker.registrations[job.kind]
        registration.handler(job)
        raise Died()

    worker._execute = die
    with pytest.raises(Died):
        worker.run_once()
    worker._execute = real
    assert packages(database, source.source_id) == 0
    [summarize] = jobs(database, SUMMARIZE)
    assert summarize["state"] == "running"
    # A new worker reclaims the job once the heartbeat is stale and runs it again.
    advance(database, timedelta(minutes=3).total_seconds())
    other = Worker(database, worker_id="second")
    server.services.register(other)
    while other.run_once() is not None:
        pass
    assert packages(database, source.source_id) == 1
    assert llm.calls == ["loom.summary", "loom.summary"]
    assert runtime_row(database, source.source_id)["status"] == "done"


def test_text_interpretation_runs_while_the_llm_lane_is_busy(database, tmp_path):
    """A long LLM job never delays the default lane (lane threads)."""
    import threading

    config, server, llm = rig(database, tmp_path)
    first = send(config, database, "첫째 합성 메모", n=1)
    while not jobs(database, SUMMARIZE):  # repair jobs, then interpret the first
        server.worker.run_once()
    entered, release = threading.Event(), threading.Event()

    def block():
        entered.set()
        assert release.wait(10)

    llm.during = block
    worker = Worker(database, poll_interval=0.05, worker_id="lanes")
    server.services.register(worker)
    runner = threading.Thread(target=worker.run, daemon=True)
    runner.start()
    try:
        assert entered.wait(10)  # the llm lane is inside the summary call
        second = send(config, database, "둘째 합성 메모", n=2)
        for _ in range(200):
            if stages(database, second.source_id).count(("interpret", "done")):
                break
            threading.Event().wait(0.05)
        assert ("interpret", "done") in stages(database, second.source_id)
        assert packages(database, first.source_id) == 0  # still in the call
    finally:
        release.set()
        llm.during = None
        worker.stop()
        runner.join(10)


def test_reconcile_queues_only_sources_neither_final_nor_queued(database, tmp_path):
    config, server, llm = rig(database, tmp_path)
    sources = [send(config, database, f"합성 메모 {n}", n=n) for n in range(4)]
    done, failed, waiting, queued = (s.source_id for s in sources)
    with database.uow() as uow:
        # What the import of an old server leaves: final rows, no jobs.
        uow.conn.execute("DELETE FROM job")
        ledger = RuntimeLedger(uow)
        ledger.record(done, "done")
        ledger.record(failed, "failed", error_class="ValueError")
        ledger.record(waiting, "waiting_llm")
        uow.jobs.enqueue(
            INTERPRET,
            source_id=queued,
            dedupe_key=f"interpret:{queued}",
            run_after=uow.clock() + timedelta(hours=1),
        )
        uow.jobs.enqueue(RECONCILE)
    server.worker.run_once()  # the reconcile (the queued interpret is not due)
    assert sorted(job["source_id"] for job in jobs(database, INTERPRET)) == sorted(
        [waiting, queued]
    )


def test_after_the_import_of_final_sources_reconcile_registers_nothing(
    database, tmp_path
):
    config, server, llm = rig(database, tmp_path)
    sources = [send(config, database, f"합성 메모 {n}", n=n) for n in range(5)]
    with database.uow() as uow:
        uow.conn.execute("DELETE FROM job")
        for index, source in enumerate(sources):
            RuntimeLedger(uow).record(
                source.source_id, "failed" if index == 0 else "done"
            )
    # A worker starts on the imported database: start-up repair and the
    # five-minute schedule both find nothing to do.
    restarted = start(config, database, Plugins(client=llm, policy=open_policy()))
    restarted.tick()
    advance(database, 600)
    restarted.tick()
    assert [job for job in jobs(database) if job["kind"].startswith("source.")] == []
    assert llm.calls == []


def test_a_failed_source_reset_by_sources_retry_is_queued_again(database, tmp_path):
    from weaver.runtime.source_retry import RetryTarget, reset_targets

    config, server, llm = rig(database, tmp_path)
    llm.fail(ValueError("합성 비밀"))
    source = send(config, database)
    server.drain()
    assert runtime_row(database, source.source_id)["status"] == "failed"
    reset_targets(database, [RetryTarget(source.source_id, "ValueError", None)])  # type: ignore[arg-type]
    restarted: Server = start(
        config, database, Plugins(client=llm, policy=open_policy())
    )
    restarted.drain()
    assert runtime_row(database, source.source_id)["status"] == "done"
    assert packages(database, source.source_id) == 1


def test_a_floor_keeps_the_new_progress_item_above_a_discarded_one(database, tmp_path):
    config, server, llm = rig(database, tmp_path)
    source = send(config, database)
    with database.uow() as uow:
        # The Source's item was discarded at revision 7 (sources reprocess, or
        # the import of an older server).
        uow.conn.execute(
            "INSERT INTO pipeline_revision_floor VALUES (%s, %s)",
            (source.source_id, 7),
        )
        uow.conn.execute(
            "DELETE FROM pipeline_item WHERE source_id = %s", (source.source_id,)
        )
    server.drain()
    item = PipelineJournal(database).get(source.source_id)
    assert item.revision >= 8
    assert item.status == "review"


def test_progress_payload_is_the_phone_wire_form(database, tmp_path):
    config, server, llm = rig(database, tmp_path)
    source = send(config, database)
    server.drain()
    with database.connection() as conn:
        [row] = conn.execute(
            "SELECT payload FROM pipeline_item WHERE source_id = %s",
            (source.source_id,),
        ).fetchall()
    payload = json.loads(row["payload"])
    assert payload["history"] == ["spinner", "loom", "user"]


def test_the_first_start_after_a_real_sized_import_drafts_nothing(database, tmp_path):
    """What the import of the server in use leaves: 94 archived Sources, 93
    done and 1 failed, no jobs, stage runs or progress items, and the
    discarded items' revisions kept as floors."""
    config, server, llm = rig(database, tmp_path)
    sources = [send(config, database, f"합성 메모 {n}", n=n) for n in range(94)]
    floor = 40
    with database.uow() as uow:
        for table in ("job", "pipeline_stage_run", "pipeline_item"):
            uow.conn.execute(f"DELETE FROM {table}")
        for index, source in enumerate(sources):
            RuntimeLedger(uow).record(
                source.source_id, "failed" if index == 0 else "done"
            )
            uow.conn.execute(
                "INSERT INTO pipeline_revision_floor VALUES (%s, %s)",
                (source.source_id, floor),
            )
    # The worker's first start (start-up repair), then the first pass of the
    # scheduler, the worker and LegacyTick.
    restarted = start(config, database, Plugins(client=llm, policy=open_policy()))
    restarted.tick()
    assert [job for job in jobs(database) if job["kind"].startswith("source.")] == []
    assert llm.calls == []
    journal = PipelineJournal(database)
    revisions = [journal.get(source.source_id).revision for source in sources]
    assert min(revisions) > floor  # every Source has an item, above its floor
