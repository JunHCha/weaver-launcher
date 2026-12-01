"""Server-Sent Events over the outbox feed for FastAPI routes.

Each event is sent with ``id: <seq>`` so that a browser or phone reconnecting
with ``Last-Event-ID`` resumes right after the last event it received. Without
the header a stream starts at the current head (only new events). Idle streams
send a comment line as keep-alive, which also lets the server notice a
disconnected client.

When events the client asked for were pruned, the stream first sends one
``truncated`` event without an ``id`` (so ``Last-Event-ID`` is unchanged) whose
data names the gap: ``{"after_seq": n, "pruned_through": m}``. The client has
missed events ``n + 1`` to ``m`` and should reload its state.

``StoppableFeed`` ends a stream soon after its server starts shutting down
(within ``poll_seconds``), so open streams never hold up a graceful shutdown;
the client reconnects later with ``Last-Event-ID``.
"""

import json
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from typing import Protocol

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

from weaver.events.outbox import Event, Truncated

TRUNCATED = "truncated"

KEEPALIVE = ": keep-alive\n\n"


class Feed(Protocol):
    def follow(
        self, after_seq: int | None, *, idle_timeout: float
    ) -> AsyncGenerator[Event | Truncated | None]: ...


class StoppableFeed:
    """A feed whose subscriptions end once ``stopping()`` turns true.

    The inner feed is asked to wake every ``poll_seconds``; those wake-ups are
    hidden from the caller, who still sees ``None`` only after its own
    ``idle_timeout``.
    """

    def __init__(
        self,
        feed: Feed,
        stopping: Callable[[], bool],
        *,
        poll_seconds: float = 0.5,
    ) -> None:
        self.feed = feed
        self.stopping = stopping
        self.poll_seconds = poll_seconds

    async def follow(
        self, after_seq: int | None, *, idle_timeout: float
    ) -> AsyncGenerator[Event | Truncated | None]:
        poll = min(self.poll_seconds, idle_timeout)
        idle = 0.0
        async with aclosing(self.feed.follow(after_seq, idle_timeout=poll)) as events:
            async for item in events:
                if self.stopping():
                    return
                if item is None:
                    idle += poll
                    if idle < idle_timeout:
                        continue
                idle = 0.0
                yield item


def parse_last_event_id(value: str | None) -> int | None:
    """``None`` for an absent or empty header; ValueError when not a seq."""
    if value is None or value.strip() == "":
        return None
    text = value.strip()
    if not (text.isascii() and text.isdigit()):
        raise ValueError("Last-Event-ID: expected a non-negative integer")
    return int(text)


def encode_truncated(gap: Truncated) -> str:
    data = json.dumps(
        {"after_seq": gap.after_seq, "pruned_through": gap.through},
        separators=(",", ":"),
        sort_keys=True,
    )
    return f"event: {TRUNCATED}\ndata: {data}\n\n"


def encode_event(event: Event) -> str:
    data = json.dumps(
        {
            "seq": event.seq,
            "topic": event.topic,
            "subject_id": event.subject_id,
            "payload": event.payload,
            "created_at": event.created_at.isoformat(),
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return f"id: {event.seq}\nevent: {event.topic}\ndata: {data}\n\n"


async def sse_stream(
    feed: Feed,
    after_seq: int | None,
    *,
    keepalive_seconds: float,
    is_disconnected: Callable[[], Awaitable[bool]] | None = None,
) -> AsyncIterator[str]:
    """Encoded SSE frames; ends when ``is_disconnected`` reports True."""
    async with aclosing(
        feed.follow(after_seq, idle_timeout=keepalive_seconds)
    ) as events:
        async for event in events:
            if isinstance(event, Truncated):
                yield encode_truncated(event)
                continue
            if event is not None:
                yield encode_event(event)
                continue
            if is_disconnected is not None and await is_disconnected():
                return
            yield KEEPALIVE


def sse_response(
    request: Request, feed: Feed, *, keepalive_seconds: float = 15.0
) -> StreamingResponse:
    """Stream outbox events, resuming after the request's ``Last-Event-ID``."""
    try:
        after_seq = parse_last_event_id(request.headers.get("last-event-id"))
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
    return StreamingResponse(
        sse_stream(
            feed,
            after_seq,
            keepalive_seconds=keepalive_seconds,
            is_disconnected=request.is_disconnected,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
