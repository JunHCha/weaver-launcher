"""Dispatchable Actions go to the executor; its results come back as 실행 Threads.

Only Actions the executor may run now are offered, as schema-valid wire
Actions carrying the calendar event they act on. A reported result becomes
exactly one 실행 Thread and finishes the outbox entry: replaying it, or
retrying after a crash between the two writes, changes nothing more. A result
for an unknown Action, or one that contradicts the recorded outcome, is
refused.
"""

import json

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from weaver.action import ActionResultRejected
from weaver.fabric import ThreadQuery
from weaver.schema import Thread

from .action_helpers import ROOT, Rig, retraction, schedule


@pytest.fixture
def rig(tmp_path, database):
    return Rig(tmp_path, database)


def validate(name: str, payload: object) -> None:
    schema = json.loads((ROOT / "schema" / f"{name}.schema.json").read_text())
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(payload)


def executions(rig: Rig) -> list[Thread]:
    return rig.fabric.entries(ThreadQuery(kind="실행"))


def rejected(rig: Rig, result) -> str:
    with pytest.raises(ActionResultRejected) as caught:
        rig.dispatch.apply_result(result)
    return caught.value.code


def test_dispatchable_actions_are_schema_valid_wire_actions(rig):
    rig.add(schedule("s1"))
    rig.job.run()
    (action,) = rig.actions()
    (wire,) = rig.dispatch.dispatchable()
    validate("Action", wire.model_dump(mode="json"))
    assert wire.action_id == action.action_id
    assert wire.kind == "calendar.register" and wire.external_id is None
    assert rig.dispatch.dispatchable_one(action.action_id) == wire
    assert rig.dispatch.dispatchable_one("act_" + "0" * 32) is None


def test_result_is_recorded_as_one_execution_thread(rig):
    rig.add(schedule("s1", tags=("홍길동",)))
    rig.job.run()
    (action,) = rig.actions()
    result = rig.report(action)
    (thread,) = executions(rig)
    assert thread.kind == "실행" and thread.actor == "system"
    assert thread.executes == "s1" and thread.tags == []
    assert thread.source_id == action.source_id
    assert thread.occurred_at == result.finished_at
    assert thread.value == {
        "action_id": action.action_id,
        "action": "calendar.register",
        "outcome": "completed",
        "external_id": "content://calendar/events/7",
        "error": None,
    }
    validate("Thread", thread.model_dump(mode="json"))
    done = rig.outbox.get(action.action_id)
    assert done.status == "completed" and done.attempts == 1
    assert done.external_id == "content://calendar/events/7"
    assert rig.dispatch.dispatchable() == []


def test_replaying_a_result_is_idempotent(rig):
    rig.add(schedule("s1"))
    rig.job.run()
    (action,) = rig.actions()
    rig.report(action)
    seq = executions(rig)[0].seq
    rig.report(action)  # the phone reports again after a lost response
    assert [t.seq for t in executions(rig)] == [seq]
    rig.open()
    rig.report(action)
    rig.job.run()
    assert len(executions(rig)) == 1
    assert rig.outbox.get(action.action_id).status == "completed"


def test_crash_between_the_fabric_append_and_the_outbox_update_recovers(
    rig, monkeypatch
):
    rig.add(schedule("s1"))
    rig.job.run()
    (action,) = rig.actions()
    result = rig.result(action)

    def crash(*args, **kwargs):
        raise RuntimeError("process died")

    with monkeypatch.context() as patch:
        patch.setattr(rig.outbox, "finish", crash)
        with pytest.raises(RuntimeError):
            rig.dispatch.apply_result(result)
    assert len(executions(rig)) == 1
    assert rig.outbox.get(action.action_id).status == "pending"
    rig.open()
    rig.dispatch.apply_result(result)
    assert len(executions(rig)) == 1
    assert rig.outbox.get(action.action_id).status == "completed"


def test_failed_result_is_recorded_and_followers_are_skipped(rig):
    rig.add(schedule("s1"))
    rig.job.run()
    rig.add(schedule("s2", start="2026-12-03T10:00:00+09:00", updates="s1"))
    rig.job.run()
    register, update = rig.actions()
    rig.report(register, "failed", error="manual_review")
    (thread,) = executions(rig)
    assert (
        thread.value["outcome"] == "failed" and thread.value["error"] == "manual_review"
    )
    assert thread.value["external_id"] is None
    assert rig.outbox.get(register.action_id).status == "failed"
    assert rig.outbox.get(register.action_id).error == "manual_review"
    assert rig.outbox.get(update.action_id).status == "skipped"


def test_update_and_remove_are_offered_with_the_created_event(rig):
    rig.add(schedule("s1"))
    rig.job.run()
    rig.report(rig.actions()[0])
    rig.add(schedule("s2", start="2026-12-03T10:00:00+09:00", updates="s1"))
    rig.job.run()
    update = rig.actions()[1]
    (wire,) = rig.dispatch.dispatchable()
    assert wire.action_id == update.action_id
    assert wire.kind == "calendar.update"
    assert wire.external_id == "content://calendar/events/7"
    rig.report(update, external_id="content://calendar/events/7")
    rig.add(retraction("x1", "s1"), retraction("x2", "s2"))
    rig.job.run()
    remove = rig.actions()[2]
    assert remove.kind == "calendar.remove"
    (wire,) = rig.dispatch.dispatchable()
    assert wire.external_id == "content://calendar/events/7"
    assert [t.value["action"] for t in executions(rig)] == [
        "calendar.register",
        "calendar.update",
    ]


def test_unknown_and_conflicting_results_are_refused(rig):
    rig.add(schedule("s1"))
    rig.job.run()
    (action,) = rig.actions()
    rig.report(action)
    # A different outcome for an already recorded Action.
    other = rig.result(action, "failed", error="provider_error")
    assert rejected(rig, other) == "result_conflict"
    assert len(executions(rig)) == 1
    # An Action this outbox never issued.
    ghost = action.__class__(**{**action.__dict__, "action_id": "act_" + "e" * 32})
    assert rejected(rig, rig.result(ghost)) == "unknown_action"
    assert len(executions(rig)) == 1
