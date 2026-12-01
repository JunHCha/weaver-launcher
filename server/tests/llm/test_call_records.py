"""Every LLM call leaves its own record, made before the call and kept whatever happens.

The record is committed in the ledger's own transaction before anything is
sent, and its outcome after: a business transaction that rolls back keeps the
record, and a call whose record cannot be written is never made. Opening that
record while the same thread holds a business transaction is refused (the
thread would hold the transaction while waiting on the model). The daily
cap's last slot goes to one caller only. Each record names the Source and
pipeline stage it was made for, and the version of the code prompt template it
sent: a prompt's per-call fragment (the dictionary rules) does not change the
version, editing the template does. Prompt bodies are never stored. A dry run
leaves no row behind.
"""

import json
import threading
from pathlib import Path

import psycopg
import pytest

from weaver.config import LlmConfig
from weaver.db.database import NestedUnitOfWork, allow_nested_uow
from weaver.llm import ClaudeCliClient, UsageLimited, create_client
from weaver.llm.cli import RunResult
from weaver.llm.ledger import Ledger
from weaver.llm.prompts import REGISTRY, SLOT, identify
from weaver.loom import summary_review
from weaver.loom.summary_review import approve_prompt
from weaver.tracking.llm import LlmCalls, PromptVersions, call_context

pytestmark = pytest.mark.usefixtures("transport_policy")

OK = RunResult(0, json.dumps({"type": "result", "result": "ok"}).encode(), b"")


class Runner:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, argv, *, stdin, env, cwd, timeout):  # type: ignore[no-untyped-def]
        self.calls += 1
        return OK


@pytest.fixture
def claude(tmp_path: Path) -> Path:
    path = tmp_path / "bin" / "claude"
    path.parent.mkdir()
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def client(database, tmp_path, claude, runner, cap=30) -> ClaudeCliClient:
    config = LlmConfig("claude_cli", claude_path=claude, max_cli_calls_per_day=cap)
    return ClaudeCliClient(
        config, Ledger(database), state_root=tmp_path, runner=runner, environ={}
    )


def calls(database):
    with database.connection() as conn:
        return LlmCalls(conn).all()


def test_a_rolled_back_business_transaction_keeps_the_call_record(
    database, tmp_path, claude
):
    runner = Runner()
    llm = client(database, tmp_path, claude, runner)

    with allow_nested_uow(), pytest.raises(RuntimeError), database.uow():
        assert llm.generate_text("loom.summary", "s", "u") == "ok"
        raise RuntimeError("the business work fails after the call")

    assert runner.calls == 1
    assert [call.outcome for call in calls(database)] == ["succeeded"]


def test_a_call_inside_a_business_transaction_is_refused_before_sending(
    database, tmp_path, claude
):
    runner = Runner()
    llm = client(database, tmp_path, claude, runner)

    with pytest.raises(NestedUnitOfWork), database.uow():
        llm.generate_text("loom.summary", "s", "u")

    assert runner.calls == 0
    assert calls(database) == []


def test_no_call_is_made_when_its_record_cannot_be_written(
    database, tmp_path, claude, monkeypatch
):
    runner = Runner()
    llm = client(database, tmp_path, claude, runner)

    def unavailable(self, call):
        raise psycopg.OperationalError("database unavailable")

    monkeypatch.setattr(LlmCalls, "start", unavailable)

    with pytest.raises(psycopg.OperationalError):
        llm.generate_text("loom.summary", "s", "u")
    assert runner.calls == 0


def test_two_callers_racing_for_the_last_daily_slot_get_one_call(
    database, tmp_path, claude
):
    runner = Runner()
    start = threading.Barrier(2)
    results: list[str] = []

    def call() -> None:
        llm = client(database, tmp_path, claude, runner, cap=1)
        start.wait()
        try:
            results.append(llm.generate_text("loom.summary", "s", "u"))
        except UsageLimited:
            results.append("refused")

    threads = [threading.Thread(target=call) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(results) == ["ok", "refused"]
    assert runner.calls == 1
    assert sorted(call.outcome for call in calls(database)) == [
        "succeeded",
        "usage_limited",
    ]


def test_a_call_names_its_source_and_stage(database, tmp_path, claude):
    llm = client(database, tmp_path, claude, Runner())

    with call_context(source_id="src_1", stage="summarize"):
        llm.generate_text("loom.summary", "s", "u")
    llm.generate_text("loom.summary", "s", "u")

    first, second = calls(database)
    assert (first.source_id, first.stage, first.job_id) == ("src_1", "summarize", None)
    assert (second.source_id, second.stage, second.job_id) == (None, None, None)


def test_an_inner_scope_keeps_the_outer_source(database, tmp_path, claude):
    llm = client(database, tmp_path, claude, Runner())

    with call_context(source_id="src_1"), call_context(stage="interpret"):
        llm.generate_text("spinner.revise", "s", "u")

    [call] = calls(database)
    assert (call.source_id, call.stage) == ("src_1", "interpret")


def test_the_same_template_is_one_prompt_version_whatever_the_dictionary(
    database, tmp_path, claude
):
    llm = client(database, tmp_path, claude, Runner())

    llm.generate_text("loom.approve", approve_prompt("approve", "- ACME"), "u")
    llm.generate_text("loom.approve", approve_prompt("approve", "- 다른 회사"), "u")
    llm.generate_text("loom.approve", approve_prompt("edit", "- ACME"), "u")

    approve, again, edit = calls(database)
    assert approve.prompt_id == again.prompt_id == "loom.approve"
    assert approve.prompt_version == again.prompt_version
    assert edit.prompt_id == "loom.approve.edit"
    with database.connection() as conn:
        versions = PromptVersions(conn, database.clock).all()
    assert [(v.prompt_id, v.path) for v in versions] == [
        ("loom.approve", "server/src/weaver/loom/summary_review.py"),
        ("loom.approve.edit", "server/src/weaver/loom/summary_review.py"),
    ]
    assert "dictionary_tag_rules (in the system prompt)" in versions[0].inputs


def test_editing_a_template_makes_a_new_prompt_version(
    database, tmp_path, claude, monkeypatch
):
    llm = client(database, tmp_path, claude, Runner())
    llm.generate_text("loom.approve", approve_prompt("approve", "- ACME"), "u")

    monkeypatch.setattr(summary_review, "FACT_RULES", "사실만 추출한다(개정).")
    llm.generate_text("loom.approve", approve_prompt("approve", "- ACME"), "u")

    before, after = calls(database)
    assert before.prompt_id == after.prompt_id == "loom.approve"
    assert before.prompt_version != after.prompt_version


def test_a_prompt_body_is_never_stored(database, tmp_path, claude):
    llm = client(database, tmp_path, claude, Runner())

    llm.generate_text(
        "loom.approve", approve_prompt("approve", "- SECRET-NAME"), "SECRET-INPUT"
    )
    llm.generate_text("unlisted.task", "SECRET-SYSTEM", "SECRET-INPUT")

    with database.connection() as conn:
        stored = " ".join(
            row["text"]
            for table in ("llm_call", "prompt_version")
            for row in conn.execute(
                f"SELECT row_to_json(t)::text AS text FROM {table} t"
            ).fetchall()
        )
    assert "SECRET" not in stored
    assert "사실만" not in stored


def test_an_unlisted_purpose_is_versioned_by_the_body_it_sent(
    database, tmp_path, claude
):
    llm = client(database, tmp_path, claude, Runner())

    llm.generate_text("unlisted.task", "first body", "u")
    llm.generate_text("unlisted.task", "second body", "u")

    first, second = calls(database)
    assert first.prompt_id == second.prompt_id == "unlisted.task"
    assert first.prompt_version != second.prompt_version


@pytest.mark.parametrize("spec", REGISTRY, ids=lambda spec: spec.prompt_id)
def test_every_declared_template_identifies_itself(spec):
    filled = spec.template().replace(SLOT, "per-call fragment")

    found = identify(spec.purpose, filled)

    assert (found.prompt_id, found.path) == (spec.prompt_id, spec.path)
    assert Path(__file__).parents[3].joinpath(spec.path).is_file()


def test_a_dry_run_leaves_no_call_or_prompt_version(database, tmp_path, claude):
    llm = create_client(
        LlmConfig("claude_cli", claude_path=claude),
        state_root=tmp_path,
        database=database,
        dry_run=True,
    )
    assert isinstance(llm, ClaudeCliClient)
    llm.runner = Runner()
    llm.environ = {}

    assert llm.generate_text("loom.summary", "s", "u") == "ok"
    assert [r["status"] for r in llm.ledger.records()] == ["succeeded"]

    assert calls(database) == []
    with database.connection() as conn:
        assert PromptVersions(conn, database.clock).all() == []
