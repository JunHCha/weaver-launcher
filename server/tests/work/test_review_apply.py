"""An approval is written once and completely by the worker's ``review.apply``.

The phone's Verdict is recorded at once; the worker extracts the approval with
the model outside any transaction, then writes in one Unit of Work the new
dictionary entry, the Fabric Thread, the review (``APPLIED``), the phone's
operation (``applied``), the stages, the progress item and the jobs that
follow (``wiki.compile``, ``action.derive``, ``alert.detect``). A failure at
any of those writes leaves none of them, and the next attempt writes all of
them once; a process that dies after the model answered calls it again and
still writes one Thread. The summary file is written only after the commit:
a rolled-back attempt leaves none, and one lost after the commit is written
again. Approvals and phone or web tag edits take their store locks in one
order, so they wait for each other instead of deadlocking. The gate holds an
approval without a call, the policy holds it until the backlog is resumed,
and the last failed attempt stops it visibly. Real PostgreSQL stores, a
scripted model at the provider boundary.
"""

import threading
from pathlib import Path

import pytest
from server.tests.harness.loop import (
    decide,
    device,
    open_packages,
    operation_state,
    start,
)
from server.tests.work.helpers import (
    ClosedOriginPolicy,
    advance,
    jobs,
    rig,
    send,
    stages,
)

from weaver.config import ConfigError, CourierSettings
from weaver.context import ContextDictionary
from weaver.fabric import FabricStore, ThreadQuery
from weaver.llm.ledger import Ledger
from weaver.loom.summary_state import SummaryJournal
from weaver.runtime.progress import PipelineJournal
from weaver.work.assemble import Plugins
from weaver.work.followups import ACTION_DERIVE, ALERT_DETECT, WIKI_COMPILE
from weaver.work.reviews import APPLY

FOLLOWUPS = (WIKI_COMPILE, ACTION_DERIVE, ALERT_DETECT)


def reviewed(database, tmp_path, **options):
    """One captured Source whose review waits for the person."""
    config, server, llm = rig(database, tmp_path, **options)
    source = send(config, database)
    server.drain()
    [package] = open_packages(config, database)
    return config, server, llm, source, package


def threads(database, source_id):
    return [
        t
        for t in FabricStore(database).entries(ThreadQuery(include_executions=True))
        if t.source_id == source_id
    ]


def summary_files(config) -> list[Path]:
    return sorted((config.archive_root / "summaries").glob("*/*.json"))


def item_status(database, source_id):
    return PipelineJournal(database).get(source_id).status


def events(database, topic):
    with database.connection() as conn:
        return conn.execute(
            "SELECT count(*) AS n FROM outbox_event WHERE topic = %s", (topic,)
        ).fetchone()["n"]


def followups(database, op):
    """Kinds of the follow-up jobs registered after the approval's job."""
    with database.connection() as conn:
        rows = conn.execute(
            "SELECT DISTINCT kind FROM job WHERE kind = ANY(%s)"
            " AND id > (SELECT max(id) FROM job WHERE kind = %s)",
            (list(FOLLOWUPS), APPLY),
        ).fetchall()
    return {row["kind"] for row in rows}


def approvals(llm):
    return llm.calls.count("loom.approve")


def assert_nothing_applied(config, database, source, package, op):
    assert (
        ContextDictionary(database, archive=None).snapshot().resolve("합성상사") is None
    )
    assert threads(database, source.source_id) == []
    assert SummaryJournal(database).review(package.package_id, 1).stage == "RECEIVED"
    assert operation_state(database, op) == "queued"
    assert followups(database, op) == set()
    assert ("approve", "waiting") in stages(database, source.source_id)
    assert item_status(database, source.source_id) == "applying"
    assert events(database, "review.applied") == 0
    assert summary_files(config) == []


def assert_applied_once(config, database, source, package, op):
    assert ContextDictionary(database, archive=None).snapshot().resolve("합성상사")
    [thread] = threads(database, source.source_id)
    assert thread.tags == ["업무 운영", "합성상사"]
    assert SummaryJournal(database).review(package.package_id, 1).stage == "APPLIED"
    assert operation_state(database, op) == "applied"
    assert followups(database, op) == set(FOLLOWUPS)
    assert ("approve", "done") in stages(database, source.source_id)
    assert ("fabric", "done") in stages(database, source.source_id)
    assert item_status(database, source.source_id) == "done"
    assert events(database, "review.applied") == 1
    assert len(summary_files(config)) == 1


def test_an_approval_writes_everything_in_one_unit(database, tmp_path):
    config, server, llm, source, package = reviewed(database, tmp_path)
    op = decide(config, database, package)
    assert approvals(llm) == 0  # recorded, not applied yet
    server.drain()
    assert_applied_once(config, database, source, package, op)
    assert approvals(llm) == 1
    assert open_packages(config, database) == []


WRITES = [
    ("weaver.context.ContextDictionary", "add_entry"),
    ("weaver.fabric.store.FabricStore", "append"),
    ("weaver.loom.summary_state.SummaryJournal", "record_applied"),
    ("weaver.mobile.store.MobileStore", "update_operation"),
    ("weaver.tracking.stages.StageRuns", "done"),
    ("weaver.work.reviews", "enqueue_alerts"),
    ("weaver.work.reviews", "fabric_changed"),
    ("weaver.db.database.UnitOfWork", "publish"),
]


@pytest.mark.parametrize(("owner", "name"), WRITES)
def test_a_failed_write_leaves_nothing_and_the_retry_writes_everything_once(
    database, tmp_path, monkeypatch, owner, name
):
    config, server, llm, source, package = reviewed(database, tmp_path)
    op = decide(config, database, package)

    def fail(*args, **kwargs):
        raise RuntimeError("injected write failure")

    with monkeypatch.context() as patch:
        patch.setattr(f"{owner}.{name}", fail)
        server.drain()
    assert_nothing_applied(config, database, source, package, op)
    advance(database, 3600)  # past the retry's backoff
    server.drain()
    assert_applied_once(config, database, source, package, op)
    assert approvals(llm) == 2  # the model is asked again; nothing was kept


def test_a_crash_after_the_model_answered_converges_on_one_thread(
    database, tmp_path, monkeypatch
):
    config, server, llm, source, package = reviewed(database, tmp_path)
    op = decide(config, database, package)

    def crash(*args, **kwargs):
        raise SystemExit("synthetic process crash before the commit")

    with monkeypatch.context() as patch:
        patch.setattr("weaver.loom.summary_state.SummaryJournal.record_applied", crash)
        server.drain()
    assert_nothing_applied(config, database, source, package, op)
    restarted = start(config, database, Plugins(client=llm, policy=llm_policy(server)))
    advance(database, 3600)
    restarted.drain()
    assert_applied_once(config, database, source, package, op)
    assert approvals(llm) == 2


def llm_policy(server):
    return server.services.llm.policy


def test_a_summary_file_lost_after_the_commit_is_written_again(
    database, tmp_path, monkeypatch
):
    config, server, llm, source, package = reviewed(database, tmp_path)
    decide(config, database, package)

    def lost(*args, **kwargs):
        raise OSError("synthetic crash before the file")

    with monkeypatch.context() as patch:
        patch.setattr("weaver.loom.summary_review.write_summary", lost)
        server.worker.run_once(APPLY_LANE)
    assert SummaryJournal(database).review(package.package_id, 1).stage == "APPLIED"
    assert summary_files(config) == []
    server.drain()  # the wiki.compile the approval registered repairs it
    [path] = summary_files(config)
    assert "합성 승인 요약" in path.read_text()


APPLY_LANE = "llm"


def test_the_worker_start_writes_missing_summary_files(database, tmp_path, monkeypatch):
    config, server, llm, source, package = reviewed(database, tmp_path)
    decide(config, database, package)
    with monkeypatch.context() as patch:
        patch.setattr(
            "weaver.loom.summary_review.write_summary",
            lambda *args: (_ for _ in ()).throw(OSError("lost")),
        )
        server.worker.run_once(APPLY_LANE)
    assert summary_files(config) == []
    start(config, database, Plugins(client=llm, policy=llm_policy(server)))
    assert len(summary_files(config)) == 1


def test_a_swallowed_progress_write_is_repaired_by_the_reconcile(
    database, tmp_path, monkeypatch
):
    from weaver.work.reconcile import RECONCILE

    config, server, llm, source, package = reviewed(database, tmp_path)
    op = decide(config, database, package)
    with monkeypatch.context() as patch:
        patch.setattr(
            "weaver.runtime.progress.PipelineJournal.update",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("lost")),
        )
        server.drain()
    assert operation_state(database, op) == "applied"
    assert item_status(database, source.source_id) == "applying"
    with database.uow() as uow:
        uow.jobs.enqueue(RECONCILE)
    server.drain()
    assert item_status(database, source.source_id) == "done"


@pytest.mark.parametrize("editor", ["web", "phone"])
def test_an_approval_and_a_tag_edit_wait_for_each_other_without_deadlock(
    database, tmp_path, monkeypatch, editor
):
    config, server, llm, source, package = reviewed(database, tmp_path)
    decide(config, database, package)
    server.drain()
    [target] = threads(database, source.source_id)
    other = send(config, database, "둘째 합성 메모", n=2)
    server.drain()
    [second] = [p for p in open_packages(config, database)]
    decide(config, database, second)
    inside, release = threading.Event(), threading.Event()
    record = SummaryJournal.record_applied

    def held(self, *args, **kwargs):
        inside.set()
        assert release.wait(30)
        return record(self, *args, **kwargs)

    monkeypatch.setattr(SummaryJournal, "record_applied", held)
    errors: list[BaseException] = []

    def run(function):
        def target_function():
            try:
                function()
            except BaseException as error:  # pragma: no cover - reported below
                errors.append(error)

        thread = threading.Thread(target=target_function, daemon=True)
        thread.start()
        return thread

    approval = run(server.drain)
    assert inside.wait(30)  # the approval holds its store locks
    edit = run(lambda: tag_edit(database, editor, target.thread_id))
    edit.join(0.5)
    assert edit.is_alive()  # waits for the approval's locks
    release.set()
    approval.join(30)
    edit.join(30)
    assert not approval.is_alive() and not edit.is_alive() and errors == []
    assert len(threads(database, other.source_id)) == 1  # the approval
    assert len(threads(database, source.source_id)) == 2  # the Thread, its edit


def tag_edit(database, editor, thread_id):
    from weaver.mobile.edits import EditService, MobileTagEdit
    from weaver.web.editing import BatchTagEdit, apply_tags

    if editor == "web":
        with database.uow() as uow:
            uow.lock_stores("context", "fabric")
            apply_tags(
                uow,
                [thread_id],
                BatchTagEdit(thread_ids=[thread_id], remove=["합성상사"]),
                archive=None,
            )
        return
    EditService(database, archive=False).tags(
        device(database, "edit").device_id,
        MobileTagEdit(
            client_id="edit_000000000001", thread_ids=[thread_id], remove=["합성상사"]
        ),
    )


def test_a_policy_hold_waits_for_the_backlog_resume_not_the_gate(database, tmp_path):
    policy = ClosedOriginPolicy(database)
    config, server, llm, source, package = reviewed(database, tmp_path, policy=policy)
    op = decide(config, database, package)
    policy.closed = True  # e.g. the Space was excluded before the approval ran
    server.drain()
    [job] = jobs(database, APPLY)
    assert (job["state"], job["hold_reason"], job["attempts"]) == ("held", "policy", 0)
    assert operation_state(database, op) == "queued" and approvals(llm) == 0
    with database.uow() as uow:
        assert uow.jobs.resume_held("gate") == 0  # a reopened gate releases nothing
    policy.closed = False
    ledger = Ledger(database)
    ledger.policy_resume(ledger.policy_backlog())
    with database.uow() as uow:
        assert uow.jobs.resume_held("policy", source_ids=[source.source_id]) == 1
    server.drain()
    assert operation_state(database, op) == "applied"


def test_a_stopped_approval_stops_calling_the_model(database, tmp_path):
    config, server, llm, source, package = reviewed(database, tmp_path)
    op = decide(config, database, package)
    llm.fail(*[RuntimeError("synthetic provider failure")] * 20)
    for _ in range(10):
        server.drain()
        advance(database, 3600)
    assert operation_state(database, op) == "failed"
    assert approvals(llm) == config.courier_settings.max_attempts
    assert ("approve", "failed") in stages(database, source.source_id)
    assert item_status(database, source.source_id) == "apply_stopped"


def test_the_jobs_retry_command_applies_a_stopped_approval(database, tmp_path):
    from typer.testing import CliRunner

    from weaver.app import cli

    config, server, llm, source, package = reviewed(database, tmp_path)
    op = decide(config, database, package)
    llm.fail(*[RuntimeError("synthetic provider failure")] * 5)
    for _ in range(6):
        server.drain()
        advance(database, 3600)
    assert operation_state(database, op) == "failed"
    [job] = jobs(database, APPLY)
    result = CliRunner().invoke(
        cli,
        ["jobs", "retry", str(job["id"]), "--config", str(config.config_file)],
        env={"WEAVER_DATABASE_URL": database.url},
    )
    assert result.exit_code == 0, result.output
    assert operation_state(database, op) == "queued"
    again = CliRunner().invoke(
        cli,
        ["jobs", "retry", str(job["id"]), "--config", str(config.config_file)],
        env={"WEAVER_DATABASE_URL": database.url},
    )
    assert again.exit_code == 2 and "only a failed job" in again.output
    advance(database, 7 * 86400)  # the command stamped it with the real clock
    server.drain()
    assert_applied_once(config, database, source, package, op)


def test_a_verdict_an_older_server_only_journaled_is_applied_after_the_switch(
    database, tmp_path
):
    from weaver.mobile.store import MobileStore
    from weaver.schema import Verdict

    config, server, llm, source, package = reviewed(database, tmp_path)
    verdict = Verdict(
        schema_version=2,
        package_id=package.package_id,
        revision=1,
        action="approve",
        answers=[],
        edited_body=None,
        feedback=None,
    )
    # What an older `weaver run` left: the operation and its payload, nothing else.
    operation, _ = MobileStore(database).enqueue(
        "verdict",
        device(database, "review").device_id,
        f"{package.package_id}:1",
        "digest",
        package.package_id,
        1,
        verdict.model_dump_json(),
    )
    restarted = start(config, database, Plugins(client=llm, policy=llm_policy(server)))
    restarted.drain()
    assert_applied_once(config, database, source, package, operation.operation_id)


def test_a_restart_does_not_record_a_waiting_approval_again(database, tmp_path):
    config, server, llm, source, package = reviewed(database, tmp_path)
    with database.uow() as uow:
        from weaver.tracking.llm import LlmGate

        LlmGate(uow.conn, uow.clock).close("usage_limited")
    op = decide(config, database, package)
    before = (
        stage_rows(database, source.source_id),
        events(database, "review.decided"),
    )
    start(config, database, Plugins(client=llm, policy=llm_policy(server)))
    after = (stage_rows(database, source.source_id), events(database, "review.decided"))
    assert after == before and len(jobs(database, APPLY)) == 1
    assert operation_state(database, op) == "queued"


def stage_rows(database, source_id):
    with database.connection() as conn:
        return conn.execute(
            "SELECT count(*) AS n FROM pipeline_stage_run WHERE source_id = %s",
            (source_id,),
        ).fetchone()["n"]


@pytest.mark.parametrize(
    "values",
    [
        {"max_attempts": 0},
        {"max_attempts": True},
        {"backoff_seconds": 0},
        {"backoff_seconds": float("nan")},
        {"max_backoff_seconds": -1},
        {"backoff_seconds": 100, "max_backoff_seconds": 10},
    ],
)
def test_retry_settings_reject_invalid_values(values):
    with pytest.raises(ConfigError, match="courier"):
        CourierSettings(**values)
