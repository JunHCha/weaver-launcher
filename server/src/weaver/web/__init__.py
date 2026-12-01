"""Local HTTP views, authenticated human edits and the event stream.

GETs only read PostgreSQL (and log files); each write is one Unit of Work
(``weaver.web.editing``). ``GET /api/events`` streams outbox events as SSE.
``GET /api/pipeline/*`` is the pipeline dashboard (``weaver.web.pipeline``).
``weaver api`` serves this app on its loopback listener only and sets umask
077, including for files created by explicit writes.
"""

import logging
import re
import secrets
import threading
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

import anyio.to_thread
import psycopg
from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, JsonValue, ValidationError
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import Scope

from weaver.config import ServerConfig
from weaver.context import ContextDictionary
from weaver.db.database import Database
from weaver.events.feed import EventFeed
from weaver.events.sse import Feed, sse_response
from weaver.fabric import FabricStore, ThreadQuery
from weaver.fabric.requests import request_values
from weaver.fabric.state import project
from weaver.runtime.logs import log_name
from weaver.runtime.progress import PipelineJournal
from weaver.schema import PipelineItem, Thread
from weaver.tracking.sources import SourceStates

from .editing import (
    canonical_threads,
    editing_router,
    loopback_source,
    session_check,
)
from .presentation import presentation

logger = logging.getLogger(__name__)


#: Open ``/api/events`` subscriptions per process (each one LISTEN connection).
MAX_SUBSCRIBERS = 8


class Slots:
    """A counted, thread-safe number of places."""

    def __init__(self, size: int) -> None:
        self.size = size
        self.taken = 0
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            if self.taken >= self.size:
                return False
            self.taken += 1
            return True

    def give_back(self) -> None:
        with self._lock:
            self.taken = max(0, self.taken - 1)


class PresentedThread(Thread):
    """Read-only presentation metadata; never persisted in Fabric."""

    presentation: Literal["fact", "history"]
    effective_deadline: str | None = None


Stage = Literal["spinner", "loom"]
_LOG = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:,\d+)?) "
    r"(DEBUG|INFO|WARNING|ERROR|CRITICAL) ([\w.]+): (.*)$"
)
_SOURCE = re.compile(r"\bsrc_[A-Za-z0-9]+\b")


class LogLine(BaseModel):
    ts: str
    lv: str
    lg: str
    msg: str
    src: str | None


class SourceView(BaseModel):
    id: str
    kind: str
    status: str
    updated_at: str
    stage_times: dict[str, str]


def sources(
    config: ServerConfig,
    database: Database,
    stage: Stage,
    *,
    limit: int | None = 500,
) -> list[SourceView]:
    # Retry, final failure and LLM waits come from the stage rows and jobs.
    states = SourceStates(database).all()
    result = []
    for _, raw in PipelineJournal(database).payloads():
        try:
            item = PipelineItem.model_validate_json(str(raw))
        except ValidationError:
            logger.warning("invalid pipeline observation skipped")
            continue
        if item.source_type == "wiki_edit":
            continue
        if stage == "loom" and "loom" not in item.history:
            continue
        status = "처리 중"
        if stage == "spinner" and item.location != "spinner":
            status = "완료"
        elif item.status in ("done", "rejected"):
            status = "완료"
        elif item.status == "review":
            status = "검토 대기"
        elif item.status == "apply_stopped":
            status = "중지됨"
        activity = item.updated_at
        if stage == "spinner" and item.location != "spinner":
            activity = item.stage_times.get(
                "정리",
                max(
                    (v for k, v in item.stage_times.items() if k in ("수집", "전송")),
                    default=item.updated_at,
                ),
            )
        at = activity.astimezone(config.time.zone).isoformat()
        progress = states.get(item.source_id)
        if progress and (stage == "loom" or item.location == "spinner"):
            if progress.state in ("retry", "failed", "waiting_llm"):
                status = {
                    "retry": "재시도 대기",
                    "failed": "중지됨",
                    "waiting_llm": "처리 중",
                }[progress.state]
                if progress.updated_at is not None:
                    at = (
                        max(datetime.fromisoformat(at), progress.updated_at)
                        .astimezone(config.time.zone)
                        .isoformat()
                    )
        result.append(
            SourceView(
                id=item.source_id,
                kind={
                    "call": "통화",
                    "voice_memo": "음성 메모",
                    "share_text": "공유 텍스트",
                    "kakao": "공유 텍스트",
                    "webex": "Webex",
                }[item.source_type],
                status=status,
                updated_at=at,
                stage_times={
                    key: value.isoformat() for key, value in item.stage_times.items()
                },
            )
        )
    ordered = sorted(
        result, key=lambda item: datetime.fromisoformat(item.updated_at), reverse=True
    )
    return ordered if limit is None else ordered[:limit]


def _reverse_lines(path: Path) -> Iterator[str]:
    """Tail bounded chunks; do not read older rotations unless filters need them."""
    with path.open("rb") as stream:
        position = stream.seek(0, 2)
        pending = b""
        while position:
            size = min(position, 65536)
            position -= size
            stream.seek(position)
            lines = (stream.read(size) + pending).split(b"\n")
            pending = lines.pop(0)
            for line in reversed(lines):
                yield line.decode("utf-8", errors="replace").rstrip("\r")
        if pending:
            yield pending.decode("utf-8", errors="replace").rstrip("\r")


def read_logs(
    config: ServerConfig,
    component: Stage,
    level: str = "",
    source_id: str = "",
    limit: int = 500,
) -> list[LogLine]:
    result: list[LogLine] = []
    prefix = f"weaver.{component}"
    # Spinner and Loom log from the worker process (ADR-054).
    name = log_name("worker")
    for suffix in ("", ".1", ".2", ".3", ".4", ".5"):
        path = config.log_root / f"{name}{suffix}"
        if not path.is_file():
            continue
        for line in _reverse_lines(path):
            match = _LOG.match(line)
            if not match:
                continue
            ts, lv, lg, msg = match.groups()
            if lg != prefix and not lg.startswith(prefix + "."):
                continue
            if level and lv != level:
                continue
            ids = _SOURCE.findall(msg)
            if source_id and source_id not in ids:
                continue
            result.append(
                LogLine(ts=ts, lv=lv, lg=lg, msg=msg, src=ids[0] if ids else None)
            )
            if len(result) >= limit:
                return list(reversed(result))
    return list(reversed(result))


class ExportFiles(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        try:
            response = await super().get_response(path, scope)
            if response.status_code != 404:
                return response
        except HTTPException as error:
            if error.status_code != 404:
                raise
        if path == "api" or path.startswith("api/"):
            raise HTTPException(404)
        # resolve()/is_file() touch the disk: keep them off the event loop.
        page, not_found = await anyio.to_thread.run_sync(self._fallback, path)
        if page is not None:
            return FileResponse(page)
        if not_found is not None:
            return FileResponse(not_found, status_code=404)
        raise HTTPException(404)

    def _fallback(self, path: str) -> tuple[Path | None, Path | None]:
        """The exported ``<path>.html`` page, else the export's 404 page."""
        root = Path(str(self.directory)).resolve()
        page = (root / f"{path.rstrip('/')}.html").resolve()
        if not page.is_relative_to(root):
            raise HTTPException(404)
        if not Path(path).suffix and page.is_file():
            return page, None
        not_found = root / "404.html"
        return None, not_found if not_found.is_file() else None


def create_app(
    config: ServerConfig,
    database: Database,
    static_dir: Path | None = None,
    *,
    events: Feed | None = None,
    stopping: threading.Event | None = None,
    keepalive_seconds: float = 15.0,
    max_subscribers: int = MAX_SUBSCRIBERS,
) -> FastAPI:
    """``events`` defaults to the outbox feed; each subscription holds its own
    LISTEN connection outside the pool, so at most ``max_subscribers`` are
    open at once (more get 503 + ``Retry-After``). Streams end soon after
    ``stopping`` is set, so an open browser tab never holds up a shutdown."""
    feed = events or EventFeed(database.url)
    subscribers = Slots(max_subscribers)
    app = FastAPI(title="weaver", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=["127.0.0.1", "localhost", "[::1]"],
        www_redirect=False,
    )

    @app.exception_handler(psycopg.OperationalError)
    async def state_unavailable(_request: Request, _error: Exception) -> JSONResponse:
        return JSONResponse(
            {"detail": "State database is temporarily unavailable."},
            status_code=503,
            headers={"Retry-After": "1"},
        )

    def snapshot(include_executions: bool = False) -> list[Thread]:
        return [
            t.model_copy(
                update={
                    "occurred_at": t.occurred_at.astimezone(config.time.zone),
                    "recorded_at": t.recorded_at.astimezone(config.time.zone),
                }
            )
            for t in FabricStore(database).entries(
                ThreadQuery(include_executions=include_executions)
            )
        ]

    @app.get("/api/threads")
    def threads(include_executions: bool = False) -> list[PresentedThread]:
        rows = canonical_threads(database, snapshot(include_executions))
        deadlines, _ = request_values(rows)
        return [
            PresentedThread(
                **thread.model_dump(),
                presentation=presentation(thread),
                effective_deadline=deadlines.get(thread.thread_id),
            )
            for thread in rows
        ]

    @app.get("/api/tags")
    def tags() -> list[dict[str, str | bool | None]]:
        names = sorted({tag for thread in snapshot(True) for tag in thread.tags})
        dictionary = ContextDictionary(database, archive=None).snapshot()
        result: list[dict[str, str | bool | None]] = []
        for name in names:
            entry = dictionary.resolve(name)
            result.append(
                {
                    "name": name,
                    "kind": entry.kind if entry else None,
                    "archived": entry.archived if entry else False,
                }
            )
            if entry and entry.name != name and entry.name not in names:
                names.append(entry.name)
        return sorted(result, key=lambda tag: str(tag["name"] or ""))

    @app.get("/api/states")
    def states(
        tag: Annotated[list[str] | None, Query()] = None,
    ) -> dict[str, JsonValue]:
        full = canonical_threads(database, snapshot(True))
        result: dict[str, JsonValue] = {}
        for name in tag or sorted({tag for t in full for tag in t.tags}):
            state = project(name, full)
            result[name] = {
                **{
                    key: state.fields[key].value if key in state.fields else None
                    for key in ("deadline", "schedule", "status")
                },
                "assignees": [str(name) for name in sorted(state.assignees)],
                "open_requests": [t.thread_id for t in state.open_requests],
            }
        return result

    @app.get("/api/sources")
    def source_list(stage: Stage) -> list[SourceView]:
        return sources(config, database, stage)

    @app.get("/api/logs")
    def logs(
        component: Stage,
        level: str = "",
        source_id: str = "",
        limit: Annotated[int, Query(ge=1, le=5000)] = 500,
    ) -> list[LogLine]:
        return read_logs(config, component, level, source_id, limit)

    @app.get("/api/status")
    def status() -> dict[str, JsonValue]:
        result: dict[str, JsonValue] = {}
        for stage in ("spinner", "loom"):
            rows = sources(config, database, stage, limit=None)
            logs = read_logs(config, stage, limit=1)
            times = [datetime.fromisoformat(item.updated_at) for item in rows]
            times.extend(
                datetime.strptime(line.ts, "%Y-%m-%d %H:%M:%S,%f").astimezone()
                if "," in line.ts
                else datetime.strptime(line.ts, "%Y-%m-%d %H:%M:%S").astimezone()
                for line in logs
            )
            latest = max(times, default=None)
            result[stage] = {
                "last_activity": latest.astimezone(config.time.zone).isoformat()
                if latest
                else None,
                "waiting_review": sum(item.status == "검토 대기" for item in rows),
            }
        return result

    @app.get("/api/events", response_model=None)
    async def event_stream(request: Request) -> Response:
        # A page from another origin must not hold a subscription open (a
        # no-cors fetch or EventSource): same rule as the write routes.
        if "origin" in request.headers and not loopback_source(request):
            return JSONResponse(
                {"detail": "같은 loopback 출처만 구독할 수 있습니다."}, status_code=403
            )
        if not subscribers.take():
            return JSONResponse(
                {"detail": "Too many event subscriptions."},
                status_code=503,
                headers={"Retry-After": "5"},
            )
        try:
            return sse_response(
                request,
                feed,
                keepalive_seconds=keepalive_seconds,
                stopping=stopping,
                on_close=subscribers.give_back,
            )
        except BaseException:
            subscribers.give_back()
            raise

    token = secrets.token_urlsafe(32)
    app.include_router(editing_router(database, token=token))
    # Imported here: the dashboard's read model imports this package's models.
    from .pipeline import pipeline_router

    app.include_router(pipeline_router(config, database, session_check(token)))

    if static_dir is not None:
        app.mount("/", ExportFiles(directory=static_dir, html=True))
    return app
