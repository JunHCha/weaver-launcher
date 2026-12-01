"""``GET /mobile/v1/events``: a signal to read ``/changes`` again (SSE).

The stream carries no data of its own. Every frame that is not a keep-alive
comment is exactly ``event: changed`` with ``data: {}`` and no ``id``: the
position stays in the ``/changes`` cursor, so there is nothing to resume and
no outbox ``seq``, topic, identifier or text ever reaches the phone.

- One ``changed`` is sent as soon as the stream is listening for changes
  (whatever changed while the phone was not connected; at the latest after
  ``ready_seconds`` even if the database cannot be reached), then one
  whenever something the change feed shows may have changed, at most one per
  ``bundle_seconds``: a burst of changes within that time is one frame.
- A keep-alive comment (``: keep-alive``) every ``keepalive_seconds`` while
  idle, as the web UI's stream does.
- The stream ends normally after ``lifetime_seconds``; the phone reconnects
  and authenticates again. The token is checked only when the stream opens:
  a phone revoked meanwhile keeps its open stream until its lifetime ends
  (it carries no data, only the moments something changed) and is refused
  when it reconnects. It also ends within ``STOP_POLL_SECONDS`` of the server starting to stop, when
  the same phone opens a newer stream, or when the client goes away.

What counts as a change: a committed outbox event whose topic is in
``PHONE_TOPICS``, a store write committed by this process in
``PHONE_STORES`` (``weaver.api.app`` pokes the hub), and a reconnection of
the hub's LISTEN connection (see ``weaver.events.hub``). Writes of other
processes that publish no such event (the worker's Action derivation, alert
detection, Wiki compilation, pipeline retries) are seen at the phone's next
periodic ``/changes``.
"""

import asyncio
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from weaver.events.hub import ChangeHub, Subscription
from weaver.events.sse import KEEPALIVE, STOP_POLL_SECONDS
from weaver.work.collect import SOURCE_COLLECTED
from weaver.work.reviews import REVIEW_APPLIED, REVIEW_DECIDED
from weaver.work.sources import REVIEW_CREATED, SOURCE_INTERPRETED

CHANGED = "event: changed\ndata: {}\n\n"

#: Outbox topics after which ``/changes`` may differ: review packages and their
#: stage, pipeline progress, and the Fabric head (an applied verdict).
#: ``stage.changed`` is announced for every pipeline stage transition once the
#: dashboard work publishes it (``weaver.events.topics``).
PHONE_TOPICS = frozenset(
    {
        SOURCE_COLLECTED,
        SOURCE_INTERPRETED,
        REVIEW_CREATED,
        REVIEW_DECIDED,
        REVIEW_APPLIED,
        "stage.changed",
    }
)
#: Stores whose writes in the api process change what ``/changes`` shows
#: (``FeedProducer.reconcile``): Fabric head, Actions, alerts, pipeline
#: progress, review packages, Wiki pages. ``mobile`` is left out on purpose:
#: ``/changes`` itself writes it while reconciling.
PHONE_STORES = (
    "action_outbox",
    "alert",
    "fabric",
    "pipeline",
    "summary",
    "wiki",
)


@dataclass(frozen=True)
class PhoneStreams:
    """Limits of the phone change streams of one api process."""

    #: Open streams in all (one per device).
    capacity: int = 4
    lifetime_seconds: float = 600.0
    bundle_seconds: float = 1.0
    keepalive_seconds: float = 15.0
    #: How long the first frame waits for the hub to be listening.
    ready_seconds: float = 5.0
    #: ``Retry-After`` of the 503 when every place is taken.
    retry_after_seconds: int = 5
    #: How much longer than its lifetime a place may stay taken before the
    #: hub takes it back (a request that never started streaming).
    abandoned_margin_seconds: float = 60.0

    @property
    def abandoned_after_seconds(self) -> float:
        return self.lifetime_seconds + self.abandoned_margin_seconds


async def _wait(
    subscription: Subscription, timeout: float, stopping: threading.Event | None
) -> bool:
    """Wait for a wake-up up to ``timeout``; checks ``stopping`` meanwhile."""
    deadline = time.monotonic() + timeout
    while True:
        if stopping is not None and stopping.is_set():
            return False
        left = deadline - time.monotonic()
        if left <= 0:
            return subscription.woken
        step = left if stopping is None else min(left, STOP_POLL_SECONDS)
        if await subscription.wait(step):
            return True


async def change_frames(
    subscription: Subscription,
    limits: PhoneStreams,
    *,
    stopping: threading.Event | None = None,
    is_disconnected: Callable[[], Awaitable[bool]] | None = None,
) -> AsyncIterator[str]:
    """The frames of one stream, until its lifetime, a stop or a newer stream."""
    started = time.monotonic()
    end = started + limits.lifetime_seconds
    # The first wake-up says the hub listens: nothing after this frame is missed.
    await _wait(
        subscription, min(limits.ready_seconds, limits.lifetime_seconds), stopping
    )
    if subscription.closed or (stopping is not None and stopping.is_set()):
        return
    subscription.clear()
    yield CHANGED
    sent = time.monotonic()

    def over() -> bool:
        return (
            subscription.closed
            or (stopping is not None and stopping.is_set())
            or time.monotonic() >= end
        )

    while not over():
        wait = min(limits.keepalive_seconds, end - time.monotonic())
        if await _wait(subscription, max(wait, 0.0), stopping):
            if over():
                return
            # Bundle: at most one frame per bundle_seconds.
            hold = sent + limits.bundle_seconds - time.monotonic()
            if hold > 0:
                await _sleep(min(hold, end - time.monotonic()), stopping)
                if over():
                    return
            subscription.clear()
            yield CHANGED
            sent = time.monotonic()
            continue
        if over():
            return
        if is_disconnected is not None and await is_disconnected():
            return
        yield KEEPALIVE


async def _sleep(seconds: float, stopping: threading.Event | None) -> None:
    deadline = time.monotonic() + seconds
    while (left := deadline - time.monotonic()) > 0:
        if stopping is not None and stopping.is_set():
            return
        await asyncio.sleep(min(left, STOP_POLL_SECONDS))


class ChangeStream(StreamingResponse):
    """The phone's change stream; its hub place is given back however it ends."""

    def __init__(
        self,
        hub: ChangeHub,
        subscription: Subscription,
        content: AsyncIterator[str],
    ) -> None:
        super().__init__(
            content,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )
        self._hub = hub
        self._subscription = subscription

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._hub.leave(self._subscription)
