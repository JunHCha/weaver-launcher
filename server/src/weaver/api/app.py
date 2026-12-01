"""The API's routes, and the one entry point each listener gets.

``weaver api`` answers on up to three sockets. What a socket can reach is fixed
when the listener is built, never derived from the request (Host header, path
spelling or ``scope["server"]``):

``tailnet``
    Phones over Tailscale HTTPS (``[mobile] bind:port``). ``AuthMiddleware``
    in front of the phone routes: exact Host, no browser Origin, tailscaled
    whois for the real peer, then a device token bound to that node. Anything
    outside ``/mobile/v1`` is 404 before authentication.
``collector``
    The Shepherd capture listener on loopback (``[shepherds.courier]``). The
    same middleware in loopback mode: loopback peer and listener, a
    registered capture-only credential, and only the capture routes.
``ui``
    The local web UI on loopback. ``/mobile/v1`` is 404, the peer must be a
    loopback address, and the web app keeps its own TrustedHost check and
    write session token.

The phone routes and the web routes are two FastAPI applications built over
the same ``Database`` and stores. The phone's change streams
(``/mobile/v1/events``) share one ``ChangeHub`` (one LISTEN connection for all
phones); this process's own writes to the stores the change feed shows wake it
directly, through a store-write hook. They are separate on purpose: a listener
holds only the application it may serve, so no path (``/mobile/v1/../x``) can
fall through from the phone routes into the web UI's static files.
"""

import ipaddress
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI
from starlette.types import ASGIApp, Receive, Scope, Send

from weaver.archive import ArchiveStore
from weaver.config import ServerConfig
from weaver.db.database import Database, UnitOfWork
from weaver.events.hub import ChangeHub
from weaver.events.sse import Feed
from weaver.loom.summary_state import SummaryState
from weaver.mobile.api import allowed_hosts, create_phone_app
from weaver.mobile.auth import PREFIX, AuthMiddleware
from weaver.mobile.events import PHONE_STORES, PHONE_TOPICS, PhoneStreams
from weaver.mobile.store import MobileStore
from weaver.mobile.whois import Whois
from weaver.web import MAX_SUBSCRIBERS
from weaver.web import create_app as create_web_app

LOOPBACK = ("127.0.0.1", "::1")


@dataclass(frozen=True)
class Api:
    """The phone and web applications of one server, and their listeners."""

    config: ServerConfig
    store: MobileStore
    phone: FastAPI
    web: FastAPI

    def tailnet(self, whois: Whois, bind: tuple[str, int] | None = None) -> ASGIApp:
        """Phone routes behind tailnet authentication (``bind`` defaults to
        ``[mobile] bind:port``, which must be configured)."""
        if bind is None:
            if self.config.mobile.bind is None:
                raise ValueError("mobile.bind is not configured")
            bind = (self.config.mobile.bind, self.config.mobile.port)
        return AuthMiddleware(
            self.phone,
            store=self.store,
            whois=whois,
            allowed_hosts=allowed_hosts(*bind),
        )

    def collector(self, bind: tuple[str, int] | None = None) -> ASGIApp:
        """Capture routes for local collectors (``[shepherds.courier]``)."""
        if bind is None:
            local = self.config.shepherds.courier
            bind = (local.bind, local.port)
        return AuthMiddleware(
            self.phone,
            store=self.store,
            whois=None,
            allowed_hosts=allowed_hosts(*bind),
            local_bind=bind,
        )

    def ui(self) -> ASGIApp:
        """The web UI for loopback peers; the phone routes do not exist here."""
        return LoopbackUi(self.web)


def build_api(
    config: ServerConfig,
    database: Database,
    *,
    static_dir: Path | None = None,
    store: MobileStore | None = None,
    archive: ArchiveStore | None = None,
    summary: SummaryState | None = None,
    clock: Callable[[], datetime] | None = None,
    events: Feed | None = None,
    stopping: threading.Event | None = None,
    keepalive_seconds: float = 15.0,
    max_subscribers: int = MAX_SUBSCRIBERS,
    phone_streams: PhoneStreams | None = None,
) -> Api:
    """Both applications over ``database``. Setting ``stopping`` ends event
    streams (the server is shutting down). Every unit of ``database`` that
    writes the Fabric (edits, results, rejections) registers the jobs that
    follow it (``weaver.work.followups``); every unit that writes a store the
    phone's change feed shows wakes the phone change streams once committed."""
    from weaver.work.followups import install_followups

    install_followups(database)
    streams = phone_streams or PhoneStreams(keepalive_seconds=keepalive_seconds)
    hub = ChangeHub(
        database.url,
        topics=PHONE_TOPICS,
        capacity=streams.capacity,
        idle_seconds=streams.keepalive_seconds,
        abandoned_after_seconds=streams.abandoned_after_seconds,
    )

    def wake_phones(uow: UnitOfWork) -> None:
        uow.after_commit(hub.poke)

    for name in PHONE_STORES:
        database.on_write(name, wake_phones)
    store = store or MobileStore(database)
    phone = create_phone_app(
        config,
        database=database,
        store=store,
        archive=archive,
        summary=summary,
        clock=clock,
        hub=hub,
        streams=streams,
        stopping=stopping,
    )
    web = create_web_app(
        config,
        database,
        static_dir,
        events=events,
        stopping=stopping,
        keepalive_seconds=keepalive_seconds,
        max_subscribers=max_subscribers,
    )
    return Api(config=config, store=store, phone=phone, web=web)


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def _plain(send: Send, status: int, text: bytes) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"cache-control", b"no-store"),
                (b"content-length", str(len(text)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": text})


class LoopbackUi:
    """Entry of the UI listener: loopback peers only, no phone routes."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        path: str = scope["path"]
        if path == PREFIX or path.startswith(PREFIX + "/"):
            await _plain(send, 404, b"Not Found")
            return
        client = scope.get("client")
        if not client or not _is_loopback(str(client[0])):
            await _plain(send, 403, b"Forbidden")
            return
        await self.app(scope, receive, send)
