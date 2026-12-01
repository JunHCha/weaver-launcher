"""Every write that finishes inside its request is one Unit of Work.

A write either happens completely or leaves nothing behind: whatever fails
part-way (an error after some rows were written, a busy store) rolls back the
journal row and every domain row together, and the same request sent again is
applied exactly once. This holds for phone edits (tags, dictionary, requests,
feedback), Action results, alert receipts, feed checkpoints, the capture index
and the web UI's edits. A phone or web tag edit that created a dictionary entry
and then failed can simply be sent again: it is never stuck on
``entry_exists``. A busy store answers a retryable 503. Phone and web edits of
the same dictionary at the same time all finish and keep every change.
"""

import json
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi.testclient import TestClient
from server.tests.mobile.helpers import (
    CAP,
    Harness,
    manifest,
    put_manifest,
    result,
    schedule,
    thread,
    upload,
)
from server.tests.mobile.test_alerts import seed as seed_delivered_alert
from server.tests.mobile.test_results import (
    NETWORK,
    put_document,
    request_thread,
)
from server.tests.mobile.test_results import setup as results_setup

from weaver.action import ActionJob, ActionOutbox
from weaver.alert import AlertHistory
from weaver.api.app import build_api
from weaver.archive import ArchiveIndex
from weaver.context import ContextDictionary
from weaver.db.database import Database
from weaver.db.store import StoreBusy, lock
from weaver.fabric import FabricError, FabricStore, ThreadQuery
from weaver.mobile.store import MobileStore
from weaver.web import create_app as create_web_app
from weaver.wiki.feedback import FeedbackStore

PHONE = "/mobile/v1"
#: Tables a write in this file may touch; compared before and after a failure.
TABLES = (
    "mobile_operation",
    "mobile_staged",
    "mobile_checkpoint",
    "fabric_thread",
    "fabric_web_tag_correction",
    "context_wiki_page",
    "context_wiki_alias",
    "context_learned_entry",
    "context_correction",
    "context_tree_node",
    "context_edit",
    "context_entry_origin",
    "context_project_lifecycle",
    "context_dismissed_pair",
    "context_revision",
    "action_outbox",
    "archive_source",
    "archive_capture",
    "alert_ack",
    "alert_wiki_seen",
    "wiki_feedback_item",
)


def rows(database: Database) -> dict[str, list[str]]:
    with database.connection() as conn:
        return {
            table: sorted(
                json.dumps(row, default=str, sort_keys=True)
                for row in conn.execute(f"SELECT * FROM {table}").fetchall()
            )
            for table in TABLES
        }


def fail_after(monkeypatch: pytest.MonkeyPatch, owner: type, name: str) -> None:
    """Make ``owner.name`` do its write and then fail."""
    real = getattr(owner, name)

    def failing(self: Any, *args: Any, **kwargs: Any) -> Any:
        real(self, *args, **kwargs)
        raise RuntimeError(f"injected failure after {name}")

    monkeypatch.setattr(owner, name, failing)


def quiet(h: Harness) -> TestClient:
    """A phone client that receives 500 answers instead of raising."""
    return TestClient(
        h.app,
        base_url="https://127.0.0.1:8787",
        client=("100.108.10.0", 40000),
        raise_server_exceptions=False,
    )


def corrections(fabric: FabricStore) -> list[str]:
    return [
        t.thread_id
        for t in fabric.entries(ThreadQuery(include_executions=True))
        if t.kind == "태그정정"
    ]


def seed_dictionary(database: Database) -> None:
    dictionary = ContextDictionary(database, archive=None)
    dictionary.add_entry("Alpha", "project", ("A",))
    dictionary.add_entry("Beta", "person")


def names(database: Database) -> set[str]:
    snapshot = ContextDictionary(database, archive=None).snapshot()
    return {entry.name for entry in snapshot.entries}


def aliases(database: Database, name: str) -> tuple[str, ...]:
    entry = ContextDictionary(database, archive=None).snapshot().resolve(name)
    assert entry is not None
    return entry.aliases


# ---- phone edits ---------------------------------------------------------------

TAG_EDIT = {
    "client_id": "tags-uow-0001",
    "thread_ids": ["record"],
    "add": ["Delta"],
    "kinds": {"Delta": "project"},
}


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (MobileStore, "enqueue"),
        (ContextDictionary, "add_entry"),
        (FabricStore, "web_edit"),
        (MobileStore, "update_operation"),
    ],
)
def test_a_phone_tag_edit_failing_at_any_write_leaves_nothing(
    databases, tmp_path, monkeypatch, owner, name
):
    h = Harness(databases, tmp_path)
    seed_dictionary(h.database)
    h.fabric.append([thread("record", tags=["Alpha"])])
    headers = h.pair("edit")
    before = rows(h.database)
    with monkeypatch.context() as patch:
        fail_after(patch, owner, name)
        failed = quiet(h).post(f"{PHONE}/edits/tags", json=TAG_EDIT, headers=headers)
    assert (failed.status_code, failed.json()["retryable"]) == (500, True)
    assert rows(h.database) == before
    retry = h.client.post(f"{PHONE}/edits/tags", json=TAG_EDIT, headers=headers)
    assert retry.status_code == 200 and retry.json()["state"] == "applied"
    again = h.client.post(f"{PHONE}/edits/tags", json=TAG_EDIT, headers=headers)
    assert again.json() == retry.json()
    assert len(corrections(h.fabric)) == 1 and "Delta" in names(h.database)


def test_a_tag_edit_that_created_an_entry_and_then_found_fabric_busy_can_be_retried(
    databases, tmp_path, monkeypatch
):
    h = Harness(databases, tmp_path)
    seed_dictionary(h.database)
    h.fabric.append([thread("record", tags=["Alpha"])])
    headers = h.pair("edit")
    real = FabricStore.web_edit
    attempts: list[int] = []

    def busy_once(self: FabricStore, build: Any) -> Any:
        if not attempts:
            attempts.append(1)
            raise StoreBusy("fabric is busy")
        return real(self, build)

    monkeypatch.setattr(FabricStore, "web_edit", busy_once)
    busy = h.client.post(f"{PHONE}/edits/tags", json=TAG_EDIT, headers=headers)
    assert (busy.status_code, busy.json()) == (
        503,
        {"code": "dictionary_busy", "retryable": True},
    )
    assert "Delta" not in names(h.database)  # the new entry went with the unit
    retry = h.client.post(f"{PHONE}/edits/tags", json=TAG_EDIT, headers=headers)
    assert retry.status_code == 200, retry.json()
    assert retry.json()["state"] == "applied" and "Delta" in names(h.database)


ALIAS_EDIT = {"client_id": "alias-uow-0001", "entry": "Alpha", "alias": "AA"}


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (MobileStore, "enqueue"),
        (ContextDictionary, "add_alias"),
        (MobileStore, "update_operation"),
    ],
)
def test_a_phone_dictionary_edit_failing_at_any_write_leaves_nothing(
    databases, tmp_path, monkeypatch, owner, name
):
    h = Harness(databases, tmp_path)
    seed_dictionary(h.database)
    headers = h.pair("edit")
    url = f"{PHONE}/edits/dictionary/alias-add"
    before = rows(h.database)
    with monkeypatch.context() as patch:
        fail_after(patch, owner, name)
        assert quiet(h).post(url, json=ALIAS_EDIT, headers=headers).status_code == 500
    assert rows(h.database) == before
    assert h.client.post(url, json=ALIAS_EDIT, headers=headers).status_code == 200
    assert h.client.post(url, json=ALIAS_EDIT, headers=headers).status_code == 200
    assert aliases(h.database, "Alpha").count("AA") == 1


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (MobileStore, "enqueue"),
        (FabricStore, "edit"),
        (MobileStore, "update_operation"),
    ],
)
def test_a_phone_request_edit_failing_at_any_write_leaves_nothing(
    databases, tmp_path, monkeypatch, owner, name
):
    h = Harness(databases, tmp_path)
    h.fabric.append([thread("req", kind="요청", direction="받음")])
    headers = h.pair("read", "edit")
    url = f"{PHONE}/edits/requests/complete"
    body = {
        "client_id": "complete-uow-01",
        "thread_id": "req",
        "expected_revision": 1,
        "content": "완료",
    }
    before = rows(h.database)
    with monkeypatch.context() as patch:
        fail_after(patch, owner, name)
        assert quiet(h).post(url, json=body, headers=headers).status_code == 500
    assert rows(h.database) == before
    done = h.client.post(url, json=body, headers=headers)
    assert done.status_code == 200 and done.json()["result"]["changed"] is True
    assert h.client.post(url, json=body, headers=headers).json() == done.json()
    assert len(h.fabric.entries(ThreadQuery(include_executions=True))) == 2


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (MobileStore, "enqueue"),
        (FeedbackStore, "submit"),
        (MobileStore, "update_operation"),
    ],
)
def test_phone_feedback_failing_at_any_write_leaves_nothing(
    databases, tmp_path, monkeypatch, owner, name
):
    h, _ = results_setup(databases, tmp_path)
    headers = h.pair("read", "edit", label="feedback")
    h.fabric.append([request_thread("t1")])
    document_id = put_document(h, NETWORK, "네트워크", [("현황", ["t1"])])
    body = {
        "client_id": "feedback-uow-01",
        "document_id": document_id,
        "bullet_id": "b1",
        "text": "담당자가 다릅니다",
        "chips": [],
    }
    url = f"{PHONE}/edits/feedback"
    before = rows(h.database)
    with monkeypatch.context() as patch:
        fail_after(patch, owner, name)
        assert quiet(h).post(url, json=body, headers=headers).status_code == 500
    assert rows(h.database) == before
    first = h.client.post(url, json=body, headers=headers)
    assert first.status_code == 200
    assert h.client.post(url, json=body, headers=headers).json() == first.json()
    assert len(FeedbackStore(h.database).for_document(document_id)) == 1


def test_a_refused_phone_edit_answers_the_same_refusal_when_resent(databases, tmp_path):
    h = Harness(databases, tmp_path)
    h.fabric.append([thread("record")])  # not a request
    headers = h.pair("edit")
    url = f"{PHONE}/edits/requests/complete"
    body = {
        "client_id": "refused-uow-01",
        "thread_id": "record",
        "expected_revision": 1,
        "content": "완료",
    }
    first = h.client.post(url, json=body, headers=headers)
    assert (first.status_code, first.json()["code"]) == (422, "request_required")
    again = h.client.post(url, json=body, headers=headers)
    assert (again.status_code, again.json()) == (first.status_code, first.json())
    (operation,) = [
        op
        for op in [h.store.find_operation("request_edit", "refused-uow-01")]
        if op is not None
    ]
    assert (operation.status, operation.error) == ("failed", "request_required")
    assert len(h.fabric.entries(ThreadQuery(include_executions=True))) == 1


# ---- Action results ------------------------------------------------------------


def action_rig(databases, tmp_path) -> tuple[Harness, dict[str, str], str]:
    h = Harness(databases, tmp_path)
    h.fabric.append([schedule("s1")])
    ActionJob(h.fabric, h.outbox).run()
    fold = h.pair("read", "action", executor=True)
    (record,) = h.outbox.all()
    return h, fold, record.action_id


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (MobileStore, "enqueue"),
        (FabricStore, "append"),
        (ActionOutbox, "finish"),
        (MobileStore, "update_operation"),
    ],
)
def test_an_action_result_failing_at_any_write_leaves_nothing(
    databases, tmp_path, monkeypatch, owner, name
):
    h, fold, action_id = action_rig(databases, tmp_path)
    url = f"{PHONE}/actions/{action_id}/result"
    before = rows(h.database)
    with monkeypatch.context() as patch:
        fail_after(patch, owner, name)
        failed = quiet(h).put(url, json=result(action_id), headers=fold)
    assert (failed.status_code, failed.json()["retryable"]) == (500, True)
    assert rows(h.database) == before
    applied = h.client.put(url, json=result(action_id), headers=fold)
    assert applied.status_code == 202 and applied.json()["state"] == "applied"
    assert len(h.fabric.entries(ThreadQuery(kind="실행"))) == 1


def test_an_action_result_whose_fabric_write_fails_is_retryable_and_kept_nowhere(
    databases, tmp_path, monkeypatch
):
    h, fold, action_id = action_rig(databases, tmp_path)
    url = f"{PHONE}/actions/{action_id}/result"
    before = rows(h.database)

    def refuse(self: FabricStore, drafts: Any) -> Any:
        raise FabricError("refused")

    with monkeypatch.context() as patch:
        patch.setattr(FabricStore, "append", refuse)
        failed = h.client.put(url, json=result(action_id), headers=fold)
    assert (failed.status_code, failed.json()) == (
        503,
        {"code": "fabric_failed", "retryable": True},
    )
    assert rows(h.database) == before
    assert h.client.put(url, json=result(action_id), headers=fold).status_code == 202


# ---- alerts, checkpoints, captures --------------------------------------------


def seed_alert(h: Harness) -> str:
    _history, body = seed_delivered_alert(h)
    return body.alert_id


def test_an_alert_receipt_failing_at_its_write_leaves_nothing(
    databases, tmp_path, monkeypatch
):
    h = Harness(databases, tmp_path)
    headers = h.pair("review")
    alert_id = seed_alert(h)
    url = f"{PHONE}/alerts/{alert_id}/ack"
    before = rows(h.database)
    with monkeypatch.context() as patch:
        fail_after(patch, AlertHistory, "ack")
        assert quiet(h).put(url, headers=headers).status_code == 500
    assert rows(h.database) == before
    assert h.client.put(url, headers=headers).json()["state"] == "received"
    assert h.client.put(url, headers=headers).json()["state"] == "received"


def test_a_checkpoint_failing_at_its_write_leaves_nothing(
    databases, tmp_path, monkeypatch
):
    h = Harness(databases, tmp_path)
    headers = h.pair("read")
    cursor = h.client.get(f"{PHONE}/changes", headers=headers).json()["next_cursor"]
    url = f"{PHONE}/devices/self/checkpoint"
    before = rows(h.database)
    with monkeypatch.context() as patch:
        fail_after(patch, MobileStore, "set_checkpoint")
        assert (
            quiet(h).put(url, json={"cursor": cursor}, headers=headers).status_code
            == 500
        )
    assert rows(h.database) == before
    assert (
        h.client.put(url, json={"cursor": cursor}, headers=headers).status_code == 200
    )
    assert h.store.checkpoint(h.device.device_id) is not None


@pytest.mark.parametrize(
    ("owner", "name"),
    [(ArchiveIndex, "index_capture"), (MobileStore, "unstage")],
)
def test_a_capture_index_failing_at_any_write_leaves_the_upload_retryable(
    databases, tmp_path, monkeypatch, owner, name
):
    h = Harness(databases, tmp_path)
    headers = h.pair()
    assert upload(h, headers).status_code == 201
    before = rows(h.database)
    with monkeypatch.context() as patch:
        fail_after(patch, owner, name)
        failed = quiet(h).put(
            f"{PHONE}/captures/{CAP}/manifest",
            content=manifest().model_dump_json(),
            headers=headers,
        )
    assert failed.status_code == 500
    assert rows(h.database) == before  # still staged, nothing indexed
    stored = put_manifest(h, headers)
    assert stored.status_code == 201 and stored.json()["capture_id"] == CAP
    assert put_manifest(h, headers).json() == stored.json()
    assert h.store.staged(CAP) is None


# ---- busy stores ---------------------------------------------------------------


@contextmanager
def holding(url: str, *names: str) -> Iterator[None]:
    """Another process's writer holding these store locks."""
    with Database(url) as other, other.uow() as writer:
        for name in names:
            lock(writer.conn, name)
        yield


def test_a_phone_write_behind_a_busy_store_is_a_retryable_503(databases, tmp_path):
    h, fold, action_id = action_rig(databases, tmp_path)
    url = f"{PHONE}/actions/{action_id}/result"
    with Database(h.database.url, lock_timeout=0.2) as impatient:
        client = TestClient(
            build_api(h.config, impatient).tailnet(h.whois),
            base_url="https://127.0.0.1:8787",
            client=("100.108.10.0", 40000),
        )
        with holding(h.database.url, "action_outbox"):
            busy = client.put(url, json=result(action_id), headers=fold)
        assert (busy.status_code, busy.json()) == (
            503,
            {"code": "store_busy", "retryable": True},
        )
        assert busy.headers["retry-after"] == "1"
        applied = client.put(url, json=result(action_id), headers=fold)
    assert applied.status_code == 202 and applied.json()["state"] == "applied"


# ---- web edits -----------------------------------------------------------------


def web(h: Harness) -> tuple[TestClient, dict[str, str]]:
    client = TestClient(
        create_web_app(h.config, h.database),
        base_url="http://127.0.0.1",
        raise_server_exceptions=False,
    )
    token = client.get("/api/session").json()["token"]
    return client, {"X-Weaver-Token": token, "Origin": "http://127.0.0.1"}


WEB_WRITES: list[tuple[str, str, str, dict[str, Any], type, str]] = [
    (
        "tags",
        "POST",
        "/api/threads/record/tags",
        {"add": ["Delta"], "kinds": {"Delta": "project"}},
        ContextDictionary,
        "add_entry",
    ),
    (
        "tags",
        "POST",
        "/api/threads/record/tags",
        {"add": ["Delta"], "kinds": {"Delta": "project"}},
        FabricStore,
        "web_edit",
    ),
    (
        "batch",
        "POST",
        "/api/threads/tags/batch",
        {"thread_ids": ["record"], "add": ["Beta"]},
        FabricStore,
        "web_edit",
    ),
    (
        "rename",
        "PATCH",
        "/api/dictionary",
        {"entry": "Alpha", "name": "Alpha2"},
        ContextDictionary,
        "rename",
    ),
    (
        "alias",
        "POST",
        "/api/dictionary/aliases",
        {"entry": "Alpha", "alias": "AA"},
        ContextDictionary,
        "add_alias",
    ),
    (
        "merge",
        "POST",
        "/api/dictionary/merge",
        {"entry": "Beta", "target": "Gamma"},
        ContextDictionary,
        "merge",
    ),
    (
        "dismiss",
        "POST",
        "/api/dictionary/dismissed",
        {"a": "Alpha", "b": "Beta"},
        ContextDictionary,
        "dismiss_pair",
    ),
]


@pytest.mark.parametrize(
    ("label", "method", "path", "body", "owner", "name"),
    WEB_WRITES,
    ids=[f"{w[0]}-{w[5]}" for w in WEB_WRITES],
)
def test_a_web_edit_failing_at_any_write_leaves_nothing(
    databases, tmp_path, monkeypatch, label, method, path, body, owner, name
):
    h = Harness(databases, tmp_path)
    seed_dictionary(h.database)
    ContextDictionary(h.database, archive=None).add_entry("Gamma", "person")
    h.fabric.append([thread("record", tags=["Alpha"])])
    client, headers = web(h)
    before = rows(h.database)
    with monkeypatch.context() as patch:
        fail_after(patch, owner, name)
        failed = client.request(method, path, json=body, headers=headers)
    assert failed.status_code == 500
    assert rows(h.database) == before
    done = client.request(method, path, json=body, headers=headers)
    assert done.status_code == 200, done.text


def test_a_web_undo_failing_at_its_write_leaves_nothing(
    databases, tmp_path, monkeypatch
):
    h = Harness(databases, tmp_path)
    seed_dictionary(h.database)
    h.fabric.append([thread("record", tags=["Alpha"])])
    client, headers = web(h)
    made = client.post(
        "/api/threads/record/tags", json={"add": ["Beta"]}, headers=headers
    ).json()
    url = f"/api/corrections/{made['thread_id']}/undo"
    before = rows(h.database)
    with monkeypatch.context() as patch:
        fail_after(patch, FabricStore, "web_edit")
        assert client.post(url, headers=headers).status_code == 500
    assert rows(h.database) == before
    assert client.post(url, headers=headers).status_code == 200


def test_a_web_tag_edit_that_created_an_entry_and_then_found_fabric_busy_can_be_retried(
    databases, tmp_path, monkeypatch
):
    h = Harness(databases, tmp_path)
    seed_dictionary(h.database)
    h.fabric.append([thread("record", tags=["Alpha"])])
    client, headers = web(h)
    real = FabricStore.web_edit
    attempts: list[int] = []

    def busy_once(self: FabricStore, build: Any) -> Any:
        if not attempts:
            attempts.append(1)
            raise StoreBusy("fabric is busy")
        return real(self, build)

    monkeypatch.setattr(FabricStore, "web_edit", busy_once)
    body = {"add": ["Delta"], "kinds": {"Delta": "project"}}
    busy = client.post("/api/threads/record/tags", json=body, headers=headers)
    assert busy.status_code == 503 and busy.headers["retry-after"] == "1"
    retry = client.post("/api/threads/record/tags", json=body, headers=headers)
    assert retry.status_code == 200, retry.text
    assert "Delta" in names(h.database)


# ---- concurrency ---------------------------------------------------------------


def test_phone_and_web_edits_of_one_dictionary_at_once_all_finish(databases, tmp_path):
    h = Harness(databases, tmp_path)
    seed_dictionary(h.database)
    h.fabric.append([thread("one", tags=["Alpha"]), thread("two", tags=["Alpha"])])
    phone = h.pair("edit")
    browser, token = web(h)
    calls: list[Callable[[], Any]] = [
        lambda: h.client.post(
            f"{PHONE}/edits/dictionary/alias-add",
            json={"client_id": "alias-phone-01", "entry": "Alpha", "alias": "PH"},
            headers=phone,
        ),
        lambda: browser.post(
            "/api/dictionary/aliases",
            json={"entry": "Alpha", "alias": "WB"},
            headers=token,
        ),
        lambda: h.client.post(
            f"{PHONE}/edits/tags",
            json={"client_id": "tags-phone-01", "thread_ids": ["one"], "add": ["Beta"]},
            headers=phone,
        ),
        lambda: browser.post(
            "/api/threads/two/tags", json={"add": ["Beta"]}, headers=token
        ),
    ]
    answers: list[int] = []

    def call(index: int) -> None:
        answers.append(calls[index]().status_code)

    with holding(h.database.url, "context"):
        workers = [threading.Thread(target=call, args=(i,)) for i in range(4)]
        for worker in workers:
            worker.start()
        time.sleep(0.3)  # all four are now queued behind the held lock
    for worker in workers:
        worker.join(30)
    assert sorted(answers) == [200, 200, 200, 200]
    assert {"PH", "WB"} <= set(aliases(h.database, "Alpha"))
    assert len(corrections(h.fabric)) == 2
