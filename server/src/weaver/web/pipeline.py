"""``GET /api/pipeline/*``: the pipeline dashboard (web app only).

The responses are ``weaver.web.pipeline_models`` (``RESPONSES``), filled by
``weaver.tracking.dashboard``. Only ``/sources/{id}/content`` carries bodies:
it requires the session token (``x-weaver-token``, the same check as the
writes) and is served with ``Cache-Control: no-store``. A ``limit`` outside
1..``PAGE_LIMIT_MAX``, an unknown ``stage``/``state`` or a cursor the list
never issued is a 422; an unknown Source, prompt or Thread is a 404.

The router is mounted on the loopback web app only; the phone app and the
tailnet listener never see it (``weaver.api.app``).
"""

from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from weaver.config import ServerConfig
from weaver.db.database import Database
from weaver.tracking.dashboard import Dashboard, InvalidCursor
from weaver.tracking.stages import Stage, StageState

from .pipeline_models import (
    PAGE_LIMIT_DEFAULT,
    PAGE_LIMIT_MAX,
    PipelineSummary,
    PromptDetail,
    PromptList,
    SourceContent,
    SourcePage,
    SourceTrace,
    ThreadDetail,
    VerdictPage,
    VerdictState,
)

Limit = Annotated[int, Query(ge=1, le=PAGE_LIMIT_MAX)]


def pipeline_router(
    config: ServerConfig,
    database: Database,
    authorize: Callable[[Request], None],
) -> APIRouter:
    """``authorize`` is the web app's session-token check (``editing``)."""
    router = APIRouter(prefix="/api/pipeline")
    view = Dashboard(database, config.time.zone)

    def page(call: Callable[[], Any]) -> Any:
        try:
            return call()
        except InvalidCursor:
            raise HTTPException(422, "Unreadable cursor.") from None

    @router.get("/summary")
    def summary() -> PipelineSummary:
        return view.summary()

    @router.get("/sources")
    def sources(
        stage: Stage | None = None,
        state: Annotated[list[StageState] | None, Query()] = None,
        cursor: str | None = None,
        limit: Limit = PAGE_LIMIT_DEFAULT,
    ) -> SourcePage:
        result: SourcePage = page(
            lambda: view.sources(
                stage=stage, states=state or (), cursor=cursor, limit=limit
            )
        )
        return result

    @router.get("/sources/{source_id}")
    def source(source_id: str) -> SourceTrace:
        found = view.source(source_id)
        if found is None:
            raise HTTPException(404, "Unknown source.")
        return found

    @router.get("/sources/{source_id}/content", dependencies=[Depends(authorize)])
    def content(source_id: str, response: Response) -> SourceContent:
        response.headers["Cache-Control"] = "no-store"
        found = view.content(source_id)
        if found is None:
            raise HTTPException(404, "Unknown source.", {"Cache-Control": "no-store"})
        return found

    @router.get("/prompts")
    def prompts() -> PromptList:
        return view.prompts()

    @router.get("/prompts/{prompt_id}")
    def prompt(prompt_id: str) -> PromptDetail:
        found = view.prompt(prompt_id)
        if found is None:
            raise HTTPException(404, "Unknown prompt.")
        return found

    @router.get("/threads/{thread_id}")
    def thread(thread_id: str) -> ThreadDetail:
        found = view.thread(thread_id)
        if found is None:
            raise HTTPException(404, "Unknown Thread.")
        return found

    @router.get("/verdicts")
    def verdicts(
        state: Annotated[list[VerdictState] | None, Query()] = None,
        cursor: str | None = None,
        limit: Limit = PAGE_LIMIT_DEFAULT,
    ) -> VerdictPage:
        result: VerdictPage = page(
            lambda: view.verdicts(states=state or (), cursor=cursor, limit=limit)
        )
        return result

    return router
