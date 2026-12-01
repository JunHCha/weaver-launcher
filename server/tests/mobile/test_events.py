"""A phone learns when to read ``/changes`` again from ``GET /mobile/v1/events``.

Only an authenticated phone with the ``read`` scope may subscribe (a capture
credential may not). The stream says nothing but ``event: changed`` with
``data: {}`` and no ``id``: no outbox number, topic, identifier or text leaves
the server. It sends one ``changed`` as soon as it listens, then one after any
change the phone's change feed shows (an outbox event of those topics, or a
write of this process to the stores the feed reads), at most one per bundle
interval, and keep-alive comments while idle; unrelated events wake nobody.

Each phone has one stream (a newer one closes the older) and at most four
phones subscribe at once; beyond that the answer is 503 with ``Retry-After``.
A stream that ends gives its place back. Streams end on their own after their
lifetime and never hold up a server stop; the token is checked when a stream
opens, so a phone revoked meanwhile keeps its open stream until its lifetime
ends and is refused when it reconnects. The first ``changed`` comes once the
hub listens, or after a short wait at the latest even if it never does. All streams share one LISTEN connection; when it is lost and
comes back, every stream is told to read again.
"""

import asyncio
import queue
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
from server.tests.api.test_listeners import bound, running

from weaver.api.app import Api, build_api
from weaver.api.serve import Listener
from weaver.events.hub import APPLICATION_NAME, Subscription
from weaver.fabric import FabricStore
from weaver.mobile.events import PhoneStreams, change_frames

from .helpers import Harness, thread

CHANGED = "event: changed\ndata: {}"
KEEPALIVE = ": keep-alive"


class Stream:
    """One phone stream read on its own thread, frame by frame."""

    def __init__(self, url: str, headers: dict[str, str]) -> None:
        self.frames: queue.Queue[str | None] = queue.Queue()
        #: Every frame received, keep-alives included.
        self.seen: list[str] = []
        self.status: int | None = None
        self.headers: dict[str, str] = {}
        self.body = b""
        self.opened = threading.Event()
        self._closing = threading.Event()
        self._client = httpx.Client(timeout=20)
        self._thread = threading.Thread(target=self._read, args=(url, headers))
        self._thread.start()
        assert self.opened.wait(10)

    def _read(self, url: str, headers: dict[str, str]) -> None:
        try:
            with self._client.stream("GET", url, headers=headers) as response:
                self.status = response.status_code
                self.headers = dict(response.headers)
                if response.status_code != 200:
                    self.body = response.read()
                self.opened.set()
                frame: list[str] = []
                for line in response.iter_lines():
                    if self._closing.is_set():
                        break  # leaving the block drops the connection
                    if line:
                        frame.append(line)
                    elif frame:
                        self.seen.append("\n".join(frame))
                        self.frames.put(self.seen[-1])
                        frame = []
        except (httpx.HTTPError, RuntimeError):
            pass  # closed from the test
        finally:
            self.opened.set()
            self.frames.put(None)

    def frame(self, timeout: float = 10) -> str | None:
        """The next frame other than a keep-alive (None: the stream ended)."""
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            assert left > 0, "no frame arrived"
            item = self.frames.get(timeout=left)
            if item != KEEPALIVE:
                return item

    def quiet_for(self, seconds: float) -> list[str]:
        """Frames other than keep-alives received within ``seconds``."""
        got: list[str] = []
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            try:
                item = self.frames.get(timeout=left)
            except queue.Empty:
                break
            if item is None:
                got.append("<end>")
                break
            if item != KEEPALIVE:
                got.append(item)
        return got

    def ended(self, timeout: float = 10) -> bool:
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            try:
                if self.frames.get(timeout=left) is None:
                    return True
            except queue.Empty:
                break
        return False

    def close(self) -> None:
        """Hang up (at the next line the server sends)."""
        self._closing.set()
        self._thread.join(10)
        self._client.close()


@contextmanager
def phone_server(
    h: Harness, streams: PhoneStreams | None = None
) -> Iterator[tuple[Api, str, threading.Event]]:
    """The tailnet entry (fake whois, plain HTTP) on a real socket."""
    stopping = threading.Event()
    sock, port = bound()
    api = build_api(
        h.config,
        h.database,
        store=h.store,
        stopping=stopping,
        phone_streams=streams
        or PhoneStreams(bundle_seconds=0.5, keepalive_seconds=0.3),
    )
    listener = Listener(
        "tailnet",
        api.tailnet(h.whois, ("127.0.0.1", port)),
        "127.0.0.1",
        port,
        sock=sock,
    )
    with running([listener], stopping):
        yield api, f"http://127.0.0.1:{port}/mobile/v1/events", stopping


def publish(h: Harness, topic: str, subject: str = "pkg_secret", **payload: Any):
    with h.database.uow() as uow:
        uow.publish(topic, subject_id=subject, payload=payload)


def hub_connections(h: Harness) -> int:
    with h.database.connection() as conn:
        row = conn.execute(
            "SELECT count(*) AS n FROM pg_stat_activity"
            " WHERE datname = current_database() AND application_name = %s",
            (APPLICATION_NAME,),
        ).fetchone()
    assert row is not None
    return int(row["n"])


def wait_until(condition: Any, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.05)


def test_a_stream_says_changed_and_nothing_else(databases, tmp_path):
    h = Harness(databases, tmp_path)
    with phone_server(h) as (_, url, _stopping):
        stream = Stream(url, h.pair("read"))
        assert stream.status == 200
        assert stream.headers["content-type"].startswith("text/event-stream")
        assert stream.headers["cache-control"] == "no-store"
        assert stream.frame() == CHANGED
        publish(
            h,
            "review.created",
            subject="pkg_secret",
            source_id="src_secret",
            error="RuntimeError: 합성 비밀 원문",
        )
        assert stream.frame() == CHANGED
        stream.close()
    assert set(stream.seen) <= {CHANGED, KEEPALIVE}
    text = "\n".join(stream.seen)
    assert "id:" not in text and "secret" not in text and "합성" not in text


def test_keep_alives_flow_while_nothing_changes(databases, tmp_path):
    h = Harness(databases, tmp_path)
    with phone_server(h) as (_, url, _stopping):
        stream = Stream(url, h.pair("read"))
        assert stream.frame() == CHANGED
        assert stream.frames.get(timeout=5) == KEEPALIVE
        stream.close()


def test_changes_close_together_are_one_frame(databases, tmp_path):
    h = Harness(databases, tmp_path)
    streams = PhoneStreams(bundle_seconds=1.0, keepalive_seconds=0.3)
    with phone_server(h, streams) as (_, url, _stopping):
        stream = Stream(url, h.pair("read"))
        assert stream.frame() == CHANGED
        first = time.monotonic()
        for index in range(5):
            publish(h, "source.interpreted", subject=f"src_{index}")
        assert stream.frame() == CHANGED
        assert time.monotonic() - first >= 0.9  # not sooner than the interval
        # The burst was answered once; nothing more is pending.
        assert stream.quiet_for(1.5) == []
        stream.close()


def test_only_changes_the_phone_feed_shows_wake_a_stream(databases, tmp_path):
    h = Harness(databases, tmp_path)
    with phone_server(h) as (_, url, _stopping):
        stream = Stream(url, h.pair("read"))
        assert stream.frame() == CHANGED
        publish(h, "job.exhaustion_unhandled", subject="7", kind="x")
        assert stream.quiet_for(1.5) == []
        publish(h, "review.applied", subject="pkg_a", action="reject")
        assert stream.frame() == CHANGED
        stream.close()


def test_a_write_in_this_process_wakes_streams_without_an_event(databases, tmp_path):
    h = Harness(databases, tmp_path)
    with phone_server(h) as (_, url, _stopping):
        stream = Stream(url, h.pair("read"))
        assert stream.frame() == CHANGED
        with h.database.uow() as uow:  # e.g. a web UI edit: no outbox event
            FabricStore(uow).append([thread("t-web")])
        assert stream.frame() == CHANGED
        stream.close()


def test_a_stream_needs_an_authenticated_phone_with_the_read_scope(databases, tmp_path):
    h = Harness(databases, tmp_path)
    with phone_server(h) as (_, url, _stopping):
        anonymous = httpx.get(url, timeout=5)
        assert (anonymous.status_code, anonymous.json()["code"]) == (
            401,
            "invalid_token",
        )
        capture_only = httpx.get(url, headers=h.pair("capture"), timeout=5)
        assert (capture_only.status_code, capture_only.json()) == (
            403,
            {"code": "scope_denied", "retryable": False},
        )


def test_capabilities_announce_the_stream(databases, tmp_path):
    h = Harness(databases, tmp_path)
    caps = h.client.get("/mobile/v1/capabilities", headers=h.pair("read")).json()
    assert caps["features"]["events"] is True


def test_one_stream_per_phone_and_four_phones_at_most(databases, tmp_path):
    h = Harness(databases, tmp_path)
    with phone_server(h) as (_, url, _stopping):
        phones = [h.pair("read", label=f"phone-{n}") for n in range(4)]
        streams = [Stream(url, headers) for headers in phones]
        assert [s.status for s in streams] == [200] * 4
        fifth = httpx.get(url, headers=h.pair("read", label="phone-5"), timeout=5)
        assert (fifth.status_code, fifth.json()) == (
            503,
            {"code": "too_many_streams", "retryable": True},
        )
        assert fifth.headers["retry-after"] == "5"
        # The same phone again: its older stream ends, the newer one is served.
        again = Stream(url, phones[0])
        assert again.status == 200 and again.frame() == CHANGED
        assert streams[0].ended()
        for stream in [again, *streams]:
            stream.close()


def test_a_stream_that_ends_gives_its_place_back(databases, tmp_path):
    h = Harness(databases, tmp_path)
    with phone_server(h, PhoneStreams(capacity=1, keepalive_seconds=0.2)) as (
        _,
        url,
        _stopping,
    ):
        first = Stream(url, h.pair("read", label="a"))
        assert first.frame() == CHANGED
        other = h.pair("read", label="b")
        assert httpx.get(url, headers=other, timeout=5).status_code == 503
        first.close()

        def served() -> bool:
            probe = Stream(url, other)
            probe.close()
            return probe.status == 200

        wait_until(served)


def test_a_revoked_phone_keeps_its_open_stream_until_its_lifetime_and_cannot_reconnect(
    databases, tmp_path
):
    h = Harness(databases, tmp_path)
    streams = PhoneStreams(lifetime_seconds=3.0, keepalive_seconds=0.3)
    with phone_server(h, streams) as (_, url, _stopping):
        headers = h.pair("read")
        stream = Stream(url, headers)
        assert stream.frame() == CHANGED
        assert h.store.revoke(h.device.device_id)
        assert "<end>" not in stream.quiet_for(0.5)
        assert stream.ended(timeout=5)
        stream.close()
        again = httpx.get(url, headers=headers, timeout=5)
        assert (again.status_code, again.json()["code"]) == (401, "token_revoked")


def test_all_streams_share_one_listen_connection_released_when_idle(
    databases, tmp_path
):
    h = Harness(databases, tmp_path)
    with phone_server(h) as (api, url, _stopping):
        streams = [Stream(url, h.pair("read", label=f"p{n}")) for n in range(3)]
        for stream in streams:
            assert stream.frame() == CHANGED
        assert hub_connections(h) == 1
        for stream in streams:
            stream.close()
        wait_until(lambda: hub_connections(h) == 0)


def test_after_the_listen_connection_comes_back_every_stream_reads_again(
    databases, tmp_path
):
    h = Harness(databases, tmp_path)
    with phone_server(h) as (_, url, _stopping):
        streams = [Stream(url, h.pair("read", label=f"p{n}")) for n in range(2)]
        for stream in streams:
            assert stream.frame() == CHANGED
        with h.database.connection() as conn:
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                " WHERE datname = current_database() AND application_name = %s",
                (APPLICATION_NAME,),
            )
        for stream in streams:
            assert stream.frame() == CHANGED
        wait_until(lambda: hub_connections(h) == 1)
        publish(h, "review.created")  # and it listens again
        for stream in streams:
            assert stream.frame() == CHANGED
            stream.close()


def test_a_server_stop_is_not_held_up_by_open_streams(databases, tmp_path):
    h = Harness(databases, tmp_path)
    started = time.monotonic()
    with phone_server(h, PhoneStreams(keepalive_seconds=30)) as (_, url, _stopping):
        stream = Stream(url, h.pair("read"))
        assert stream.frame() == CHANGED
        stopping_at = time.monotonic()
    # ``running`` asserted the server finished cleanly; the stream ended with it.
    assert stream.ended(timeout=5)
    assert time.monotonic() - stopping_at < 10
    assert time.monotonic() - started < 30
    stream.close()
    wait_until(lambda: hub_connections(h) == 0)


def test_the_first_frame_comes_after_the_ready_time_when_the_hub_never_listens():
    limits = PhoneStreams(ready_seconds=0.3, keepalive_seconds=10, lifetime_seconds=5)

    async def first() -> tuple[str, float]:
        frames = change_frames(Subscription("phone"), limits)
        started = time.monotonic()
        frame = await anext(frames)
        waited = time.monotonic() - started
        await frames.aclose()
        return frame, waited

    frame, waited = asyncio.run(first())
    assert frame.rstrip("\n") == CHANGED
    assert waited >= 0.3
