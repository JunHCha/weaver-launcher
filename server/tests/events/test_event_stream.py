"""Subscribers receive every committed event once, in order, and can resume.

Events are numbered in commit order without gaps or duplicates, even with
concurrent writers: a later number never becomes visible before an earlier one
whose unit has not committed yet. A subscriber is woken by
``NOTIFY`` when a Unit of Work commits and never sees events of a rolled-back
one. A client reconnecting with ``Last-Event-ID: n`` receives exactly the
events after ``n``; without the header it receives only new events. The SSE
stream labels every frame with its number and sends keep-alives while idle;
failure texts in a payload leave only as their error type.

Events older than the retention period are pruned, oldest first. A subscriber
asking for pruned events, or overtaken by pruning while behind, is told which
range is gone before it receives the next event, instead of silently missing
it; a subscriber past the pruned range notices nothing.
"""

import asyncio
import json
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from weaver.db.database import allow_nested_uow
from weaver.events.feed import EventFeed
from weaver.events.outbox import (
    Event,
    NewEvent,
    Truncated,
    append_events,
    head_seq,
    prune_events,
    pruned_through,
    read_events,
)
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


def test_a_subscriber_is_woken_by_a_commit_long_before_its_idle_timeout(database):
    async def run():
        publish(database, "r-1")
        stream = EventFeed(database.url).follow(0, idle_timeout=30)
        first = await asyncio.wait_for(anext(stream), 10)
        # The next read waits on LISTEN; only a NOTIFY can end it before 30s.
        waiting = asyncio.ensure_future(anext(stream))
        await asyncio.sleep(0.2)
        started = time.monotonic()
        await asyncio.to_thread(publish, database, "r-2")
        second = await asyncio.wait_for(waiting, 5)
        elapsed = time.monotonic() - started
        await stream.aclose()
        return first, second, elapsed

    first, second, elapsed = asyncio.run(run())

    assert (first.seq, first.subject_id) == (1, "r-1")
    assert (second.seq, second.topic, second.subject_id, second.payload) == (
        2,
        "review.approved",
        "r-2",
        {"subject": "r-2"},
    )
    assert elapsed < 5


def test_concurrent_units_publish_gapless_unique_seqs(database):
    writers = 8
    barrier = threading.Barrier(writers)
    errors: list[BaseException] = []

    def write(n: int) -> None:
        barrier.wait()
        try:
            publish(database, f"w{n}-a", f"w{n}-b")
        except BaseException as error:
            errors.append(error)

    async def run():
        stream = EventFeed(database.url).follow(0, idle_timeout=0.05)
        threads = [threading.Thread(target=write, args=(n,)) for n in range(writers)]
        for thread in threads:
            thread.start()
        received = await collect(stream, writers * 2)
        for thread in threads:
            await asyncio.to_thread(thread.join)
        return received

    received = asyncio.run(run())

    assert errors == []
    assert [e.seq for e in received] == list(range(1, writers * 2 + 1))
    # Each unit's two events are adjacent and in publish order.
    pairs = [
        (a.subject_id, b.subject_id)
        for a, b in zip(received[::2], received[1::2], strict=True)
    ]
    assert all(a.endswith("-a") and b == a[:-1] + "b" for a, b in pairs)


def test_a_later_seq_is_never_visible_before_an_earlier_uncommitted_one(database):
    later_done = threading.Event()

    def later_unit() -> None:
        publish(database, "later")
        later_done.set()

    with database.uow() as earlier:
        append_events(
            earlier.conn,
            [NewEvent("review.approved", "earlier", {})],
            earlier.clock(),
        )
        later = threading.Thread(target=later_unit)
        later.start()
        # The later unit cannot take a number until the earlier one commits.
        assert not later_done.wait(0.3)
        with allow_nested_uow(), database.connection() as conn:  # an outside reader
            assert read_events(conn, 0) == []
    later.join(timeout=10)

    with database.connection() as conn:
        assert [(e.seq, e.subject_id) for e in read_events(conn, 0)] == [
            (1, "earlier"),
            (2, "later"),
        ]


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


def test_failure_texts_never_leave_in_an_event():
    failed = Event(
        seq=8,
        topic="job.exhaustion_unhandled",
        subject_id="41",
        payload={"kind": "source.summarize", "error": "ValueError: 회의록 원문"},
        created_at=SAMPLE.created_at,
    )
    data = json.loads(encode_event(failed).split("data: ", 1)[1])
    assert data["payload"] == {"kind": "source.summarize", "error_type": "ValueError"}
    assert "회의록" not in encode_event(failed)


def test_a_stage_transition_reaches_the_stream_as_identifiers_and_states(database):
    from weaver.tracking.stages import StageRuns

    with database.uow() as uow:
        StageRuns(uow).start("src-1", "summarize")
        StageRuns(uow).failed(
            "src-1", "summarize", code="TimeoutError", detail="STREAMMARK body text"
        )
    with database.connection() as conn:
        frames = [encode_event(event) for event in read_events(conn, 0)]
    assert "STREAMMARK" not in "".join(frames)
    data = json.loads(frames[-1].split("data: ", 1)[1])
    assert (data["topic"], data["subject_id"]) == ("stage.changed", "src-1")
    assert data["payload"] == {"stage": "summarize", "state": "failed", "attempt": 1}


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


RETENTION = timedelta(days=14)


def prune(database):
    with database.uow() as uow:
        return prune_events(uow.conn, uow.clock() - RETENTION)


def published_then_pruned(database, db_clock):
    """Events 1-2 are older than the retention period and pruned; 3 is kept."""
    publish(database, "r-1", "r-2")
    db_clock.advance(days=15)
    publish(database, "r-3")
    assert prune(database) == 2


def test_pruning_deletes_only_events_older_than_the_retention(database, db_clock):
    published_then_pruned(database, db_clock)

    with database.connection() as conn:
        assert [(e.seq, e.subject_id) for e in read_events(conn, 0)] == [(3, "r-3")]
        assert (pruned_through(conn), head_seq(conn)) == (2, 3)
    assert prune(database) == 0


def test_a_subscriber_resuming_inside_the_pruned_range_is_told_the_gap(
    database, db_clock
):
    published_then_pruned(database, db_clock)

    items = asyncio.run(
        collect(EventFeed(database.url).follow(1, idle_timeout=0.05), 2)
    )

    assert items[0] == Truncated(after_seq=1, through=2)
    assert (items[1].seq, items[1].subject_id) == (3, "r-3")


def test_a_subscriber_past_the_pruned_range_gets_no_gap_signal(database, db_clock):
    published_then_pruned(database, db_clock)
    publish(database, "r-4")

    items = asyncio.run(
        collect(EventFeed(database.url).follow(2, idle_timeout=0.05), 2)
    )

    assert [(e.seq, e.subject_id) for e in items] == [(3, "r-3"), (4, "r-4")]


def test_a_subscriber_overtaken_by_pruning_is_told_the_gap(database, db_clock):
    publish(database, "r-1", "r-2", "r-3")

    async def run():
        stream = EventFeed(database.url, batch_size=1).follow(0, idle_timeout=0.05)
        first = await asyncio.wait_for(anext(stream), 10)
        db_clock.advance(days=15)
        await asyncio.to_thread(prune, database)
        await asyncio.to_thread(publish, database, "r-4")
        return first, await collect(stream, 2)

    first, (gap, event) = asyncio.run(run())

    assert first.seq == 1
    assert gap == Truncated(after_seq=1, through=3)
    assert (event.seq, event.subject_id) == (4, "r-4")


def test_the_sse_stream_announces_a_pruned_range_without_moving_the_event_id(
    database, db_clock
):
    published_then_pruned(database, db_clock)
    disconnected = iter([True])

    async def is_disconnected():
        return next(disconnected)

    async def run():
        stream = sse_stream(
            EventFeed(database.url),
            parse_last_event_id("0"),
            keepalive_seconds=0.05,
            is_disconnected=is_disconnected,
        )
        return [frame async for frame in stream]

    frames = asyncio.run(run())

    assert frames[0] == (
        'event: truncated\ndata: {"after_seq":0,"pruned_through":2}\n\n'
    )
    assert frames[1].split("\n", 1)[0] == "id: 3"
    assert len(frames) == 2
