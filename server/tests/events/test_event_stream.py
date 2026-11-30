"""Subscribers receive every committed event once, in order, and can resume.

Events are numbered in commit order without gaps. A subscriber is woken by
``NOTIFY`` when a Unit of Work commits and never sees events of a rolled-back
one. A client reconnecting with ``Last-Event-ID: n`` receives exactly the
events after ``n``; without the header it receives only new events. The SSE
stream labels every frame with its number and sends keep-alives while idle.
"""

import asyncio
import json
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from weaver.events.feed import EventFeed
from weaver.events.outbox import Event
from weaver.events.sse import (
    KEEPALIVE,
    encode_event,
    parse_last_event_id,
    sse_response,
    sse_stream,
)


def publish(database, *subjects, topic="review.approved"):
    with database.uow() as uow:
        for subject in subjects:
            uow.publish(topic, subject_id=subject, payload={"subject": subject})


async def collect(stream, count, *, timeout=10.0):
    received = []

    async def pull():
        async for item in stream:
            if item is not None:
                received.append(item)
            if len(received) == count:
                return

    await asyncio.wait_for(pull(), timeout)
    await stream.aclose()
    return received


def test_a_subscriber_is_woken_by_a_commit_made_after_it_started(database):
    async def run():
        stream = EventFeed(database.url).follow(None, idle_timeout=0.05)
        # The first idle tick proves the subscription is listening.
        assert await asyncio.wait_for(anext(stream), 10) is None
        await asyncio.to_thread(publish, database, "r-1")
        return await collect(stream, 1)

    [event] = asyncio.run(run())

    assert (event.seq, event.topic, event.subject_id, event.payload) == (
        1,
        "review.approved",
        "r-1",
        {"subject": "r-1"},
    )


def test_a_rolled_back_unit_publishes_nothing(database):
    async def run():
        stream = EventFeed(database.url).follow(0, idle_timeout=0.05)

        def write():
            with pytest.raises(RuntimeError), database.uow() as uow:
                uow.publish("review.approved", subject_id="lost")
                raise RuntimeError("abandon")
            publish(database, "kept")

        await asyncio.to_thread(write)
        return await collect(stream, 1)

    [event] = asyncio.run(run())

    assert (event.seq, event.subject_id) == (1, "kept")


def test_resuming_after_a_seq_delivers_exactly_the_later_events_in_order(database):
    publish(database, "r-1", "r-2")
    publish(database, "r-3")
    publish(database, "r-4")

    events = asyncio.run(
        collect(EventFeed(database.url).follow(2, idle_timeout=0.05), 2)
    )

    assert [(e.seq, e.subject_id) for e in events] == [(3, "r-3"), (4, "r-4")]


def test_resuming_reads_a_backlog_larger_than_one_batch(database):
    publish(database, *[f"r-{n}" for n in range(1, 8)])

    events = asyncio.run(
        collect(EventFeed(database.url, batch_size=3).follow(0, idle_timeout=0.05), 7)
    )

    assert [e.seq for e in events] == [1, 2, 3, 4, 5, 6, 7]


def test_a_new_subscriber_without_a_seq_skips_past_events(database):
    publish(database, "old")

    async def run():
        stream = EventFeed(database.url).follow(None, idle_timeout=0.05)
        idle = await asyncio.wait_for(anext(stream), 10)
        await asyncio.to_thread(publish, database, "new")
        events = await collect(stream, 1)
        return idle, events

    idle, [event] = asyncio.run(run())

    assert idle is None
    assert (event.seq, event.subject_id) == (2, "new")


SAMPLE = Event(
    seq=7,
    topic="review.approved",
    subject_id="r-1",
    payload={"title": "주간 회의"},
    created_at=datetime(2026, 11, 30, 9, 0, tzinfo=UTC),
)


def test_an_sse_frame_carries_the_seq_as_its_id():
    frame = encode_event(SAMPLE)

    assert frame == (
        "id: 7\n"
        "event: review.approved\n"
        'data: {"created_at":"2026-11-30T09:00:00+00:00","payload":{"title":"주간 회의"},'
        '"seq":7,"subject_id":"r-1","topic":"review.approved"}\n\n'
    )
    assert json.loads(frame.split("data: ", 1)[1])["seq"] == 7


@pytest.mark.parametrize(
    ("header", "expected"), [(None, None), ("", None), (" 12 ", 12), ("0", 0)]
)
def test_last_event_id_is_a_seq_or_absent(header, expected):
    assert parse_last_event_id(header) == expected


@pytest.mark.parametrize("header", ["-1", "abc", "1.5", "٣"])
def test_an_invalid_last_event_id_is_rejected(header):
    with pytest.raises(ValueError, match="Last-Event-ID"):
        parse_last_event_id(header)


def request_with(headers):
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/events",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    return Request(scope)


def test_an_sse_request_with_an_invalid_last_event_id_is_a_bad_request(database):
    with pytest.raises(HTTPException) as raised:
        sse_response(request_with({"Last-Event-ID": "abc"}), EventFeed(database.url))

    assert raised.value.status_code == 400


def test_the_sse_stream_resumes_after_last_event_id_and_keeps_alive(database):
    publish(database, "r-1", "r-2", "r-3")
    disconnected = iter([False, True])

    async def is_disconnected():
        return next(disconnected)

    async def run():
        stream = sse_stream(
            EventFeed(database.url),
            parse_last_event_id("1"),
            keepalive_seconds=0.05,
            is_disconnected=is_disconnected,
        )
        return [frame async for frame in stream]

    frames = asyncio.run(run())

    assert [frame.split("\n", 1)[0] for frame in frames[:2]] == ["id: 2", "id: 3"]
    assert frames[2:] == [KEEPALIVE]


def test_an_sse_response_is_an_uncached_event_stream(database):
    response = sse_response(
        request_with({"Last-Event-ID": "0"}), EventFeed(database.url)
    )

    assert response.media_type == "text/event-stream"
    assert response.headers["cache-control"] == "no-cache"
