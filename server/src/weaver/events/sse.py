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

A stream given a ``stopping`` flag ends within ``STOP_POLL_SECONDS`` of it
being set (the server is shutting down), so open streams never hold up a
graceful shutdown; the client reconnects later with ``Last-Event-ID``. The flag
is watched apart from the database: the subscription itself reads the outbox
only when notified or once per keep-alive.

Failure texts never leave the server: payload fields that may carry one
(``FAILURE_FIELDS``) are replaced by ``error_type``, the error's class or code.
"""

import asyncio
import json
import re
import threading
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from typing import Any, Protocol

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from weaver.events.outbox import Event, Truncated

TRUNCATED = "truncated"

KEEPALIVE = ": keep-alive\n\n"
STOP_POLL_SECONDS = 0.25
#: Payload fields that may hold free text from a failure.
FAILURE_FIELDS = ("error", "last_error", "message", "detail")
_ERROR_TYPE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.]*)(?::|$)")

Stop = Callable[[], Awaitable[object]]


class Feed(Protocol):
    def follow(
        self, after_seq: int | None, *, idle_timeout: float, stop: Stop | None = None
    ) -> AsyncGenerator[Event | Truncated | None]: ...


def stop_when(flag: threading.Event) -> Stop:
    """An awaitable for ``flag`` (set from any thread), checked without I/O."""

    async def wait() -> None:
        while not flag.is_set():
            await asyncio.sleep(STOP_POLL_SECONDS)

    return wait


def parse_last_event_id(value: str | None) -> int | None:
    """``None`` for an absent or empty header; ValueError when not a seq."""
    if value is None or value.strip() == "":
        return None
    text = value.strip()
    if not (text.isascii() and text.isdigit()):
        raise ValueError("Last-Event-ID: expected a non-negative integer")
    return int(text)


def public_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """The payload without failure texts; each becomes its error type."""
    public = {k: v for k, v in payload.items() if k not in FAILURE_FIELDS}
    for key in FAILURE_FIELDS:
        value = payload.get(key)
        if value is None:
            continue
        match = _ERROR_TYPE.match(str(value))
        public.setdefault("error_type", match.group(1) if match else "error")
    return public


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
            "payload": public_payload(event.payload),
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
    stop: Stop | None = None,
) -> AsyncIterator[str]:
    """Encoded SSE frames; ends when ``is_disconnected`` reports True or
    ``stop`` completes."""
    async with aclosing(
        feed.follow(after_seq, idle_timeout=keepalive_seconds, stop=stop)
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


class _EventStream(StreamingResponse):
    """A streaming response that calls ``on_close`` however it ends."""

    def __init__(
        self, content: AsyncIterator[str], on_close: Callable[[], None] | None
    ) -> None:
        super().__init__(
            content,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
        self._on_close = on_close

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            if self._on_close is not None:
                self._on_close()


def sse_response(
    request: Request,
    feed: Feed,
    *,
    keepalive_seconds: float = 15.0,
    stopping: threading.Event | None = None,
    on_close: Callable[[], None] | None = None,
) -> StreamingResponse:
    """Stream outbox events, resuming after the request's ``Last-Event-ID``.

    ``on_close`` runs once the response is finished or abandoned.
    """
    try:
        after_seq = parse_last_event_id(request.headers.get("last-event-id"))
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
    return _EventStream(
        sse_stream(
            feed,
            after_seq,
            keepalive_seconds=keepalive_seconds,
            is_disconnected=request.is_disconnected,
            stop=None if stopping is None else stop_when(stopping),
        ),
        on_close,
    )
