"""The ``weaver api`` process: one pool, one application set, its listeners.

The pool has ``POOL_SIZE`` connections, split between read and write threads
(``weaver.api.limits``), and ends a transaction left idle for
``IDLE_IN_TRANSACTION_SECONDS``. Event streams use their own LISTEN connection
outside the pool. Without ``[mobile] bind`` there is no phone listener; the web
UI and the collector capture listener still run.
"""

import logging
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from weaver.api.app import LOOPBACK, Api, build_api
from weaver.api.limits import POOL_SIZE
from weaver.api.serve import Listener, ListenerError, serve

if TYPE_CHECKING:
    from weaver.config import ServerConfig
    from weaver.mobile.tls import TlsFiles
    from weaver.mobile.whois import Whois

logger = logging.getLogger("weaver.api")
IDLE_IN_TRANSACTION_SECONDS = 15.0


class ListenerConflict(ValueError):
    """Two listeners would share an address and port."""


def check_web_host(host: str) -> None:
    """The web UI listens on loopback only."""
    if host not in (*LOOPBACK, "localhost"):
        raise ListenerConflict("web host must be loopback (127.0.0.1, ::1, localhost)")


def check_web_listener(settings: "ServerConfig", host: str, port: int) -> None:
    """The web UI must not collide with the phone or collector listener."""
    check_web_host(host)
    local = settings.shepherds.courier
    if port == local.port and (host == local.bind or host == "localhost"):
        raise ListenerConflict("web port conflicts with shepherds.courier listener")
    mobile = settings.mobile
    if (
        mobile.bind is not None
        and port == mobile.port
        and (host == "localhost" or mobile.bind in (host, "0.0.0.0", "::"))
    ):
        raise ListenerConflict("web port conflicts with mobile listener")


def plan_listeners(
    settings: "ServerConfig",
    api: Api,
    *,
    web_host: str,
    web_port: int,
    whois: "Whois | None",
    tls: "TlsFiles | None",
) -> list[Listener]:
    """The listeners this configuration runs, each with its fixed entry point."""
    planned: list[Listener] = []
    mobile = settings.mobile
    if mobile.bind is not None:
        assert whois is not None and tls is not None
        planned.append(
            Listener(
                "tailnet",
                api.tailnet(whois),
                mobile.bind,
                mobile.port,
                ssl_certfile=str(tls.server_cert),
                ssl_keyfile=str(tls.server_key),
            )
        )
    host = "127.0.0.1" if web_host == "localhost" else web_host
    planned.append(Listener("ui", api.ui(), host, web_port))
    local = settings.shepherds.courier
    planned.append(Listener("collector", api.collector(), local.bind, local.port))
    return planned


def run(
    settings: "ServerConfig",
    *,
    web_host: str,
    web_port: int,
    static_dir: Path | None,
) -> int:
    """Serve until SIGTERM/SIGINT; the exit code (0 after a clean stop)."""
    import typer

    from weaver.db.cli import open_database
    from weaver.mobile.actions import finish_pending_results
    from weaver.mobile.cli import build_whois
    from weaver.mobile.tls import ensure_certificates

    tls = whois = None
    if settings.mobile.bind is None:
        logger.warning("phone listener disabled: [mobile] bind is not configured")
    else:
        tls = ensure_certificates(
            settings.state_root / "mobile" / "tls", settings.mobile.bind
        )
        whois = build_whois(settings)
    stopping = threading.Event()
    with open_database(
        settings,
        log=logger,
        max_size=POOL_SIZE,
        idle_in_transaction_timeout=IDLE_IN_TRANSACTION_SECONDS,
    ) as database:
        # Action results an older server journaled for its resident loop: one
        # pass at each start (a temporary failure waits for the next start).
        try:
            finish_pending_results(database)
        except Exception as error:
            logger.warning("pending action results: %s", type(error).__name__)
        api = build_api(settings, database, static_dir=static_dir, stopping=stopping)
        listeners = plan_listeners(
            settings,
            api,
            web_host=web_host,
            web_port=web_port,
            whois=whois,
            tls=tls,
        )
        try:
            healthy = serve(listeners, stopping)
        except ListenerError as error:
            logger.error("api not started: %s", error)
            typer.echo(f"Error: {error}; nothing was started", err=True)
            return 1
        finally:
            stopping.set()
    logger.info("api stopped")
    return 0 if healthy else 1
