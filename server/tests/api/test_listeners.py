"""Each listener of ``weaver api`` reaches only what it is for.

The tailnet listener serves only ``/mobile/v1`` to authenticated phones: the
web UI, its ``/api`` routes (the pipeline dashboard included), the event
stream and static files do not exist there. The web UI listener serves ``/api`` and the UI to loopback peers only;
the phone routes (the phone's change stream included) do not exist there. The
collector listener accepts only capture uploads with a registered capture
credential. What a listener reaches
is fixed when it is built, so a forged Host header or an unusual path spelling
changes nothing.

One ``weaver api`` process runs all listeners. A signal stops all of them:
requests in flight finish, open event streams do not hold up the stop, and the
process exits 0. If any listener cannot start (its port is in use) nothing
starts and the process exits non-zero. Without ``[mobile] bind`` the web UI and
the collector listener run alone.
"""

import asyncio
import os
import queue
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from server.tests.mobile.helpers import CAP, Harness, thread

from weaver.api.app import Api, build_api
from weaver.api.serve import Listener, serve
from weaver.db.store import lock
from weaver.mobile.store import MobileStore
from weaver.mobile.tls import ensure_certificates
from weaver.shepherd.registry import Registry

UI_TEXT = b"WEAVER UI PAGE"
TAILNET = ("127.0.0.1", 8787)
COLLECTOR = ("127.0.0.1", 8788)
PHONE_PEER = ("100.108.10.0", 40000)


def static_dir(root: Path) -> Path:
    static = root / "export"
    static.mkdir()
    (static / "index.html").write_bytes(UI_TEXT)
    (static / "404.html").write_bytes(UI_TEXT + b" not found")
    return static


def collector_token(store: MobileStore, root: Path) -> str:
    token_file = root / "secrets" / "courier.token"
    Registry(store).register("local", token_file)
    return token_file.read_text().strip()


async def _call(
    app: Any,
    path: str,
    *,
    host: str,
    client: tuple[str, int],
    server: tuple[str, int],
    token: str | None = None,
    method: str = "GET",
) -> tuple[int, bytes]:
    """One request exactly as a socket would deliver it (no path cleanup)."""
    headers = [(b"host", host.encode())]
    if token is not None:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "client": client,
        "server": server,
    }
    sent: list[dict[str, Any]] = []
    delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()  # the client stays connected
        raise AssertionError("unreachable")

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    body = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    return status, body


def call(app: Any, path: str, **kwargs: Any) -> tuple[int, bytes]:
    return asyncio.run(_call(app, path, **kwargs))


@pytest.fixture
def setup(databases, tmp_path) -> tuple[Harness, Api, str, str]:
    h = Harness(databases, tmp_path)
    api = build_api(
        h.config, h.database, static_dir=static_dir(tmp_path), store=h.store
    )
    phone = h.pair("read", "capture", "review")["Authorization"].split()[1]
    return h, api, phone, collector_token(h.store, tmp_path)


# ---- what each entry point reaches ---------------------------------------------

WEB_PATHS = [
    "/api/threads",
    "/api/events",
    "/api/session",
    "/api/pipeline/summary",
    "/api/pipeline/sources",
    "/api/pipeline/sources/src_01ARZ3NDEKTSV4RRFFQ69G5FAV/content",
    "/",
    "/index.html",
]
FORGED_PHONE_PATHS = [
    "/mobile/v1/../index.html",
    "/mobile/v1/../api/threads",
    "/mobile/v1/%2e%2e/api/session",
    "/mobile/v1//api/events",
]


@pytest.mark.parametrize("path", WEB_PATHS)
@pytest.mark.parametrize("host", ["127.0.0.1:8787", "127.0.0.1:8765", "localhost"])
def test_the_tailnet_listener_has_no_web_routes_or_files(setup, path, host):
    h, api, phone, _ = setup
    status, body = call(
        api.tailnet(h.whois),
        path,
        host=host,
        client=PHONE_PEER,
        server=TAILNET,
        token=phone,
    )
    assert status == 404 and UI_TEXT not in body


@pytest.mark.parametrize("path", FORGED_PHONE_PATHS)
def test_a_phone_path_spelled_to_escape_never_reaches_the_web_ui(setup, path):
    h, api, phone, _ = setup
    status, body = call(
        api.tailnet(h.whois),
        path,
        host="127.0.0.1:8787",
        client=PHONE_PEER,
        server=TAILNET,
        token=phone,
    )
    assert status == 404 and UI_TEXT not in body
    assert body == b'{"code":"not_found","retryable":false}'


def test_the_tailnet_listener_serves_authenticated_phones(setup):
    h, api, phone, _ = setup
    tailnet = api.tailnet(h.whois)
    ok, _ = call(
        tailnet,
        "/mobile/v1/capabilities",
        host="127.0.0.1:8787",
        client=PHONE_PEER,
        server=TAILNET,
        token=phone,
    )
    assert ok == 200
    forged, _ = call(
        tailnet,
        "/mobile/v1/capabilities",
        host="127.0.0.1:8765",
        client=PHONE_PEER,
        server=TAILNET,
        token=phone,
    )
    assert forged == 400


@pytest.mark.parametrize(
    "path",
    [
        "/mobile/v1/capabilities",
        "/mobile/v1",
        "/mobile/v1/read/now",
        "/mobile/v1/events",
    ],
)
@pytest.mark.parametrize("host", ["127.0.0.1:8765", "127.0.0.1:8787"])
def test_the_ui_listener_has_no_phone_routes(setup, path, host):
    _, api, phone, _ = setup
    status, body = call(
        api.ui(),
        path,
        host=host,
        client=("127.0.0.1", 50000),
        server=("127.0.0.1", 8765),
        token=phone,
    )
    assert status == 404 and b"capabilities" not in body and b"server_id" not in body


def test_the_ui_listener_serves_loopback_peers_only(setup):
    _, api, _, _ = setup
    ui = api.ui()
    for peer, expected in ((("127.0.0.1", 1), 200), (("::1", 1), 200)):
        status, body = call(
            ui, "/", host="127.0.0.1:8765", client=peer, server=("127.0.0.1", 8765)
        )
        assert (status, body) == (expected, UI_TEXT)
    status, _ = call(
        ui,
        "/api/session",
        host="127.0.0.1:8765",
        client=PHONE_PEER,
        server=("127.0.0.1", 8765),
    )
    assert status == 403
    status, _ = call(  # the web app's own TrustedHost check stays
        ui,
        "/api/session",
        host="evil.example",
        client=("127.0.0.1", 1),
        server=("127.0.0.1", 8765),
    )
    assert status == 400


@pytest.mark.parametrize("path", [*WEB_PATHS, *FORGED_PHONE_PATHS[:2]])
def test_the_collector_listener_has_no_web_routes(setup, path):
    _, api, _, capture = setup
    status, body = call(
        api.collector(COLLECTOR),
        path,
        host="127.0.0.1:8788",
        client=("127.0.0.1", 40000),
        server=COLLECTOR,
        token=capture,
    )
    assert status in (403, 404) and UI_TEXT not in body


def test_the_collector_listener_accepts_capture_routes_only(setup):
    _, api, phone, capture = setup
    collector = api.collector(COLLECTOR)
    receipt = f"/mobile/v1/captures/{CAP}/receipt"
    local = {"host": "127.0.0.1:8788", "client": ("127.0.0.1", 1), "server": COLLECTOR}
    assert call(collector, receipt, token=capture, **local)[0] == 404  # not stored
    assert call(collector, "/mobile/v1/capabilities", token=capture, **local) == (
        403,
        b'{"code": "scope_denied", "retryable": false}',
    )
    assert call(collector, receipt, token=phone, **local)[0] == 403
    forged = {**local, "host": "127.0.0.1:8787"}
    assert call(collector, receipt, token=capture, **forged)[0] == 400


def test_the_collector_listener_has_no_phone_event_stream(setup):
    _, api, _, capture = setup
    local = {"host": "127.0.0.1:8788", "client": ("127.0.0.1", 1), "server": COLLECTOR}
    assert call(
        api.collector(COLLECTOR), "/mobile/v1/events", token=capture, **local
    ) == (
        403,
        b'{"code": "scope_denied", "retryable": false}',
    )


# ---- real sockets, one process --------------------------------------------------


def free_port() -> int:
    """A port for a child process to bind (it may be taken again meanwhile;
    in-process listeners use ``bound()`` instead)."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def bound() -> tuple[socket.socket, int]:
    """A socket already bound to a free loopback port, and that port."""
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    return sock, int(sock.getsockname()[1])


def ui_listener(api: Api) -> Listener:
    sock, port = bound()
    return Listener("ui", api.ui(), "127.0.0.1", port, sock=sock)


def wait_listening(port: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return
        except OSError:
            time.sleep(0.05)
    raise AssertionError(f"port {port} never answered")


def refused(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
    except OSError:
        return True
    return False


class Frames:
    """An SSE stream read on its own thread, frame by frame."""

    def __init__(self, url: str, headers: dict[str, str] | None = None) -> None:
        self.frames: queue.Queue[str | None] = queue.Queue()
        self.status: int | None = None
        self.opened = threading.Event()
        self.thread = threading.Thread(target=self._read, args=(url, headers or {}))
        self.thread.start()
        assert self.opened.wait(10)

    def _read(self, url: str, headers: dict[str, str]) -> None:
        try:
            with httpx.stream("GET", url, headers=headers, timeout=20) as response:
                self.status = response.status_code
                self.opened.set()
                frame: list[str] = []
                for line in response.iter_lines():
                    if line:
                        frame.append(line)
                    elif frame:
                        self.frames.put("\n".join(frame))
                        frame = []
        except httpx.HTTPError:
            pass
        finally:
            self.opened.set()
            self.frames.put(None)  # the stream ended

    def subscribed(self) -> None:
        """Wait for the first keep-alive: the subscription is now listening."""
        frame = self.frames.get(timeout=10)
        assert frame is not None and frame.startswith(":"), frame

    def next_event(self) -> str:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            frame = self.frames.get(timeout=10)
            assert frame is not None, "stream ended"
            if not frame.startswith(":"):
                return frame
        raise AssertionError("no event arrived")


def publish(database: Any, subject: str) -> None:
    with database.uow() as uow:
        uow.publish("review.approved", subject_id=subject, payload={"s": subject})


def listen_connections(database: Any) -> int:
    with database.connection() as conn:
        row = conn.execute(
            "SELECT count(*) AS n FROM pg_stat_activity"
            " WHERE datname = current_database() AND pid <> pg_backend_pid()"
            " AND query LIKE '%outbox_event%'"
        ).fetchone()
    assert row is not None
    return int(row["n"])


@contextmanager
def running(listeners: list[Listener], stopping: threading.Event) -> Iterator[None]:
    """``serve`` on its own thread (no signal handlers there), stopped on exit."""
    outcome: list[bool] = []
    runner = threading.Thread(target=lambda: outcome.append(serve(listeners, stopping)))
    runner.start()
    try:
        for listener in listeners:
            wait_listening(listener.port)
        yield
    finally:
        stopping.set()
        runner.join(15)
    assert not runner.is_alive() and outcome == [True]


def test_three_listeners_on_real_sockets_are_isolated_and_stop_together(
    databases, tmp_path
):
    h = Harness(databases, tmp_path)
    phone = h.pair("read", "capture")
    capture = collector_token(h.store, tmp_path)
    tls = ensure_certificates(tmp_path / "tls", "127.0.0.1")
    (tailnet_sock, tailnet), (ui_sock, ui) = bound(), bound()
    collector_sock, collector = bound()
    stopping = threading.Event()
    api = build_api(
        h.config,
        h.database,
        static_dir=static_dir(tmp_path),
        store=h.store,
        stopping=stopping,
        keepalive_seconds=0.2,
    )
    listeners = [
        Listener(
            "tailnet",
            api.tailnet(h.whois, ("127.0.0.1", tailnet)),
            "127.0.0.1",
            tailnet,
            ssl_certfile=str(tls.server_cert),
            ssl_keyfile=str(tls.server_key),
            sock=tailnet_sock,
        ),
        Listener("ui", api.ui(), "127.0.0.1", ui, sock=ui_sock),
        Listener(
            "collector",
            api.collector(("127.0.0.1", collector)),
            "127.0.0.1",
            collector,
            sock=collector_sock,
        ),
    ]
    trusted = ssl.create_default_context(cafile=str(tls.ca_cert))
    with running(listeners, stopping):
        https = f"https://127.0.0.1:{tailnet}"
        assert (
            httpx.get(
                f"{https}/mobile/v1/capabilities", headers=phone, verify=trusted
            ).status_code
            == 200
        )
        for path in ("/api/threads", "/api/events", "/"):
            response = httpx.get(f"{https}{path}", headers=phone, verify=trusted)
            assert response.status_code == 404 and UI_TEXT not in response.content
        with pytest.raises(httpx.HTTPError):  # plain HTTP gets nothing there
            httpx.get(f"http://127.0.0.1:{tailnet}/mobile/v1/capabilities")
        local = f"http://127.0.0.1:{ui}"
        assert httpx.get(f"{local}/").content == UI_TEXT
        assert httpx.get(f"{local}/api/session").status_code == 200
        assert (
            httpx.get(f"{local}/mobile/v1/capabilities", headers=phone).status_code
            == 404
        )
        loop = f"http://127.0.0.1:{collector}"
        assert httpx.get(f"{loop}/api/threads").status_code == 404
        token = {"Authorization": f"Bearer {capture}"}
        assert (
            httpx.get(
                f"{loop}/mobile/v1/captures/{CAP}/receipt", headers=token
            ).status_code
            == 404
        )
        assert httpx.get(f"{loop}/mobile/v1/read/now", headers=token).status_code == 403
        stream = Frames(f"{local}/api/events")
        assert stream.status == 200
    # The open event stream ended and did not hold up the stop.
    stream.thread.join(5)
    assert not stream.thread.is_alive()
    assert refused(tailnet) and refused(ui) and refused(collector)


def test_the_event_stream_delivers_resumes_and_releases_its_connection(
    databases, tmp_path
):
    h = Harness(databases, tmp_path)
    stopping = threading.Event()
    api = build_api(
        h.config,
        h.database,
        store=h.store,
        stopping=stopping,
        keepalive_seconds=0.2,
    )
    listener = ui_listener(api)
    port = listener.port
    with running([listener], stopping):
        url = f"http://127.0.0.1:{port}/api/events"
        baseline = listen_connections(h.database)
        stream = Frames(url)
        stream.subscribed()
        publish(h.database, "first")
        first = stream.next_event()
        assert "event: review.approved" in first and '"subject_id":"first"' in first
        seq = first.splitlines()[0].removeprefix("id: ")
        publish(h.database, "second")
        assert '"subject_id":"second"' in stream.next_event()
        resumed = Frames(url, {"Last-Event-ID": seq})
        assert '"subject_id":"second"' in resumed.next_event()
    for reader in (stream, resumed):
        reader.thread.join(5)
        assert not reader.thread.is_alive()
    deadline = time.monotonic() + 5
    while listen_connections(h.database) > baseline and time.monotonic() < deadline:
        time.sleep(0.05)
    assert listen_connections(h.database) == baseline


def test_a_subscriber_that_disconnects_releases_its_listen_connection(
    databases, tmp_path
):
    h = Harness(databases, tmp_path)
    stopping = threading.Event()
    api = build_api(
        h.config,
        h.database,
        store=h.store,
        stopping=stopping,
        keepalive_seconds=0.2,
    )
    listener = ui_listener(api)
    port = listener.port
    with running([listener], stopping):
        baseline = listen_connections(h.database)
        with httpx.stream("GET", f"http://127.0.0.1:{port}/api/events") as response:
            assert response.status_code == 200
            deadline = time.monotonic() + 5
            while listen_connections(h.database) == baseline:
                assert time.monotonic() < deadline
                time.sleep(0.05)
        deadline = time.monotonic() + 5
        while listen_connections(h.database) > baseline:
            assert time.monotonic() < deadline, "LISTEN connection left open"
            time.sleep(0.05)


# ---- the weaver api process -----------------------------------------------------


def api_config(
    root: Path, tailnet: int, collector: int, *, mobile: bool = True
) -> Path:
    path = root / "server.toml"
    lines = [f'{name}_root = "{name}"' for name in ("archive", "vault", "state", "log")]
    if mobile:
        lines += [
            "[mobile]",
            'bind = "127.0.0.1"',
            f"port = {tailnet}",
            'whois = "cli"',
            f'tailscale_cli = "{root / "no-tailscale"}"',
        ]
    lines += ["[shepherds.courier]", f"port = {collector}"]
    path.write_text("\n".join(lines) + "\n")
    for name in ("archive", "vault", "state", "log"):
        (root / name).mkdir(exist_ok=True, mode=0o700)
    return path


def start_api(
    root: Path, database_url: str, config: Path, web_port: int, static: Path
) -> subprocess.Popen[bytes]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("WEAVER_")}
    env["WEAVER_DATABASE_URL"] = database_url
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "weaver.app",
            "api",
            "--config",
            str(config),
            "--web-port",
            str(web_port),
            "--static-dir",
            str(static),
            "--no-console",
        ],
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def test_weaver_api_stops_on_sigterm_after_finishing_a_request_in_flight(
    database, tmp_path
):
    from weaver.fabric import FabricStore

    FabricStore(database).append([thread("record", tags=["Alpha"])])
    tailnet, web_port, collector = free_port(), free_port(), free_port()
    config = api_config(tmp_path, tailnet, collector)
    process = start_api(tmp_path, database.url, config, web_port, static_dir(tmp_path))
    try:
        for port in (tailnet, web_port, collector):
            wait_listening(port, timeout=30)
        local = f"http://127.0.0.1:{web_port}"
        assert httpx.get(f"{local}/").content == UI_TEXT
        assert httpx.get(f"{local}/mobile/v1/capabilities").status_code == 404
        tls = tmp_path / "state" / "mobile" / "tls" / "ca.pem"
        trusted = ssl.create_default_context(cafile=str(tls))
        phone = httpx.get(f"https://127.0.0.1:{tailnet}/api/session", verify=trusted)
        assert phone.status_code == 404
        assert httpx.get(f"http://127.0.0.1:{collector}/api/session").status_code == 404
        token = httpx.get(f"{local}/api/session").json()["token"]
        stream = Frames(f"{local}/api/events")
        answers: list[httpx.Response] = []
        with database.uow() as writer:  # a writer holding Fabric's store lock
            lock(writer.conn, "fabric")
            edit = threading.Thread(
                target=lambda: answers.append(
                    httpx.post(
                        f"{local}/api/threads/record/tags",
                        json={"add": ["Beta"], "kinds": {"Beta": "person"}},
                        headers={"X-Weaver-Token": token, "Origin": local},
                        timeout=30,
                    )
                )
            )
            edit.start()
            time.sleep(0.5)  # the edit now waits for the lock inside its unit
            process.send_signal(signal.SIGTERM)
            time.sleep(0.5)
            assert process.poll() is None  # still finishing the edit
        edit.join(15)
        assert answers and answers[0].status_code == 200
        assert process.wait(15) == 0
        stream.thread.join(5)
        assert not stream.thread.is_alive()
        assert refused(tailnet) and refused(web_port) and refused(collector)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(5)


def test_weaver_api_starts_nothing_when_a_port_is_taken(database, tmp_path):
    taken, collector = bound()
    tailnet, web_port = free_port(), free_port()
    config = api_config(tmp_path, tailnet, collector)
    with taken:
        taken.listen()
        process = start_api(
            tmp_path, database.url, config, web_port, static_dir(tmp_path)
        )
        try:
            assert process.wait(30) == 1
        finally:
            if process.poll() is None:
                process.kill()
        stderr = process.stderr.read().decode() if process.stderr else ""
    assert "collector listener" in stderr and "nothing was started" in stderr
    assert refused(tailnet) and refused(web_port)


def test_without_a_phone_bind_the_api_serves_the_ui_and_collector(database, tmp_path):
    _, web_port, collector = free_port(), free_port(), free_port()
    config = api_config(tmp_path, 0, collector, mobile=False)
    process = start_api(tmp_path, database.url, config, web_port, static_dir(tmp_path))
    try:
        wait_listening(web_port, timeout=30)
        wait_listening(collector, timeout=30)
        assert httpx.get(f"http://127.0.0.1:{web_port}/").content == UI_TEXT
        process.send_signal(signal.SIGINT)
        assert process.wait(15) == 0
        log = (tmp_path / "log" / "weaver-api.log").read_text()
        assert "phone listener disabled" in log
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(5)
