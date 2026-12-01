"""Verdict application: once per revision, bounded retries, a closed gate waits.

A phone's journaled Verdict is applied through the decision journal, so a
revision already applied there is never applied again, even after a crash
between the domain commit and the operation update. A failing application is
retried with capped exponential backoff and then stops visibly; a new verdict
or a restart tries again. A policy-closed LLM gate holds the verdict without
spending retries. Real review/Fabric/Action journals, synthetic LLM, private
test directories.
"""

import logging

import pytest

from weaver.action import ActionJob
from weaver.config import ConfigError, CourierSettings
from weaver.context import ContextDictionary
from weaver.fabric import ThreadQuery
from weaver.loom.summary_review import SummaryReview
from weaver.mobile.applier import MobileApplier
from weaver.mobile.verdicts import VerdictIngest, VerdictNotApplied
from weaver.runtime.summary import ReviewAdapter, SummaryLookup
from weaver.schema import Verdict

from .helpers import NOW, Harness, verdict
from .test_reviews import operation, submit

PKG = "pkg_a"
KEY = "op_1"


class ScheduleLlm:
    def __init__(self):
        self.calls = 0

    def generate_json(self, task, system, user, schema):
        assert task == "loom.approve"
        self.calls += 1
        return schema.model_validate(
            {
                "body": "합성 회의 일정",
                "new_entries": [{"name": "업무 운영", "kind": "area", "aliases": []}],
                "corrections": [],
                "threads": [
                    {
                        "kind": "일정",
                        "content": "합성 회의",
                        "occurred_at": NOW.isoformat(),
                        "tags": ["업무 운영"],
                        "field": "schedule",
                        "value": {
                            "start": "2026-12-01T10:00:00+09:00",
                            "end": None,
                            "timezone": "Asia/Seoul",
                        },
                        "direction": None,
                        "resolves": None,
                        "retracts": None,
                    }
                ],
            },
        )

    def generate_text(self, *args):
        raise AssertionError("unexpected text generation")


def wire_domain(h, llm):
    review = SummaryReview(
        llm,
        ContextDictionary(h.database, archive=None),
        h.fabric,
        h.config.archive_root / "summaries",
        database=h.database,
        state_root=h.config.state_root,
    )
    adapter = ReviewAdapter(
        review, SummaryLookup(h.config.archive_root / "summaries", h.archive)
    )
    applier = MobileApplier(h.store, VerdictIngest(adapter, adapter), h.actions)
    return adapter, applier


@pytest.mark.parametrize("crash_at", ["operation_update", "decision_commit"])
def test_crash_replay_keeps_one_real_thread_and_action(
    databases, tmp_path, monkeypatch, crash_at
):
    h = Harness(databases, tmp_path)
    headers = h.pair()
    h.add_package()
    queued = submit(h, headers)
    assert queued.status_code == 202
    llm = ScheduleLlm()
    adapter, applier = wire_domain(h, llm)
    job = ActionJob(h.fabric, h.outbox)
    job.run()  # initialize the outbox before the approval

    def crash(*args, **kwargs):
        raise SystemExit("synthetic process crash")

    with monkeypatch.context() as patch:
        if crash_at == "operation_update":
            patch.setattr(h.store, "update_operation", crash)
        else:
            append = h.fabric.append

            def append_then_crash(threads):
                append(threads)
                raise SystemExit("synthetic crash after Fabric commit")

            patch.setattr(h.fabric, "append", append_then_crash)
        with pytest.raises(SystemExit):
            applier.run()

    assert adapter.is_applied(PKG, 1) == (crash_at == "operation_update")
    assert operation(h, headers, queued)["state"] == "queued"
    before = h.fabric.entries(ThreadQuery(include_executions=True))
    assert len(before) == 1
    job.run()
    (action,) = h.outbox.all()

    # A new service/adapter reads the durable decision journal after restart.
    adapter, applier = wire_domain(h, llm)
    applier.recover()
    applier.run()
    job.run()
    assert operation(h, headers, queued)["state"] == "applied"
    assert adapter.is_applied(PKG, 1)
    assert h.fabric.entries(ThreadQuery(include_executions=True)) == before
    assert h.outbox.all() == [action]
    assert llm.calls == 1
    assert len(list((h.config.archive_root / "summaries").glob("*/*.json"))) == 1


# ---- retry policy over the decision journal ---------------------------------------


class Revisions:
    def __init__(self):
        self.latest = {PKG: 1}

    def latest_rev(self, package_id):
        return self.latest.get(package_id)


class Decisions:
    """Decision journal double; ``failures`` applications raise first."""

    def __init__(self):
        self.applied = set()
        self.calls = []
        self.failures = 0
        self.confirm = True

    def is_applied(self, package_id, rev):
        return (package_id, rev) in self.applied

    def apply(self, verdict):
        self.calls.append((verdict.package_id, verdict.revision, verdict.action))
        if self.failures:
            self.failures -= 1
            raise RuntimeError("apply failed")
        if self.confirm:
            self.applied.add((verdict.package_id, verdict.revision))


def model(revision=1, action="approve"):
    return Verdict.model_validate(verdict(PKG, revision, action=action))


def rig(*, attempts=3):
    revisions, decisions, clock = Revisions(), Decisions(), [0.0]
    ingest = VerdictIngest(
        revisions,
        decisions,
        retry=CourierSettings(attempts, 10, 15),
        clock=lambda: clock[0],
    )
    return ingest, revisions, decisions, clock


def code(ingest, value=None, key=KEY):
    with pytest.raises(VerdictNotApplied) as caught:
        ingest.apply(key, value or model())
    return caught.value.code


def test_backoff_is_capped_and_retries_stop_after_the_limit(caplog):
    ingest, _, decisions, clock = rig()
    decisions.failures = 10000
    with caplog.at_level(logging.WARNING):
        assert code(ingest) == "apply_failed"
        clock[0] = 9
        assert code(ingest) == "apply_backoff"
        assert len(decisions.calls) == 1
        clock[0] = 10
        assert code(ingest) == "apply_failed"
        clock[0] = 24
        assert code(ingest) == "apply_backoff"
        clock[0] = 25  # the second delay is capped at 15, rather than 20
        assert code(ingest) == "apply_stopped"
        for _ in range(1000):
            clock[0] += 3600
            assert code(ingest) == "apply_stopped"
    assert len(decisions.calls) == 3  # each apply could create one LLM ledger failure
    assert caplog.text.count("verdict apply retries stopped:") == 1


def test_a_changed_error_restarts_the_consecutive_count():
    ingest, _, decisions, clock = rig(attempts=2)
    messages = iter(["first", "second", "second"])

    def fail(verdict):
        decisions.calls.append(verdict)
        raise RuntimeError(next(messages))

    decisions.apply = fail
    code(ingest)
    clock[0] = 10
    code(ingest)  # same exception class, different error; count restarts
    clock[0] = 20
    code(ingest)
    clock[0] = 100
    assert code(ingest) == "apply_stopped"
    assert len(decisions.calls) == 3


@pytest.mark.parametrize("new_revision", [False, True])
def test_a_new_verdict_is_tried_after_a_stop(new_revision):
    ingest, revisions, decisions, _ = rig(attempts=1)
    decisions.failures = 1
    assert code(ingest) == "apply_stopped"
    revision = 2 if new_revision else 1
    revisions.latest[PKG] = revision
    assert ingest.apply(KEY, model(revision, action="reject")) == "applied"
    assert (PKG, revision) in decisions.applied


def test_a_restart_tries_stopped_verdicts_again():
    ingest, _, decisions, clock = rig(attempts=1)
    decisions.failures = 1
    assert code(ingest) == "apply_stopped"
    clock[0] = 10000
    assert code(ingest) == "apply_stopped"
    ingest.forget_failures()  # what MobileApplier.recover does on start
    assert ingest.apply(KEY, model()) == "applied"
    assert len(decisions.calls) == 2


def test_an_unconfirmed_application_is_also_bounded():
    ingest, _, decisions, clock = rig(attempts=1)
    decisions.confirm = False
    assert code(ingest) == "apply_stopped"
    clock[0] = 10000
    assert code(ingest) == "apply_stopped"
    assert len(decisions.calls) == 1


def test_an_applied_revision_is_never_applied_again():
    ingest, _, decisions, _ = rig()
    assert ingest.apply(KEY, model()) == "applied"
    assert ingest.apply("op_2", model()) == "already"
    assert len(decisions.calls) == 1


def test_stale_and_unknown_revisions_are_refused_without_applying():
    ingest, revisions, decisions, _ = rig()
    revisions.latest[PKG] = 2
    assert code(ingest, model(1)) == "stale_rev"
    assert code(ingest, model(3)) == "unknown_rev"
    del revisions.latest[PKG]
    assert code(ingest) == "unknown_package"
    assert decisions.calls == []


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


def test_cli_failure_ledger_does_not_grow_after_stop(
    database, tmp_path, transport_policy
):
    from weaver.config import LlmConfig
    from weaver.llm.cli import ClaudeCliClient, RunResult
    from weaver.llm.ledger import Ledger
    from weaver.loom.summary_review import ApprovedResponse

    binary = tmp_path / "fake-claude"
    binary.write_text("#!/bin/sh\nexit 1\n")
    binary.chmod(0o700)
    ledger = Ledger(database)
    runner_calls = []

    def runner(*args, **kwargs):
        runner_calls.append(args)
        return RunResult(1, b"", b"synthetic failure")

    client = ClaudeCliClient(
        LlmConfig("claude_cli", claude_path=binary),
        ledger,
        state_root=tmp_path,
        runner=runner,
        environ={},
    )
    ingest, _, decisions, clock = rig()

    def apply(verdict):
        client.generate_json(
            "loom.approve", "synthetic system", "synthetic input", ApprovedResponse
        )

    decisions.apply = apply
    for _ in range(100):
        code(ingest)
        clock[0] += 1000
    assert len(runner_calls) == 3  # real schema transform reached the injected runner
    assert len(ledger.records()) == 3
    assert {record["status"] for record in ledger.records()} == {"backend_error"}


def test_apply_validation_logs_a_safe_reason(caplog):
    from pydantic import BaseModel

    class Model(BaseModel):
        direction: str

    ingest, _, decisions, _ = rig()

    def apply(verdict):
        Model.model_validate({"direction": {"synthetic-private-source": "secret"}})

    decisions.apply = apply
    with caplog.at_level(logging.WARNING):
        code(ingest)
    assert "ValidationError reason=" in caplog.text
    assert '"loc": ["direction"]' in caplog.text
    assert "Input should be a string" in caplog.text
    assert "synthetic-private-source" not in caplog.text
    assert "secret" not in caplog.text


def test_policy_block_waits_without_spending_retries_and_resumes(database):
    """A closed gate holds an approval; it neither counts nor freezes it."""
    from weaver.llm.ledger import Ledger
    from weaver.llm.policy import (
        LedgerBacklog,
        LlmPolicy,
        PolicyClient,
        provenance_scope,
    )

    origins = {"src_closed": ("webex", "private-space")}

    class Resolver:
        def resolve(self, source_id):
            return origins.get(source_id)

    class Inner:
        def generate_text(self, task, system, user):
            return "ok"

    ledger = Ledger(database)
    policy = LlmPolicy(
        Resolver(),
        excluded_space_ids=frozenset({"private-space"}),
        backlog=LedgerBacklog(ledger),
    )
    client = PolicyClient(Inner(), policy)  # type: ignore[arg-type]
    ingest, _, decisions, clock = rig(attempts=2)
    real_apply = decisions.apply

    def apply(verdict):
        with provenance_scope(["src_closed"], requester="src_closed"):
            client.generate_text("loom.approve", "system", "user")
        real_apply(verdict)

    decisions.apply = apply
    for _ in range(10):  # far beyond max_attempts=2
        assert code(ingest) == "apply_waiting"
        clock[0] += 1000
    assert not decisions.applied
    assert [sid for sid, _ in ledger.policy_backlog()] == ["src_closed"]

    origins["src_closed"] = ("call", None)  # the gate opens (config change)
    assert code(ingest) == "apply_waiting"  # still held until the backlog resumes
    ledger.policy_resume(ledger.policy_backlog())
    assert ingest.apply(KEY, model()) == "applied"
