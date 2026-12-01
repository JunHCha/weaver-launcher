"""A Source job's failure is classified exactly as the old loop classified it.

One row per kind of failure at the summary call: what happens to the job
(state, attempts spent), to the LLM gate (closed, and until when), to the
Source's state (``weaver.tracking.sources``: a final failure keeps the
exception type, a retry or a hold the error's code) and stages, and to the
phone's progress item.
Unsupported input and a Source missing from the archive fail at once;
contract violations fail at the third; the
gate and its causes park the job without spending an attempt; everything
else retries with a growing delay and fails at the twentieth attempt.
"""

from datetime import timedelta

import pytest
from server.tests.work.helpers import (
    TEXT,
    advance,
    gate,
    jobs,
    packages,
    rig,
    send,
    source_row,
    stages,
    until_due,
)

from weaver.llm.errors import (
    AuthenticationError,
    BudgetExceeded,
    InsufficientCredit,
    InvalidJson,
    LlmTimeout,
    MissingOutput,
    RateLimited,
    Refusal,
    SchemaMismatch,
    TransientError,
    UsageLimited,
)
from weaver.runtime.progress import PipelineJournal
from weaver.work.gate import error_code
from weaver.work.sources import MAX_ATTEMPTS, SUMMARIZE, retry_delay

H = 3600
# error, backend -> job state, attempts spent, gate, gate reopens after (s),
# Source state, summarize stage, next run after (s)
TABLE = [
    (
        ValueError("합성 비밀"),
        "anthropic",
        "failed",
        1,
        "open",
        None,
        "failed",
        "failed",
        None,
    ),
    (InvalidJson(), "anthropic", "queued", 1, "open", None, "retry", "failed", 10),
    (SchemaMismatch(), "anthropic", "queued", 1, "open", None, "retry", "failed", 10),
    (
        AuthenticationError(),
        "anthropic",
        "held",
        0,
        "closed",
        60,
        "waiting_llm",
        "held",
        None,
    ),
    (
        BudgetExceeded(),
        "anthropic",
        "held",
        0,
        "closed",
        60,
        "waiting_llm",
        "held",
        None,
    ),
    (
        InsufficientCredit(),
        "anthropic",
        "held",
        0,
        "closed",
        H,
        "waiting_llm",
        "held",
        None,
    ),
    (UsageLimited(), "claude_cli", "held", 0, "closed", H, "waiting_llm", "held", None),
    (
        RateLimited(),
        "claude_cli",
        "held",
        0,
        "closed",
        300,
        "waiting_llm",
        "held",
        None,
    ),
    (RateLimited(), "codex_cli", "held", 0, "closed", 300, "waiting_llm", "held", None),
    (RateLimited(), "anthropic", "queued", 1, "open", None, "retry", "failed", 10),
    (LlmTimeout(), "claude_cli", "queued", 1, "open", None, "retry", "failed", 10),
    (TransientError(), "anthropic", "queued", 1, "open", None, "retry", "failed", 10),
    # A lookup fault in the code (not a missing Source) is retried like the rest.
    (KeyError("합성"), "anthropic", "queued", 1, "open", None, "retry", "failed", 10),
    (
        OSError("합성 비밀"),
        "anthropic",
        "queued",
        1,
        "open",
        None,
        "retry",
        "failed",
        10,
    ),
]


@pytest.mark.parametrize(
    (
        "error",
        "backend",
        "state",
        "spent",
        "gate_state",
        "reopen",
        "status",
        "stage",
        "retry",
    ),
    TABLE,
    ids=[f"{type(row[0]).__name__}-{row[1]}" for row in TABLE],
)
def test_each_failure_kind_has_its_old_outcome(
    database,
    tmp_path,
    caplog,
    error,
    backend,
    state,
    spent,
    gate_state,
    reopen,
    status,
    stage,
    retry,
):
    config, server, llm = rig(database, tmp_path, backend=backend)
    llm.fail(error)
    source = send(config, database)
    now = database.clock()
    server.drain()
    [job] = jobs(database, SUMMARIZE)
    held = "gate" if state == "held" else None
    assert (job["state"], job["hold_reason"], job["attempts"]) == (state, held, spent)
    current = gate(database)
    assert current["state"] == gate_state
    if reopen is not None:
        assert current["reason"] == error.code
        assert current["resume_at"] - now == timedelta(seconds=reopen)
    row = source_row(database, source.source_id)
    assert row["status"] == status
    assert row["error_class"] == (
        type(error).__name__ if status == "failed" else error_code(error)
    )
    assert dict(stages(database, source.source_id))["summarize"] == stage
    if retry is not None:
        assert job["run_after"] - now == timedelta(seconds=retry)
    # The phone keeps seeing the Source as being worked on; no package exists.
    item = PipelineJournal(database).get(source.source_id)
    assert (item.location, item.status) == ("loom", "working")
    assert packages(database, source.source_id) == 0
    assert llm.calls == ["loom.summary"]
    assert "합성 비밀" not in caplog.text and TEXT not in caplog.text


@pytest.mark.parametrize("error", [InvalidJson, SchemaMismatch, MissingOutput, Refusal])
def test_a_contract_violation_fails_at_the_third(database, tmp_path, error):
    config, server, llm = rig(database, tmp_path)
    llm.fail(error(), error(), error())
    source = send(config, database)
    server.drain()
    for _ in range(2):
        until_due(database, SUMMARIZE)
        server.drain()
    [job] = jobs(database, SUMMARIZE)
    assert (job["state"], job["attempts"]) == ("failed", 3)
    assert llm.calls == ["loom.summary"] * 3
    row = source_row(database, source.source_id)
    assert (row["status"], row["error_class"]) == ("failed", error.__name__)


def test_a_contract_violation_between_others_counts_only_violations(database, tmp_path):
    config, server, llm = rig(database, tmp_path)
    llm.fail(InvalidJson(), LlmTimeout(), InvalidJson(), None)
    source = send(config, database)
    server.drain()
    for _ in range(3):
        until_due(database, SUMMARIZE)
        server.drain()
    assert source_row(database, source.source_id)["status"] == "done"
    assert packages(database, source.source_id) == 1


def test_other_errors_retry_with_a_growing_delay_and_fail_at_the_twentieth(
    database, tmp_path
):
    config, server, llm = rig(database, tmp_path)
    llm.fail(*[TransientError() for _ in range(MAX_ATTEMPTS + 2)])
    source = send(config, database)
    server.drain()
    delays = []
    for _ in range(MAX_ATTEMPTS - 1):
        [job] = jobs(database, SUMMARIZE)
        delays.append((job["run_after"] - database.clock()).total_seconds())
        until_due(database, SUMMARIZE)
        server.drain()
    [job] = jobs(database, SUMMARIZE)
    assert (job["state"], job["attempts"]) == ("failed", MAX_ATTEMPTS)
    assert len(llm.calls) == MAX_ATTEMPTS
    assert delays[:4] == [10, 20, 40, 80]
    assert max(delays) == 3600  # capped at an hour
    assert delays == [retry_delay(n) for n in range(1, MAX_ATTEMPTS)]
    assert source_row(database, source.source_id)["status"] == "failed"
    assert dict(stages(database, source.source_id))["summarize"] == "failed"


def test_unsupported_input_fails_at_interpretation_without_any_call(database, tmp_path):
    from server.tests.harness.loop import capture, manifest

    config, server, llm = rig(database, tmp_path)
    body = b"synthetic audio bytes"
    source = capture(
        config,
        database,
        manifest("cap_01ARZ3NDEKTSV4RRFFQ69G5FA9", body, kind="fleece"),
        body,
    )
    server.drain()
    row = source_row(database, source.source_id)
    assert (row["status"], row["error_class"]) == ("failed", "SpinnerError")
    assert dict(stages(database, source.source_id))["interpret"] == "failed"
    assert jobs(database, SUMMARIZE) == [] and llm.calls == []


def test_a_damaged_archive_row_fails_alone(database, tmp_path):
    config, server, llm = rig(database, tmp_path)
    bad = send(config, database, "첫째 합성", n=1)
    good = send(config, database, "둘째 합성", n=2)
    with database.uow() as uow:
        uow.conn.execute(
            "UPDATE archive_source SET source_json = '{broken' WHERE source_id = %s",
            (bad.source_id,),
        )
    server.drain()
    row = source_row(database, bad.source_id)
    assert (row["status"], row["error_class"]) == ("failed", "ValidationError")
    assert source_row(database, good.source_id)["status"] == "done"


def test_a_held_job_never_spends_attempts_while_the_gate_stays_closed(
    database, tmp_path
):
    config, server, llm = rig(database, tmp_path, backend="claude_cli")
    llm.fail(UsageLimited())
    send(config, database)
    server.drain()
    for _ in range(5):
        advance(database, 600)
        server.tick()
    [job] = jobs(database, SUMMARIZE)
    assert (job["state"], job["attempts"]) == ("held", 0)
    assert llm.calls == ["loom.summary"]


def test_a_call_cancelled_by_the_stopping_worker_is_not_a_failure(database, tmp_path):
    from weaver.llm.errors import LlmInterrupted

    config, server, llm = rig(database, tmp_path)
    llm.fail(LlmInterrupted())
    source = send(config, database)
    server.drain()
    [job] = jobs(database, SUMMARIZE)
    assert (job["state"], job["attempts"]) == ("queued", 0)
    # Still running for its job: neither a retry nor a failure.
    assert source_row(database, source.source_id)["status"] == "processing"
    advance(database, 1)
    server.drain()  # the next start picks it up where it was
    assert packages(database, source.source_id) == 1


def test_a_source_missing_from_the_archive_fails_at_once(database, tmp_path):
    from weaver.work.sources import enqueue_interpret

    config, server, llm = rig(database, tmp_path)
    with database.uow() as uow:
        enqueue_interpret(uow, "src_missing", "share_text")
    server.drain()
    row = source_row(database, "src_missing")
    assert (row["status"], row["error_class"], row["attempts"]) == (
        "failed",
        "SourceNotFound",
        1,
    )
    assert llm.calls == []


def test_a_failure_settled_without_its_callback_keeps_its_error_type(
    database, tmp_path
):
    from dataclasses import replace

    from weaver.work.reconcile import RECONCILE

    config, server, llm = rig(database, tmp_path)
    llm.fail(ValueError("합성 비밀"))
    source = send(config, database)
    worker = server.worker
    working = worker.registrations[SUMMARIZE]

    def unavailable(uow, job):
        raise OSError("callback store unavailable")

    worker.registrations[SUMMARIZE] = replace(working, on_exhausted=unavailable)
    server.drain()
    for _ in range(3):
        advance(database, 3600)
        worker.settle_exhaustions()
    [job] = jobs(database, SUMMARIZE)
    assert job["state"] == "failed"
    assert source_row(database, source.source_id)["status"] == "processing"
    worker.registrations[SUMMARIZE] = working
    with database.uow() as uow:
        uow.jobs.enqueue(RECONCILE)
    server.drain()  # the repair records the failure as the callback would have
    row = source_row(database, source.source_id)
    assert (row["status"], row["error_class"]) == ("failed", "ValueError")


@pytest.mark.parametrize("callback", [True, False], ids=["callback", "repair"])
def test_a_last_attempt_that_could_not_mark_its_start_fails_with_its_error_type(
    database, tmp_path, callback
):
    """The retry closed the attempt with its code; the final failure (by the
    callback, or by the repair when the callback failed) names the type, so
    ``sources retry --error-class TransientError`` finds the Source."""
    from dataclasses import replace

    from weaver.work.reconcile import RECONCILE

    config, server, llm = rig(database, tmp_path)
    llm.fail(TransientError(), TransientError())
    source = send(config, database)
    sid = source.source_id
    server.drain()
    row = source_row(database, sid)
    assert (row["status"], row["error_class"]) == ("retry", "transient_error")
    with database.connection() as conn:
        conn.execute("UPDATE job SET max_attempts = 2 WHERE kind = %s", (SUMMARIZE,))
        # The last attempt cannot mark its start (a lost write of its own unit).
        conn.execute(
            "CREATE FUNCTION reject_start() RETURNS trigger LANGUAGE plpgsql AS"
            " $$ BEGIN RAISE EXCEPTION 'test'; END $$"
        )
        conn.execute(
            "CREATE TRIGGER reject_start BEFORE INSERT ON pipeline_stage_run"
            " FOR EACH ROW WHEN (NEW.stage = 'summarize')"
            " EXECUTE FUNCTION reject_start()"
        )
    worker = server.worker
    working = worker.registrations[SUMMARIZE]
    if not callback:

        def unavailable(uow, job):
            raise OSError("callback store unavailable")

        worker.registrations[SUMMARIZE] = replace(working, on_exhausted=unavailable)
    until_due(database, SUMMARIZE)
    server.drain()
    if not callback:
        for _ in range(3):
            advance(database, 3600)
            worker.settle_exhaustions()
        # Final already, but through the retry's row and code.
        row = source_row(database, sid)
        assert (row["status"], row["error_class"]) == ("failed", "transient_error")
        worker.registrations[SUMMARIZE] = working
        with database.uow() as uow:
            uow.jobs.enqueue(RECONCILE)
        server.drain()
    [job] = jobs(database, SUMMARIZE)
    assert (job["state"], job["attempts"]) == ("failed", 2)
    row = source_row(database, sid)
    assert (row["status"], row["error_class"]) == ("failed", "TransientError")
    with database.connection() as conn:
        [summarize] = conn.execute(
            "SELECT attempt, state FROM pipeline_stage_run"
            " WHERE source_id = %s AND stage = 'summarize'",
            (sid,),
        ).fetchall()
    assert (summarize["attempt"], summarize["state"]) == (1, "failed")
    assert len(llm.calls) == 2
