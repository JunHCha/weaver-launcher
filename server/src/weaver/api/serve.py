"""Run several uvicorn servers (one per listener) in one event loop.

TLS is a per-``uvicorn.Config`` setting, so the tailnet HTTPS listener and the
loopback HTTP listeners are separate ``uvicorn.Server`` objects. With uvicorn
0.54 (``server/uv.lock``) this needs three things the single-server
``uvicorn.run`` does not:

- ``Server.serve`` replaces the process's SIGINT/SIGTERM handlers with its own
  (``capture_signals``), restores the previous ones when it returns and then
  re-raises the captured signal. Several servers in one loop would overwrite
  each other's handlers and re-raise the signal after the first one stopped.
  ``_Server`` turns that off; the process installs one handler that stops
  every server, and a second signal forces the exit.
- A port in use (or an unassigned tailnet address) makes ``Server.startup``
  log and ``sys.exit(3)`` inside the event loop, after the other servers may
  already be listening. All sockets are therefore bound before any server
  starts; a failure closes them and raises ``ListenerError``, so nothing ever
  runs half started.
- Shutdown waits for in-flight responses with no time limit
  (``timeout_graceful_shutdown`` is None), which an open event stream would
  never finish. Streams watch the same ``stopping`` flag and end first.

When any server stops for another reason, the others are stopped too and the
process reports the failure.
"""

import asyncio
import logging
import signal
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

import uvicorn
from starlette.types import ASGIApp

from weaver.api.limits import limit_read_threads

logger = logging.getLogger("weaver.api")
BACKLOG = 128


class ListenerError(RuntimeError):
    """A listener could not be prepared (address unavailable, port in use)."""


@dataclass(frozen=True)
class Listener:
    name: str
    app: ASGIApp
    host: str
    port: int
    ssl_certfile: str | None = None
    ssl_keyfile: str | None = None
    #: An already bound socket to serve on instead of binding host:port.
    sock: socket.socket | None = field(default=None, compare=False)

    @property
    def address(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        scheme = "https" if self.ssl_certfile else "http"
        return f"{scheme}://{host}:{self.port}"


class _Server(uvicorn.Server):
    """A uvicorn server that leaves signals to the process and stops with it."""

    def __init__(self, config: uvicorn.Config, stopping: threading.Event) -> None:
        super().__init__(config)
        self.stopping = stopping

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield

    async def on_tick(self, counter: int) -> bool:
        if self.stopping.is_set():
            self.should_exit = True
        return await super().on_tick(counter)


def _config(listener: Listener) -> uvicorn.Config:
    return uvicorn.Config(
        listener.app,
        host=listener.host,
        port=listener.port,
        ssl_certfile=listener.ssl_certfile,
        ssl_keyfile=listener.ssl_keyfile,
        lifespan="off",
        proxy_headers=False,
        server_header=False,
        access_log=False,
        log_level="warning",
        ws="none",
        backlog=BACKLOG,
    )


def bind(listener: Listener) -> socket.socket:
    """A bound socket for ``listener``; ``ListenerError`` names what failed."""
    if listener.sock is not None:
        return listener.sock
    family = socket.AF_INET6 if ":" in listener.host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((listener.host, listener.port))
    except OSError as error:
        sock.close()
        reason = error.strerror or type(error).__name__
        raise ListenerError(
            f"{listener.name} listener {listener.address}: {reason}"
        ) from None
    return sock


def serve(listeners: list[Listener], stopping: threading.Event) -> bool:
    """Serve until a signal (or ``stopping``) arrives; False if a server failed.

    Raises ``ListenerError`` before serving anything when a listener cannot be
    prepared.
    """
    configs = [_config(listener) for listener in listeners]
    for listener, config in zip(listeners, configs, strict=True):
        try:
            config.load()  # TLS files are read here
        except (OSError, ValueError) as error:
            raise ListenerError(
                f"{listener.name} listener {listener.address}: {type(error).__name__}"
            ) from None
    sockets: list[socket.socket] = []
    try:
        for listener in listeners:
            sockets.append(bind(listener))
    except ListenerError:
        for sock in sockets:
            sock.close()
        raise
    servers = [_Server(config, stopping) for config in configs]
    return asyncio.run(_serve_all(listeners, servers, sockets, stopping))


async def _serve_all(
    listeners: list[Listener],
    servers: list[_Server],
    sockets: list[socket.socket],
    stopping: threading.Event,
) -> bool:
    loop = asyncio.get_running_loop()
    limit_read_threads()  # see weaver.api.limits: reads keep threads and connections
    healthy = True

    def stop() -> None:
        stopping.set()
        for server in servers:
            server.should_exit = True

    def on_signal() -> None:
        if stopping.is_set():
            for server in servers:  # a second signal: stop waiting for requests
                server.force_exit = True
        stop()

    on_main = threading.current_thread() is threading.main_thread()
    if on_main:
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(signum, on_signal)

    async def run(listener: Listener, server: _Server, sock: socket.socket) -> None:
        nonlocal healthy
        try:
            await server.serve(sockets=[sock])
        except asyncio.CancelledError:
            raise
        except BaseException as error:  # uvicorn exits with SystemExit
            healthy = False
            logger.error("%s listener failed: %s", listener.name, type(error).__name__)
        finally:
            if not stopping.is_set():
                healthy = False
                logger.error("%s listener ended unexpectedly", listener.name)
            stop()

    for listener in listeners:
        logger.info("%s listener on %s", listener.name, listener.address)
    try:
        await asyncio.gather(
            *(
                run(listener, server, sock)
                for listener, server, sock in zip(
                    listeners, servers, sockets, strict=True
                )
            )
        )
    finally:
        if on_main:
            for signum in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(signum)
        for sock in sockets:
            sock.close()
    return healthy
