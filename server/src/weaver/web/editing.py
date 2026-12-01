"""Authenticated loopback edits, each one Unit of Work.

Every write takes the store locks it needs first (in name order), then writes
through stores on the unit: a failure at any point leaves nothing behind, and a
busy store (``StoreBusy``) answers 503 with ``Retry-After`` so the same request
can simply be sent again.
"""

import functools
import secrets
import unicodedata
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from weaver.api.limits import run_write
from weaver.archive import ArchiveIndex
from weaver.context import (
    ContextDictionary,
    DictionarySnapshot,
    EntryAlreadyExists,
    WebexPresence,
)
from weaver.db.database import Database, UnitOfWork
from weaver.fabric import FabricStore, ThreadQuery
from weaver.llm.policy import HUMAN_DICTIONARY_SOURCE
from weaver.schema import TagCorrection, Thread, ThreadDraft

from .presentation import presentation

MAX_BODY_BYTES = 65536
# Direct human dictionary edits are a proven origin, never an unknown one.
HUMAN_EDIT = (HUMAN_DICTIONARY_SOURCE,)
TagKind = Literal["project", "area", "person", "organization", "topic"]
Name = Annotated[str, Field(min_length=1, max_length=256)]


class EditRejected(HTTPException):
    """A refused edit with a stable code, shared by the web and mobile APIs."""

    def __init__(self, status_code: int, code: str, detail: str) -> None:
        super().__init__(status_code, detail)
        self.code = code


class EditRoute(APIRoute):
    """Bound write bodies before parsing and translate only edit validation failures."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def bounded(request: Request) -> Response:
            if request.method in {"POST", "PATCH", "DELETE"}:
                body = bytearray()
                async for chunk in request.stream():
                    if len(body) + len(chunk) > MAX_BODY_BYTES:
                        raise HTTPException(
                            413, "요청 본문은 64 KiB를 넘을 수 없습니다."
                        )
                    body.extend(chunk)

                async def receive() -> dict[str, Any]:
                    return {
                        "type": "http.request",
                        "body": bytes(body),
                        "more_body": False,
                    }

                request = Request(request.scope, receive)
                try:
                    return await handler(request)
                except EntryAlreadyExists as error:
                    raise HTTPException(
                        422, f"이미 등록된 항목: {error.name}"
                    ) from None
                except ValueError:
                    raise HTTPException(
                        422,
                        "사전 편집 값을 확인하세요. 이름 또는 별칭이 충돌할 수 있습니다.",
                    ) from None
            return await handler(request)

        return bounded


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TagEdit(Input):
    add: list[Name] = Field(default_factory=list, max_length=100)
    remove: list[Name] = Field(default_factory=list, max_length=100)
    kinds: dict[Name, TagKind] = Field(default_factory=dict, max_length=100)


class BatchTagEdit(TagEdit):
    thread_ids: list[Name] = Field(min_length=1, max_length=500)


class DismissPair(Input):
    a: Name
    b: Name


class EntryEdit(Input):
    entry: Name
    name: Name | None = None
    kind: TagKind | None = None


class AliasEdit(Input):
    entry: Name
    alias: Name


class MergeEdit(Input):
    entry: Name
    target: Name
    kind: TagKind | None = None


def dictionary_snapshot(database: Database | UnitOfWork) -> DictionarySnapshot:
    return ContextDictionary(database, archive=None).snapshot()


def canonical_threads(
    database: Database | UnitOfWork, rows: list[Thread]
) -> list[Thread]:
    return canonicalize(dictionary_snapshot(database), rows)


def canonicalize(dictionary: DictionarySnapshot, rows: list[Thread]) -> list[Thread]:
    """Rows with tags and counterparts resolved to canonical dictionary names."""
    return [
        t.model_copy(
            update={
                "counterpart": (
                    entry.name
                    if t.counterpart and (entry := dictionary.resolve(t.counterpart))
                    else t.counterpart
                ),
                "tags": list(
                    dict.fromkeys(
                        entry.name if (entry := dictionary.resolve(tag)) else tag
                        for tag in t.tags
                    )
                ),
            }
        )
        for t in rows
    ]


def apply_tags(
    database: Database | UnitOfWork,
    ids: list[str],
    edit: TagEdit,
    *,
    archive: WebexPresence | None,
    new_id: Callable[[str], str] | None = None,
    now: datetime | None = None,
) -> dict[str, object]:
    """Correct tags of fact Threads; history Threads are rejected.

    ``new_id`` (target thread ID to correction ID) and ``now`` make the written
    corrections reproducible, so a mobile retry replays the same rows.
    """
    skipped: list[dict[str, str]] = []
    if any(not name.strip() for name in edit.add + edit.remove):
        raise EditRejected(422, "empty_tag", "태그 이름은 비어 있을 수 없습니다.")
    fabric = FabricStore(database)

    def targets_in(rows: list[Thread]) -> list[Thread]:
        by_id = {row.thread_id: row for row in rows}
        targets = []
        for id_ in dict.fromkeys(ids):
            target = by_id.get(id_)
            if target is None:
                raise EditRejected(
                    404, "thread_not_found", f"Thread를 찾을 수 없습니다: {id_}"
                )
            if presentation(target) == "history":
                raise EditRejected(
                    422,
                    "history_thread_readonly",
                    f"이력 Thread의 태그는 편집할 수 없습니다: {id_}",
                )
            targets.append(target)
        return targets

    # Validate and create missing dictionary entries before Fabric's write
    # transaction: ``build`` runs under its lock and calls no other store.
    targets = targets_in(fabric.entries(ThreadQuery(include_executions=True)))
    snapshot = dictionary_snapshot(database)

    def resolve(name: str) -> str:
        entry = snapshot.resolve(name)
        return entry.name if entry else unicodedata.normalize("NFC", name)

    if set(map(resolve, edit.add)) & set(map(resolve, edit.remove)):
        raise EditRejected(
            422,
            "tag_add_remove_conflict",
            "같은 태그를 동시에 추가하고 삭제할 수 없습니다.",
        )
    needed = {
        name
        for name in edit.add
        if any(
            resolve(name) not in {resolve(tag) for tag in target.tags}
            for target in targets
        )
    }
    for name in edit.add:
        existing = snapshot.resolve(name)
        if name in edit.kinds and existing:
            raise EditRejected(
                422,
                "entry_exists",
                f"이미 등록된 항목: {existing.name} ({existing.kind}) — 사전을 새로 불러오세요.",
            )
        if name in needed and existing is None and name not in edit.kinds:
            raise EditRejected(
                422, "kind_required", f"새 태그에는 종류가 필요합니다: {name}"
            )
    missing = [name for name in needed if snapshot.resolve(name) is None]
    if missing:
        dictionary = ContextDictionary(database, archive=archive)
        for name in missing:
            dictionary.add_entry(
                name,
                edit.kinds[name],
                human_edited=True,
                require_new=True,
                source_ids=HUMAN_EDIT,
            )
    snapshot = dictionary_snapshot(database)

    def build(rows: list[Thread], marked: set[str]) -> list[ThreadDraft]:
        drafts = []
        for target in targets_in(rows):
            effective = {resolve(tag) for tag in target.tags}
            additions = list(
                dict.fromkeys(
                    resolve(name) for name in edit.add if resolve(name) not in effective
                )
            )
            removing = set(map(resolve, edit.remove)) & effective
            removals = [name for name in target.tags if resolve(name) in removing]
            if not additions and not removals:
                skipped.append(
                    {
                        "thread_id": target.thread_id,
                        "reason": "이미 같은 태그 상태입니다.",
                    }
                )
                continue
            stamp = now or datetime.now(UTC)
            drafts.append(
                ThreadDraft(
                    thread_id=new_id(target.thread_id)
                    if new_id
                    else "thr_" + uuid4().hex,
                    kind="태그정정",
                    content="웹에서 태그 정정",
                    occurred_at=stamp,
                    recorded_at=stamp,
                    tags=[],
                    field=None,
                    value=None,
                    source_id=target.source_id,
                    actor="human",
                    direction=None,
                    resolves=None,
                    retracts=None,
                    correction=TagCorrection(
                        target=target.thread_id, add=additions, remove=removals
                    ),
                )
            )
        return drafts

    corrections = fabric.web_edit(build)
    return {
        "corrections": corrections,
        "changed": len(corrections),
        "skipped": len(skipped),
        "skipped_threads": skipped,
    }


def edit_entry(
    database: Database | UnitOfWork,
    edit: EntryEdit,
    *,
    archive: WebexPresence | None,
) -> dict[str, str]:
    entry = dictionary_snapshot(database).resolve(edit.entry)
    if entry is None:
        raise EditRejected(404, "entry_not_found", "사전 항목을 찾을 수 없습니다.")
    # Keep each request to one public, atomic dictionary transaction.
    if (edit.name is None) == (edit.kind is None):
        raise EditRejected(
            422, "one_change_required", "이름 또는 종류 중 하나만 변경하세요."
        )
    dictionary = ContextDictionary(database, archive=archive)
    if edit.name is not None:
        entry = dictionary.rename(edit.entry, edit.name, source_ids=HUMAN_EDIT)
    elif edit.kind is not None:
        entry = dictionary.set_kind(edit.entry, edit.kind, source_ids=HUMAN_EDIT)
    return {"name": entry.name}


def add_alias(
    database: Database | UnitOfWork,
    edit: AliasEdit,
    *,
    archive: WebexPresence | None,
) -> dict[str, str]:
    dictionary = ContextDictionary(database, archive=archive)
    return {
        "name": dictionary.add_alias(edit.entry, edit.alias, source_ids=HUMAN_EDIT).name
    }


def remove_alias(
    database: Database | UnitOfWork,
    edit: AliasEdit,
    *,
    archive: WebexPresence | None,
) -> dict[str, str]:
    dictionary = ContextDictionary(database, archive=archive)
    return {
        "name": dictionary.remove_alias(
            edit.entry, edit.alias, source_ids=HUMAN_EDIT
        ).name
    }


def merge(
    database: Database | UnitOfWork,
    edit: MergeEdit,
    *,
    archive: WebexPresence | None,
) -> dict[str, str]:
    dictionary = ContextDictionary(database, archive=archive)
    snapshot = dictionary.snapshot()
    source, target = snapshot.resolve(edit.entry), snapshot.resolve(edit.target)
    if source and target and source.kind != target.kind and edit.kind is None:
        raise EditRejected(
            422,
            "kind_choice_required",
            "종류가 다른 항목은 합친 뒤의 종류를 직접 선택하세요.",
        )
    return {
        "name": dictionary.merge(
            edit.entry, edit.target, kind=edit.kind, source_ids=HUMAN_EDIT
        ).name
    }


def dictionary_entries(database: Database | UnitOfWork) -> list[dict[str, object]]:
    """Dictionary entries with usage counts, shared by the web and phone APIs."""
    dictionary = dictionary_snapshot(database)
    rows = FabricStore(database).entries(ThreadQuery(include_executions=True))
    retracted = {t.retracts for t in rows if t.retracts}
    counts: dict[str, int] = {}
    latest: dict[str, datetime] = {}
    for thread in rows:
        if (
            thread.thread_id in retracted
            or thread.retracts
            or thread.kind in ("태그정정", "거절", "실행")
        ):
            continue
        names = {
            e.name if (e := dictionary.resolve(tag)) else tag for tag in thread.tags
        }
        for name in names:
            counts[name] = counts.get(name, 0) + 1
            latest[name] = max(latest.get(name, thread.occurred_at), thread.occurred_at)
    return [
        {
            "name": e.name,
            "kind": e.kind,
            "aliases": list(e.aliases),
            "human_edited": e.human_edited,
            "archived": e.archived,
            "promoted": e.promoted,
            "usage_count": counts.get(e.name, 0),
            "last_used_at": latest[e.name].isoformat() if e.name in latest else None,
        }
        for e in dictionary.entries
    ]


def loopback_source(request: Request) -> bool:
    """Whether the request's ``Origin`` (else ``Referer``) is this loopback
    server itself (or the local development proxy in front of it)."""
    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    source = origin if origin is not None else referer
    try:
        parsed = urlsplit(source or "")
        expected = urlsplit(str(request.base_url))
        # Next's development rewrite replaces Host and supplies the original
        # loopback authority in X-Forwarded-Host. Never allow a remote origin,
        # even with forwarding headers; the independent secret is mandatory.
        authorities = {expected.netloc}
        forwarded = request.headers.get("x-forwarded-host")
        if forwarded:
            proxy = urlsplit(f"{expected.scheme}://{forwarded}")
            if (
                proxy.hostname in ("127.0.0.1", "localhost", "::1")
                and proxy.netloc == forwarded
                and proxy.username is None
                and proxy.password is None
            ):
                authorities.add(forwarded)
        valid_origin = (
            parsed.scheme in ("http", "https")
            and parsed.hostname in ("127.0.0.1", "localhost", "::1")
            and parsed.scheme == expected.scheme
            and parsed.netloc in authorities
            and parsed.username is None
            and parsed.password is None
            and (
                origin is None
                or (
                    parsed.path in ("", "/")
                    and not parsed.query
                    and not parsed.fragment
                )
            )
        )
    except ValueError:
        valid_origin = False
    return valid_origin


def in_write_budget[**P, R](function: Callable[P, R]) -> Callable[P, Awaitable[R]]:
    """Run a synchronous write route on a thread from the write budget
    (``weaver.api.limits``), so writes waiting for store locks never take the
    threads and connections that reads need."""

    @functools.wraps(function)
    async def run(*args: P.args, **kwargs: P.kwargs) -> R:
        result: R = await run_write(functools.partial(function, *args, **kwargs))
        return result

    return run


#: Store locks of each web write.
TAG_LOCKS = ("context", "fabric")
UNDO_LOCKS = ("fabric",)
DICTIONARY_LOCKS = ("context",)


def session_check(token: str) -> Callable[[Request], None]:
    """The dependency of routes that need the page's session token: the
    ``x-weaver-token`` header must be ``token`` and the request must come
    from this loopback origin (``loopback_source``); 403 otherwise."""

    def authorize(request: Request) -> None:
        supplied = request.headers.get("x-weaver-token", "")
        if (
            not supplied.isascii()
            or not secrets.compare_digest(supplied, token)
            or not loopback_source(request)
        ):
            raise HTTPException(
                403, "유효한 세션 토큰과 같은 loopback 출처가 필요합니다."
            )

    return authorize


def editing_router(
    database: Database, *, archive: bool = True, token: str | None = None
) -> APIRouter:
    """``archive=False`` gives dictionary writes no archive binding (unknown
    lineage is then treated as possibly Webex, fail-closed). ``token`` is the
    session token ``/api/session`` hands out (a new one when omitted); other
    routers that need it share it through ``session_check``."""
    router = APIRouter(route_class=EditRoute)
    token = token or secrets.token_urlsafe(32)

    @contextmanager
    def unit(*locks: str) -> Iterator[tuple[UnitOfWork, WebexPresence | None]]:
        with database.uow() as uow:
            uow.lock_stores(*locks)
            yield uow, ArchiveIndex(uow) if archive else None

    writes = [Depends(session_check(token))]

    @router.get("/api/session")
    def session() -> JSONResponse:
        return JSONResponse({"token": token}, headers={"Cache-Control": "no-store"})

    @router.get("/api/dictionary")
    def entries() -> list[dict[str, object]]:
        return dictionary_entries(database)

    @router.post("/api/threads/tags/batch", dependencies=writes)
    @in_write_budget
    def batch_tags(edit: BatchTagEdit) -> dict[str, object]:
        with unit(*TAG_LOCKS) as (uow, webex):
            return apply_tags(uow, edit.thread_ids, edit, archive=webex)

    @router.post("/api/threads/{thread_id}/tags", dependencies=writes)
    @in_write_budget
    def edit_tags(thread_id: str, edit: TagEdit) -> Thread:
        with unit(*TAG_LOCKS) as (uow, webex):
            result = apply_tags(uow, [thread_id], edit, archive=webex)
            corrections = result["corrections"]
            assert isinstance(corrections, list)
            if corrections:
                correction = corrections[0]
                assert isinstance(correction, Thread)
                return correction
            rows = FabricStore(uow).entries(ThreadQuery(include_executions=True))
            return canonical_threads(
                uow, [next(t for t in rows if t.thread_id == thread_id)]
            )[0]

    @router.post("/api/corrections/{thread_id}/undo", dependencies=writes)
    @in_write_budget
    def undo_tags(thread_id: str) -> Thread:
        previous: Thread | None = None

        def build(rows: list[Thread], marked: set[str]) -> list[ThreadDraft]:
            nonlocal previous
            target = next((t for t in rows if t.thread_id == thread_id), None)
            if target is None:
                raise HTTPException(404, "태그 정정을 찾을 수 없습니다.")
            if thread_id not in marked:
                raise HTTPException(
                    422, "웹 태그 편집기로 만든 정정만 되돌릴 수 있습니다."
                )
            previous = next((t for t in rows if t.retracts == thread_id), None)
            if previous:
                return []
            now = datetime.now(UTC)
            return [
                ThreadDraft(
                    thread_id="thr_" + uuid4().hex,
                    kind="기록",
                    content="웹 태그 정정 되돌리기",
                    occurred_at=now,
                    recorded_at=now,
                    tags=[],
                    field=None,
                    value=None,
                    source_id=target.source_id,
                    actor="human",
                    direction=None,
                    resolves=None,
                    retracts=thread_id,
                    correction=None,
                )
            ]

        with unit(*UNDO_LOCKS) as (uow, _webex):
            result = FabricStore(uow).web_edit(build)
        if previous:
            return previous
        return result[0]

    @router.get("/api/dictionary/dismissed")
    def dismissed() -> list[tuple[str, str]]:
        return ContextDictionary(database, archive=None).dismissed_pairs()

    @router.post("/api/dictionary/dismissed", dependencies=writes)
    @in_write_budget
    def dismiss(edit: DismissPair) -> dict[str, bool]:
        with unit(*DICTIONARY_LOCKS) as (uow, webex):
            ContextDictionary(uow, archive=webex).dismiss_pair(edit.a, edit.b)
        return {"dismissed": True}

    @router.patch("/api/dictionary", dependencies=writes)
    @in_write_budget
    def patch_entry(edit: EntryEdit) -> dict[str, str]:
        with unit(*DICTIONARY_LOCKS) as (uow, webex):
            return edit_entry(uow, edit, archive=webex)

    @router.post("/api/dictionary/aliases", dependencies=writes)
    @in_write_budget
    def post_alias(edit: AliasEdit) -> dict[str, str]:
        with unit(*DICTIONARY_LOCKS) as (uow, webex):
            return add_alias(uow, edit, archive=webex)

    @router.delete("/api/dictionary/aliases", dependencies=writes)
    @in_write_budget
    def delete_alias(edit: AliasEdit) -> dict[str, str]:
        with unit(*DICTIONARY_LOCKS) as (uow, webex):
            return remove_alias(uow, edit, archive=webex)

    @router.post("/api/dictionary/merge", dependencies=writes)
    @in_write_budget
    def post_merge(edit: MergeEdit) -> dict[str, str]:
        with unit(*DICTIONARY_LOCKS) as (uow, webex):
            return merge(uow, edit, archive=webex)

    return router
