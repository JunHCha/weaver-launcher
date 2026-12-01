"""Action dispatch to the one executor phone and ActionResult over HTTP.

Only the executor phone is offered Actions, in lineage order. A reported result
is applied inside its request: one 실행 Thread, the outbox entry finished and
the operation applied, all at once, so the answer is 200 and already says
``applied`` (with the operation's ``Location``, which older phones poll). Sending the same result again changes nothing; a different result
for the same Action, an invalid one or one for an unknown Action is refused.
A result an older server only journaled is applied when the API starts; one
that can never apply is closed as failed, and one that fails for now stays
queued and is retried until it applies. Starting never fails because of them.
"""

import json

import pytest

from weaver.action import ActionJob
from weaver.fabric import ThreadQuery
from weaver.mobile.actions import PendingResults, finish_pending_results
from weaver.mobile.store import canonical, content_hash
from weaver.schema import Action

from .helpers import Harness, result, schedule


def rig(databases, tmp_path):
    h = Harness(databases, tmp_path)
    job = ActionJob(h.fabric, h.outbox)
    h.fabric.append([schedule("s1")])
    job.run()
    return h, job


def executions(h):
    return h.fabric.entries(ThreadQuery(kind="실행"))


def test_only_the_executor_phone_is_offered_actions_over_http(databases, tmp_path):
    h, _ = rig(databases, tmp_path)
    reader = h.pair(
        "read", "action", label="tablet"
    )  # has the scope, is not the executor
    denied = h.client.get("/mobile/v1/actions", headers=reader)
    assert (denied.status_code, denied.json()["code"]) == (403, "not_executor")
    plain = h.pair("read", label="other")
    assert (
        h.client.get("/mobile/v1/actions", headers=plain).json()["code"]
        == "scope_denied"
    )
    fold = h.pair("read", "action", executor=True, label="fold")
    offered = h.client.get("/mobile/v1/actions", headers=fold)
    assert offered.status_code == 200
    (item,) = offered.json()["items"]
    action = Action.model_validate(item)
    assert action.kind == "calendar.register" and action.external_id is None
    one = h.client.get(f"/mobile/v1/actions/{action.action_id}", headers=fold)
    assert one.json() == item
    assert (
        h.client.get("/mobile/v1/actions/act_" + "0" * 32, headers=fold).status_code
        == 404
    )


def test_a_result_is_applied_within_its_200_answer(databases, tmp_path):
    h, _ = rig(databases, tmp_path)
    fold = h.pair("read", "action", executor=True)
    (record,) = h.outbox.all()
    url = f"/mobile/v1/actions/{record.action_id}/result"
    response = h.client.put(url, json=result(record.action_id), headers=fold)
    # Final in the request: 200, and the operation stays readable for older phones.
    assert response.status_code == 200 and response.json()["state"] == "applied"
    assert response.headers["location"] == (
        f"/mobile/v1/operations/{response.json()['operation_id']}"
    )
    (thread,) = executions(h)
    assert thread.executes == "s1"
    assert h.outbox.get(record.action_id).status == "completed"
    status = h.client.get(
        f"/mobile/v1/operations/{response.json()['operation_id']}", headers=fold
    )
    assert status.json()["state"] == "applied"
    # Once finished it is no longer offered.
    assert h.client.get("/mobile/v1/actions", headers=fold).json() == {
        "items": [],
        "next_cursor": None,
    }


def test_resending_a_result_after_a_lost_response_is_applied_once(databases, tmp_path):
    h, _ = rig(databases, tmp_path)
    fold = h.pair("read", "action", executor=True)
    (record,) = h.outbox.all()
    url = f"/mobile/v1/actions/{record.action_id}/result"
    first = h.client.put(url, json=result(record.action_id), headers=fold)
    again = h.client.put(url, json=result(record.action_id), headers=fold)
    assert again.status_code == 200
    assert again.json() == first.json()
    assert len(executions(h)) == 1


def test_conflicting_or_invalid_results_are_refused(databases, tmp_path):
    h, _ = rig(databases, tmp_path)
    fold = h.pair("read", "action", executor=True)
    (record,) = h.outbox.all()
    url = f"/mobile/v1/actions/{record.action_id}/result"
    h.client.put(url, json=result(record.action_id), headers=fold)
    other = h.client.put(url, json=result(record.action_id, "failed"), headers=fold)
    assert (other.status_code, other.json()["code"]) == (409, "result_conflict")
    assert (
        h.client.put(url, json={"x": 1}, headers=fold).json()["code"]
        == "invalid_result"
    )
    mismatch = h.client.put(url, json=result("act_" + "1" * 32), headers=fold)
    assert mismatch.json()["code"] == "id_mismatch"
    ghost = "act_" + "2" * 32
    unknown = h.client.put(
        f"/mobile/v1/actions/{ghost}/result", json=result(ghost), headers=fold
    )
    assert (unknown.status_code, unknown.json()["code"]) == (404, "unknown_action")
    assert len(executions(h)) == 1


def queued_result(h, action_id, payload, digest=None):
    """A result an older server journaled (202) but never applied."""
    raw = result(action_id)
    operation, _ = h.store.enqueue(
        "action_result",
        h.device.device_id,
        action_id,
        digest or content_hash(canonical(raw)),
        action_id,
        None,
        payload if payload is not None else json.dumps(raw),
    )
    if payload is None:
        with h.database.connection() as conn:
            conn.execute(
                "UPDATE mobile_operation SET payload=NULL WHERE operation_id=%s",
                (operation.operation_id,),
            )
    return operation.operation_id


def state(h, fold, operation_id):
    return h.client.get(f"/mobile/v1/operations/{operation_id}", headers=fold).json()


def test_a_result_an_older_server_left_queued_is_applied_once_at_start(
    databases, tmp_path
):
    h, _ = rig(databases, tmp_path)
    fold = h.pair("read", "action", executor=True)
    (record,) = h.outbox.all()
    operation_id = queued_result(
        h, record.action_id, json.dumps(result(record.action_id))
    )
    assert finish_pending_results(h.database) == PendingResults(applied=1)
    assert state(h, fold, operation_id)["state"] == "applied"
    assert len(executions(h)) == 1
    assert finish_pending_results(h.database) == PendingResults()


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("no_payload", "payload_lost"),
        ("broken_payload", "payload_lost"),
        ("unknown_action", "unknown_action"),
        ("conflicting_result", "result_conflict"),
    ],
)
def test_a_queued_result_that_can_never_apply_is_closed_as_failed(
    databases, tmp_path, case, code
):
    h, _ = rig(databases, tmp_path)
    fold = h.pair("read", "action", executor=True)
    (record,) = h.outbox.all()
    action_id = "act_" + "9" * 32 if case == "unknown_action" else record.action_id
    payload = {
        "no_payload": None,
        "broken_payload": "{not json",
        "unknown_action": json.dumps(result(action_id)),
        "conflicting_result": json.dumps(result(action_id)),
    }[case]
    digest = "0" * 64 if case == "conflicting_result" else None
    operation_id = queued_result(h, action_id, payload, digest)
    assert finish_pending_results(h.database) == PendingResults(failed=1)
    body = state(h, fold, operation_id)
    assert (body["state"], body["code"]) == (
        "failed" if code == "payload_lost" else "rejected",
        code,
    )
    assert executions(h) == []
    assert finish_pending_results(h.database) == PendingResults()


def test_a_queued_result_that_fails_for_now_stays_queued_and_is_retried(
    databases, tmp_path, monkeypatch
):
    from weaver.fabric import FabricError, FabricStore

    h, _ = rig(databases, tmp_path)
    fold = h.pair("read", "action", executor=True)
    (record,) = h.outbox.all()
    operation_id = queued_result(
        h, record.action_id, json.dumps(result(record.action_id))
    )
    real = FabricStore.append
    failures = [1, 1]

    def flaky(self, drafts):
        if failures:
            failures.pop()
            raise FabricError("refused for now")
        return real(self, drafts)

    monkeypatch.setattr(FabricStore, "append", flaky)
    assert finish_pending_results(h.database) == PendingResults(remaining=1)
    assert state(h, fold, operation_id)["state"] == "queued"
    # The next api start runs another pass.
    assert finish_pending_results(h.database) == PendingResults(remaining=1)
    assert finish_pending_results(h.database) == PendingResults(applied=1)
    assert state(h, fold, operation_id)["state"] == "applied"
    assert len(executions(h)) == 1


def test_a_busy_store_at_start_keeps_the_result_queued_and_starts_anyway(
    databases, tmp_path
):
    from server.tests.api.test_units_of_work import holding

    from weaver.db.database import Database

    h, _ = rig(databases, tmp_path)
    fold = h.pair("read", "action", executor=True)
    (record,) = h.outbox.all()
    operation_id = queued_result(
        h, record.action_id, json.dumps(result(record.action_id))
    )
    with (
        Database(h.database.url, lock_timeout=0.2) as impatient,
        holding(h.database.url, "action_outbox"),
    ):
        assert finish_pending_results(impatient) == PendingResults(remaining=1)
    assert state(h, fold, operation_id)["state"] == "queued"
    assert finish_pending_results(h.database) == PendingResults(applied=1)


def test_actions_follow_their_lineage_order_over_http(databases, tmp_path):
    h = Harness(databases, tmp_path)
    job = ActionJob(h.fabric, h.outbox)
    h.fabric.append([schedule("s1")])
    job.run()
    fold = h.pair("read", "action", executor=True)
    (register,) = h.client.get("/mobile/v1/actions", headers=fold).json()["items"]
    h.fabric.append(
        [
            schedule(
                "s2",
                updates="s1",
                value={
                    "start": "2026-12-02T10:00:00+09:00",
                    "end": None,
                    "timezone": "Asia/Seoul",
                },
            )
        ]
    )
    job.run()
    # The update waits for the register result (it needs the event ID).
    items = h.client.get("/mobile/v1/actions", headers=fold).json()["items"]
    assert [i["kind"] for i in items] == ["calendar.register"]
    h.client.put(
        f"/mobile/v1/actions/{register['action_id']}/result",
        json=result(register["action_id"]),
        headers=fold,
    )
    job.run()
    items = h.client.get("/mobile/v1/actions", headers=fold).json()["items"]
    assert [(i["kind"], i["external_id"]) for i in items] == [
        ("calendar.update", "content://calendar/events/7")
    ]
