"""One ``weaver api`` process stays responsive under load on any listener.

A phone upload whose disk write is slow does not stall the other listeners:
file I/O never runs on the event loop. Writes waiting for a busy store use
their own budget of threads and connections, so however many pile up, reads
and authentication still answer. Event streams are capped per process (each
holds its own database connection), refuse a page from another origin, and
give their place back when the client goes away. If authentication itself
fails (the database or tailscaled), the phone gets the API's retryable error
shape and the request goes no further.
"""

import hashlib
import threading
import time
from typing import Any

import httpx
import psycopg
import pytest
from psycopg_pool import PoolTimeout
from server.tests.api.test_listeners import (
    PHONE_PEER,
    TAILNET,
    Frames,
    bound,
    call,
    collector_token,
    listen_connections,
    running,
    ui_listener,
)
from server.tests.api.test_units_of_work import holding, seed_dictionary
from server.tests.mobile.helpers import CAP, Harness, thread

from weaver.api.app import build_api
from weaver.api.limits import POOL_SIZE, WRITE_SLOTS
from weaver.api.serve import Listener
from weaver.db.database import Database
from weaver.mobile import captures as captures_module
from weaver.mobile.api import allowed_hosts
from weaver.mobile.auth import AuthMiddleware
from weaver.mobile.store import MobileStore
from weaver.shepherd.registry import Registry


def test_a_slow_upload_write_does_not_stall_the_other_listeners(
    databases, tmp_path, monkeypatch
):
    h = Harness(databases, tmp_path)
    capture = collector_token(h.store, tmp_path)
    stopping = threading.Event()
    api = build_api(h.config, h.database, store=h.store, stopping=stopping)
    collector_sock, collector = bound()
    ui = ui_listener(api)
    listeners = [
        Listener(
            "collector",
            api.collector(("127.0.0.1", collector)),
            "127.0.0.1",
            collector,
            sock=collector_sock,
        ),
        ui,
    ]
    writing, release = threading.Event(), threading.Event()
    real = captures_module._write

    def slow_disk(descriptor: int, data: bytes, digest: Any) -> None:
        writing.set()
        release.wait(10)
        real(descriptor, data, digest)

    monkeypatch.setattr(captures_module, "_write", slow_disk)
    body = b"synthetic body"
    uploaded: list[int] = []
    with running(listeners, stopping):
        upload = threading.Thread(
            target=lambda: uploaded.append(
                httpx.put(
                    f"http://127.0.0.1:{collector}/mobile/v1/captures/{CAP}/payload",
                    content=body,
                    headers={
                        "Authorization": f"Bearer {capture}",
                        "X-Content-SHA256": hashlib.sha256(body).hexdigest(),
                    },
                    timeout=20,
                ).status_code
            )
        )
        upload.start()
        assert writing.wait(10)  # the upload is now inside its disk write
        started = time.monotonic()
        session = httpx.get(f"http://127.0.0.1:{ui.port}/api/session", timeout=5)
        assert session.status_code == 200
        assert time.monotonic() - started < 2
        release.set()
        upload.join(15)
    assert uploaded == [201]


def test_reads_answer_while_more_writes_than_the_pool_wait_for_a_store(
    databases, tmp_path
):
    h = Harness(databases, tmp_path)
    seed_dictionary(h.database)
    h.fabric.append([thread("record")])
    stopping = threading.Event()
    writers = POOL_SIZE + WRITE_SLOTS  # more than every connection of the pool
    answers: list[int] = []
    with Database(h.database.url, max_size=POOL_SIZE) as pool:
        api = build_api(h.config, pool, store=MobileStore(pool), stopping=stopping)
        ui = ui_listener(api)
        local = f"http://127.0.0.1:{ui.port}"
        with running([ui], stopping):
            token = httpx.get(f"{local}/api/session").json()["token"]
            headers = {"X-Weaver-Token": token, "Origin": local}

            def edit() -> None:
                answers.append(
                    httpx.post(
                        f"{local}/api/threads/record/tags",
                        json={"add": ["Alpha"]},
                        headers=headers,
                        timeout=40,
                    ).status_code
                )

            edits = [threading.Thread(target=edit) for _ in range(writers)]
            with holding(h.database.url, "fabric"):
                for worker in edits:
                    worker.start()
                time.sleep(0.5)  # every edit is now waiting for the lock
                started = time.monotonic()
                assert httpx.get(f"{local}/api/threads", timeout=8).status_code == 200
                assert (
                    httpx.get(f"{local}/api/dictionary", timeout=8).status_code == 200
                )
                assert time.monotonic() - started < 5
                assert answers == []  # still waiting
            for worker in edits:
                worker.join(30)
    assert answers == [200] * writers


def open_stream(url: str, headers: dict[str, str] | None = None) -> httpx.Response:
    client = httpx.Client(timeout=10)
    return client.send(client.build_request("GET", url, headers=headers), stream=True)


def test_event_subscriptions_are_capped_and_give_their_place_back(databases, tmp_path):
    h = Harness(databases, tmp_path)
    stopping = threading.Event()
    api = build_api(
        h.config,
        h.database,
        store=h.store,
        stopping=stopping,
        keepalive_seconds=0.2,
        max_subscribers=2,
    )
    ui = ui_listener(api)
    url = f"http://127.0.0.1:{ui.port}/api/events"
    with running([ui], stopping):
        baseline = listen_connections(h.database)
        kept = Frames(url)
        kept.subscribed()
        second = open_stream(url)
        assert second.status_code == 200
        refused = httpx.get(url, timeout=5)
        assert refused.status_code == 503 and refused.headers["retry-after"] == "5"
        second.close()
        deadline = time.monotonic() + 5
        while True:
            again = open_stream(url)
            if again.status_code == 200:
                break
            again.close()
            assert time.monotonic() < deadline, "the closed stream kept its place"
            time.sleep(0.1)
        again.close()
        deadline = time.monotonic() + 5
        while listen_connections(h.database) > baseline + 1:  # only `kept` is open
            assert time.monotonic() < deadline, "LISTEN connection left open"
            time.sleep(0.05)
    kept.thread.join(5)
    assert not kept.thread.is_alive()


def test_an_event_stream_refuses_a_page_from_another_origin(databases, tmp_path):
    h = Harness(databases, tmp_path)
    stopping = threading.Event()
    api = build_api(h.config, h.database, store=h.store, stopping=stopping)
    ui = ui_listener(api)
    url = f"http://127.0.0.1:{ui.port}/api/events"
    with running([ui], stopping):
        for origin in ("http://evil.example", "http://127.0.0.1:1", "null"):
            response = httpx.get(url, headers={"Origin": origin}, timeout=5)
            assert response.status_code == 403, origin
        same = open_stream(url, {"Origin": f"http://127.0.0.1:{ui.port}"})
        assert same.status_code == 200
        same.close()


@pytest.mark.parametrize(
    ("owner", "name", "error"),
    [
        (MobileStore, "device_for_token", PoolTimeout("pool exhausted")),
        (MobileStore, "device_for_token", psycopg.OperationalError("db down")),
        (Registry, "transport", psycopg.OperationalError("db down")),
    ],
)
def test_a_failing_authentication_answers_a_retryable_error_and_stops(
    databases, tmp_path, monkeypatch, caplog, owner, name, error
):
    h = Harness(databases, tmp_path)
    token = h.pair("read")["Authorization"].split()[1]
    reached: list[str] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        reached.append(scope["path"])

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(owner, name, broken)
    gate = AuthMiddleware(
        app, store=h.store, whois=h.whois, allowed_hosts=allowed_hosts(*TAILNET)
    )
    status, body = call(
        gate,
        "/mobile/v1/capabilities",
        host="127.0.0.1:8787",
        client=PHONE_PEER,
        server=TAILNET,
        token=token,
    )
    assert (status, body) == (500, b'{"code": "internal_error", "retryable": true}')
    assert reached == []
    assert type(error).__name__ in caplog.text and token not in caplog.text


def test_a_failing_whois_answers_a_retryable_error_and_stops(
    databases, tmp_path, monkeypatch
):
    h = Harness(databases, tmp_path)
    token = h.pair("read")["Authorization"].split()[1]
    reached: list[str] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        reached.append(scope["path"])

    def broken(host: str, port: int) -> None:
        raise RuntimeError("tailscaled crashed")

    monkeypatch.setattr(h.whois, "lookup", broken)
    gate = AuthMiddleware(
        app, store=h.store, whois=h.whois, allowed_hosts=allowed_hosts(*TAILNET)
    )
    status, body = call(
        gate,
        "/mobile/v1/capabilities",
        host="127.0.0.1:8787",
        client=PHONE_PEER,
        server=TAILNET,
        token=token,
    )
    assert (status, body) == (500, b'{"code": "internal_error", "retryable": true}')
    assert reached == []
