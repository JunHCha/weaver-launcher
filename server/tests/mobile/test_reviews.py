"""A Verdict is recorded once, in its request; approvals finish on the worker.

``PUT .../verdict`` answers with its operation and ``Location``: 200 when the
operation is already final, 202 while it is ``queued``. A rejection is finished
in the request (200, ``applied``). An approval or edit is recorded (the decision is
durable) and its operation stays ``queued`` until the worker's ``review.apply``
has written it; meanwhile the operation's code says why it waits
(``apply_waiting`` while the LLM gate is closed, ``apply_failed`` after an
attempt failed) and after the last attempt it is ``failed``/``apply_stopped``
until an operator retries the job. The same Verdict sent again is the same
operation, a different one is a conflict, a stale revision, a superseded
review or a wrong ETag is refused. The review leaves ``/reviews`` when it is
applied (a rejection: at once).
"""

import json
from datetime import timedelta

from weaver.jobs.queue import JobQueue
from weaver.tracking.llm import LlmGate
from weaver.work.reviews import APPLY, reopen

from .helpers import SID, Harness, record_review, verdict

BASE = "/mobile/v1/reviews/pkg_a/revisions"


def etag(h, headers, revision=1):
    return h.client.get(f"{BASE}/{revision}", headers=headers).headers["etag"]


def submit(h, headers, body=None, *, revision=1, match=True):
    send = dict(headers)
    if match is True:
        send["If-Match"] = etag(h, headers, revision)
    elif match:
        send["If-Match"] = match
    return h.client.put(
        f"{BASE}/{revision}/verdict",
        json=body or verdict(revision=revision),
        headers=send,
    )


def operation(h, headers, response):
    return h.client.get(
        f"/mobile/v1/operations/{response.json()['operation_id']}", headers=headers
    ).json()


def test_list_and_get_open_packages_with_etag(databases, tmp_path):
    h = Harness(databases, tmp_path)
    headers = h.pair()
    assert h.client.get("/mobile/v1/reviews", headers=headers).json() == {
        "items": [],
        "next_cursor": None,
    }
    h.add_package("pkg_a")
    h.add_package("pkg_a", 2)
    h.add_package("pkg_b")
    items = h.client.get("/mobile/v1/reviews", headers=headers).json()["items"]
    assert [(i["package_id"], i["revision"]) for i in items] == [
        ("pkg_a", 2),
        ("pkg_b", 1),
    ]
    one = h.client.get(f"{BASE}/2", headers=headers)
    assert (
        one.json()["draft_body"] == "초안" and one.headers["etag"] == items[0]["etag"]
    )
    assert (
        h.client.get(f"{BASE}/9", headers=headers).json()["code"] == "package_not_found"
    )


def listed(h, headers):
    items = h.client.get("/mobile/v1/reviews", headers=headers).json()["items"]
    return [(i["package_id"], i["revision"]) for i in items]


def review_stage(h, package_id="pkg_a", revision=1):
    record = h.summary.review(package_id, revision)
    return None if record is None else record.stage


def test_an_approval_is_queued_then_applied_by_the_worker(databases, tmp_path):
    h = Harness(databases, tmp_path)
    headers = h.pair()
    h.add_package()
    response = submit(h, headers)
    assert response.status_code == 202
    assert response.headers["location"].endswith(response.json()["operation_id"])
    assert response.json()["state"] == "queued"
    # The decision is durable at once; nothing of it is applied yet.
    assert review_stage(h) == "RECEIVED" and h.llm.calls == 0
    assert operation(h, headers, response)["state"] == "queued"
    assert listed(h, headers) == [("pkg_a", 1)]  # listed until it is applied
    h.tick()
    done = operation(h, headers, response)
    assert done["state"] == "applied" and "code" not in done
    assert review_stage(h) == "APPLIED" and h.llm.calls == 1
    assert listed(h, headers) == []
    # The accepted payload is not kept after it is applied.
    assert h.store.operation(response.json()["operation_id"]).payload is None


def test_a_rejection_is_finished_in_the_request(databases, tmp_path):
    h = Harness(databases, tmp_path)
    headers = h.pair()
    h.add_package()
    response = submit(h, headers, verdict(action="reject"))
    assert response.status_code == 200
    assert response.json()["state"] == "applied"
    assert review_stage(h) == "APPLIED" and listed(h, headers) == []
    [thread] = [t for t in fabric_threads(h) if t.kind == "거절"]
    assert thread.source_id == SID
    h.tick()
    assert h.llm.calls == 0  # no model and no job is needed
    with h.database.connection() as conn:
        kinds = [row["kind"] for row in conn.execute("SELECT kind FROM job")]
    assert APPLY not in kinds


def fabric_threads(h):
    from weaver.fabric import ThreadQuery

    return h.fabric.entries(ThreadQuery(include_executions=True))


def test_the_same_verdict_sent_again_is_recorded_once(databases, tmp_path):
    h = Harness(databases, tmp_path)
    headers = h.pair()
    h.add_package()
    first = submit(h, headers)
    again = submit(h, headers)  # 202 lost, phone retries identically
    assert again.status_code == 202  # still queued
    assert again.json()["operation_id"] == first.json()["operation_id"]
    with h.database.connection() as conn:
        assert conn.execute(
            "SELECT count(*) AS n FROM job WHERE kind = %s", (APPLY,)
        ).fetchone() == {"n": 1}
    h.tick()
    late = submit(h, headers, match='"stale-etag"')  # even after it was applied
    assert late.json()["operation_id"] == first.json()["operation_id"]
    assert late.json()["state"] == "applied"
    assert h.llm.calls == 1


def test_a_resend_from_a_re_paired_phone_adopts_the_operation(databases, tmp_path):
    h = Harness(databases, tmp_path)
    old = h.pair()
    h.add_package()
    first = submit(h, old)
    new = h.pair(label="new phone")
    again = submit(h, new)
    assert again.json()["operation_id"] == first.json()["operation_id"]
    assert operation(h, new, again)["state"] == "queued"
    assert (
        h.client.get(
            f"/mobile/v1/operations/{first.json()['operation_id']}", headers=old
        ).status_code
        == 404
    )


def test_other_decision_for_the_same_revision_is_a_conflict(databases, tmp_path):
    h = Harness(databases, tmp_path)
    headers = h.pair()
    h.add_package()
    submit(h, headers)
    other = submit(h, headers, verdict(action="reject"))
    assert (other.status_code, other.json()["code"]) == (409, "verdict_conflict")
    h.tick()
    assert json.loads(h.summary.review("pkg_a", 1).verdict)["action"] == "approve"


def test_a_different_decision_already_recorded_is_a_conflict(databases, tmp_path):
    h = Harness(databases, tmp_path)
    headers = h.pair()
    h.add_package()
    # A different verdict is already in the decision journal.
    record_review(
        h.database, "pkg_a", 1, json.dumps(verdict(action="reject")), "RECEIVED"
    )
    conflict = submit(h, headers)
    assert (conflict.status_code, conflict.json()["code"]) == (409, "verdict_conflict")


def test_a_superseded_review_is_refused(databases, tmp_path):
    h = Harness(databases, tmp_path)
    headers = h.pair()
    h.add_package()
    tag = etag(h, headers)
    assert h.summary.supersede(SID, "src_newer")
    refused = h.client.put(
        f"{BASE}/1/verdict", json=verdict(), headers={**headers, "If-Match": tag}
    )
    assert (refused.status_code, refused.json()["code"]) == (409, "review_superseded")
    assert review_stage(h) is None


def test_a_received_verdict_keeps_the_review_from_being_superseded(databases, tmp_path):
    h = Harness(databases, tmp_path)
    headers = h.pair()
    h.add_package()
    submit(h, headers)
    assert h.summary.supersede(SID, "src_newer") is False


def test_if_match_is_required_and_stale_revisions_are_refused(databases, tmp_path):
    h = Harness(databases, tmp_path)
    headers = h.pair()
    h.add_package()
    assert submit(h, headers, match=False).json()["code"] == "if_match_required"
    wrong = submit(h, headers, match='"nope"')
    assert (wrong.status_code, wrong.json()["code"]) == (412, "etag_mismatch")
    old_tag = etag(h, headers)
    h.add_package("pkg_a", 2)  # a newer revision supersedes while the phone was offline
    stale = h.client.put(
        f"{BASE}/1/verdict", json=verdict(), headers={**headers, "If-Match": old_tag}
    )
    assert (stale.status_code, stale.json()) == (
        412,
        {"code": "stale_revision", "retryable": False, "current_revision": 2},
    )
    assert h.store.pending("verdict") == []  # no auto-application to the new text
    ghost = submit(h, headers, verdict(revision=3), revision=3, match='"x"')
    assert ghost.status_code == 404


def test_verdict_validation(databases, tmp_path):
    h = Harness(databases, tmp_path)
    headers = h.pair()
    h.add_package()
    tag = {**headers, "If-Match": etag(h, headers)}
    bad = h.client.put(f"{BASE}/1/verdict", json={"action": "approve"}, headers=tag)
    assert bad.json()["code"] == "invalid_verdict"
    mismatch = h.client.put(f"{BASE}/1/verdict", json=verdict(revision=2), headers=tag)
    assert mismatch.json()["code"] == "id_mismatch"
    edit = h.client.put(f"{BASE}/1/verdict", json=verdict(action="edit"), headers=tag)
    assert edit.json()["code"] == "invalid_verdict"  # edit needs edited_body


def test_operations_are_private_to_their_device(databases, tmp_path):
    h = Harness(databases, tmp_path)
    headers = h.pair()
    h.add_package()
    response = submit(h, headers)
    other = h.pair(label="tablet")
    got = h.client.get(
        f"/mobile/v1/operations/{response.json()['operation_id']}", headers=other
    )
    assert got.status_code == 404
    assert (
        h.client.get("/mobile/v1/operations/op_missing", headers=headers).status_code
        == 404
    )


def test_an_approval_waits_without_any_call_while_the_gate_is_closed(
    databases, tmp_path
):
    h = Harness(databases, tmp_path)
    headers = h.pair()
    h.add_package()
    first = submit(h, headers)
    with h.database.uow() as uow:
        LlmGate(uow.conn, uow.clock).close(
            "usage_limited", resume_at=uow.clock() + timedelta(hours=1)
        )
    h.tick()
    waiting = operation(h, headers, first)
    assert (waiting["state"], waiting["code"]) == ("queued", "apply_waiting")
    assert h.llm.calls == 0
    with h.database.uow() as uow:
        LlmGate(uow.conn, uow.clock).reopen()
    h.tick()
    assert operation(h, headers, first)["state"] == "applied"


def test_failed_attempts_are_retried_then_stop_visibly_until_retried(
    databases, tmp_path
):
    h = Harness(databases, tmp_path)
    headers = h.pair()
    h.add_package()
    first = submit(h, headers)
    h.llm.fail = RuntimeError("boom")
    h.tick()
    state = operation(h, headers, first)
    assert (state["state"], state["code"]) == ("queued", "apply_failed")
    h.tick(0.5)  # still in backoff: not retried yet
    assert h.llm.calls == 1
    for _ in range(4):
        h.tick(10)
    stopped = operation(h, headers, first)
    assert (stopped["state"], stopped["code"]) == ("failed", "apply_stopped")
    assert h.llm.calls == 5  # [courier] max_attempts
    h.llm.fail = None  # the cause is fixed; nothing retries it by itself
    h.tick(3600)
    assert operation(h, headers, first)["state"] == "failed"
    with h.database.uow() as uow:
        [job] = [
            j
            for j in (uow.jobs.get(i) for i in job_ids(uow))
            if j is not None and j.kind == APPLY
        ]
        reopen(uow, job)
        JobQueue(uow.conn, uow.clock).retry(job.id)
    assert operation(h, headers, first)["state"] == "queued"
    h.tick()
    assert operation(h, headers, first)["state"] == "applied"
    assert h.llm.calls == 6


def test_a_verdict_sent_again_after_it_was_applied_answers_200(databases, tmp_path):
    h = Harness(databases, tmp_path)
    headers = h.pair()
    h.add_package()
    first = submit(h, headers)
    h.tick()
    again = submit(h, headers)  # the answer to the first one was lost
    assert again.status_code == 200
    assert again.json()["operation_id"] == first.json()["operation_id"]
    assert again.json()["state"] == "applied"
    assert again.headers["location"] == first.headers["location"]


def test_every_answer_keeps_what_older_phones_read(databases, tmp_path):
    """Phones before the 200 rule take any status below 400 as accepted, read
    only ``operation_id`` and then poll ``Location``: both stay in every
    answer, whatever its status."""
    h = Harness(databases, tmp_path)
    headers = h.pair()
    h.add_package("pkg_a")
    h.add_package("pkg_b")
    queued = submit(h, headers)
    rejected = h.client.put(
        "/mobile/v1/reviews/pkg_b/revisions/1/verdict",
        json=verdict("pkg_b", action="reject"),
        headers={
            **headers,
            "If-Match": h.client.get(
                "/mobile/v1/reviews/pkg_b/revisions/1", headers=headers
            ).headers["etag"],
        },
    )
    assert (queued.status_code, rejected.status_code) == (202, 200)
    for response in (queued, rejected):
        body = response.json()
        assert set(body) == {
            "operation_id",
            "state",
            "kind",
            "target_id",
            "target_revision",
            "updated_at",
        }
        assert response.headers["location"] == (
            f"/mobile/v1/operations/{body['operation_id']}"
        )
        assert operation(h, headers, response)["operation_id"] == body["operation_id"]


def job_ids(uow):
    return [row["id"] for row in uow.conn.execute("SELECT id FROM job ORDER BY id")]


def test_a_decision_already_applied_in_the_journal_is_not_applied_again(
    databases, tmp_path
):
    h = Harness(databases, tmp_path)
    headers = h.pair()
    h.add_package()
    record_review(h.database, "pkg_a", 1, json.dumps(verdict()))
    first = submit(h, headers)
    assert first.status_code == 200 and first.json()["state"] == "applied"
    h.tick()
    assert h.llm.calls == 0


def test_an_approval_of_a_replaced_revision_is_reported_stale(databases, tmp_path):
    h = Harness(databases, tmp_path)
    headers = h.pair()
    h.add_package()
    first = submit(h, headers)
    h.add_package("pkg_a", 2)  # a revision appears before the worker applies it
    h.tick()
    stale = operation(h, headers, first)
    assert (stale["state"], stale["code"]) == ("rejected", "stale_rev")
    assert h.llm.calls == 0 and review_stage(h) is None
    assert listed(h, headers) == [("pkg_a", 2)]
