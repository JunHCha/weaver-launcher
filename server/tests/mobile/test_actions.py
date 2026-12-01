"""Action dispatch to the one executor phone and ActionResult over HTTP.

Only the executor phone is offered Actions, in lineage order. A reported result
is applied inside its request: one 실행 Thread, the outbox entry finished and
the operation applied, all at once, so the 202 answer already says
``applied``. Sending the same result again changes nothing; a different result
for the same Action, an invalid one or one for an unknown Action is refused.
"""

import json

from weaver.action import ActionJob
from weaver.fabric import ThreadQuery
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


def test_a_result_is_applied_within_its_202_answer(databases, tmp_path):
    h, _ = rig(databases, tmp_path)
    fold = h.pair("read", "action", executor=True)
    (record,) = h.outbox.all()
    url = f"/mobile/v1/actions/{record.action_id}/result"
    response = h.client.put(url, json=result(record.action_id), headers=fold)
    # Still 202 (older phones poll the operation); the body already says applied.
    assert response.status_code == 202 and response.json()["state"] == "applied"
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
    assert again.status_code == 202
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


def test_a_result_an_older_server_left_queued_is_applied_once_at_start(
    databases, tmp_path
):
    from weaver.mobile.actions import finish_pending_results

    h, _ = rig(databases, tmp_path)
    fold = h.pair("read", "action", executor=True)
    (record,) = h.outbox.all()
    # Before results were applied in the request, a 202 only journaled them.
    operation, _ = h.store.enqueue(
        "action_result",
        h.device.device_id,
        record.action_id,
        content_hash(canonical(result(record.action_id))),
        record.action_id,
        None,
        json.dumps(result(record.action_id)),
    )
    assert finish_pending_results(h.database) == 1
    status = h.client.get(
        f"/mobile/v1/operations/{operation.operation_id}", headers=fold
    )
    assert status.json()["state"] == "applied"
    assert len(executions(h)) == 1
    assert finish_pending_results(h.database) == 0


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
