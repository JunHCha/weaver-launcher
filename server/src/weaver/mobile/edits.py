"""Tag and dictionary edits for the phone, reusing the web edit functions.

The rules (history Threads are read-only, mention/alias handling, atomic
dictionary transactions) live in ``weaver.web.editing``; this module adds the
client-ID journal that makes a retried request return the original result.

Each edit is one Unit of Work: the journal row, every domain write and the
operation's result commit together or not at all, under the store locks the
edit names (taken first, in name order). A refused edit rolls that unit back
and records the refusal (operation ``failed``) in a short second unit, so a
retry with the same ``client_id`` answers the same refusal. A busy store
(``StoreBusy``) leaves nothing behind and the same request can be sent again.
"""

import hashlib
import json
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Any

from fastapi import HTTPException
from pydantic import BaseModel, Field

from weaver.archive import ArchiveIndex
from weaver.context import EntryAlreadyExists, WebexPresence
from weaver.db.database import Database, UnitOfWork
from weaver.db.store import StoreBusy
from weaver.fabric import FabricStore, ThreadQuery
from weaver.web.editing import (
    AliasEdit,
    BatchTagEdit,
    EditRejected,
    EntryEdit,
    MergeEdit,
    add_alias,
    apply_tags,
    edit_entry,
    merge,
    remove_alias,
)

from .errors import ApiError
from .store import MobileStore, Operation, OperationKind, canonical, content_hash

ClientId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")]
#: Store locks of each edit family besides ``mobile`` (the journal).
TAG_LOCKS = ("context", "fabric")
DICTIONARY_LOCKS = ("context",)

#: ``run(uow, operation)`` does the domain writes and returns the result body.
Run = Callable[[UnitOfWork, Operation], dict[str, object]]

_KINDS: dict[str, OperationKind] = {
    "requests": "request_edit",
    "feedback": "feedback_edit",
    "tags": "tag_edit",
    "dictionary": "dictionary_edit",
}


class MobileTagEdit(BatchTagEdit):
    client_id: ClientId


class MobileEntryEdit(EntryEdit):
    client_id: ClientId


class MobileAliasEdit(AliasEdit):
    client_id: ClientId


class MobileMergeEdit(MergeEdit):
    client_id: ClientId


class EditService:
    def __init__(self, database: Database, *, archive: bool = True) -> None:
        """``archive=False`` gives the dictionary no archive binding (unknown
        lineage is then treated as possibly Webex, fail-closed)."""
        self.database = database
        self.archive = archive

    def webex(self, uow: UnitOfWork) -> WebexPresence | None:
        """The archive index on the unit's own connection."""
        return ArchiveIndex(uow) if self.archive else None

    @staticmethod
    def _journal(
        store: MobileStore,
        device_id: str,
        kind: str,
        name: str,
        body: BaseModel,
        client_id: str,
    ) -> tuple[Operation, str]:
        payload = body.model_dump(mode="json", exclude={"client_id"})
        digest = content_hash(canonical({"op": name, "body": payload}))
        operation, _ = store.enqueue(
            _KINDS[kind],
            device_id,
            client_id,
            digest,
            name,
            None,
            json.dumps(payload),
        )
        return operation, digest

    def _apply(
        self,
        device_id: str,
        kind: str,
        name: str,
        body: BaseModel,
        client_id: str,
        locks: tuple[str, ...],
        run: Run,
    ) -> tuple[Operation, bool]:
        """Journal, apply and finish one edit in a single Unit of Work."""
        answer: tuple[Operation, bool] | ApiError
        try:
            with self.database.uow() as uow:
                uow.lock_stores("mobile", *locks)
                store = MobileStore(uow)
                operation, digest = self._journal(
                    store, device_id, kind, name, body, client_id
                )
                if operation.content_hash != digest:
                    answer = ApiError(409, "client_id_conflict")
                elif operation.status == "applied":
                    answer = (operation, True)
                elif operation.status == "failed":
                    answer = ApiError(
                        int(operation.result or 422), operation.error or "edit_failed"
                    )
                else:
                    result = run(uow, operation)
                    store.update_operation(
                        operation.operation_id,
                        "applied",
                        result=json.dumps(result, ensure_ascii=False),
                        drop_payload=True,
                    )
                    done = store.operation(operation.operation_id)
                    assert done is not None
                    answer = (done, False)
        except StoreBusy:
            # Another writer holds a store: nothing was written, so the same
            # client_id can simply be sent again.
            raise ApiError(503, "dictionary_busy", retryable=True) from None
        except EditRejected as error:
            self._refuse(
                device_id, kind, name, body, client_id, error.status_code, error.code
            )
            raise ApiError(error.status_code, error.code) from None
        except HTTPException as error:
            raise ApiError(error.status_code, "edit_failed") from None
        except (ValueError, EntryAlreadyExists):
            self._refuse(device_id, kind, name, body, client_id, 422, "invalid_edit")
            raise ApiError(422, "invalid_edit") from None
        if isinstance(answer, ApiError):
            raise answer
        return answer

    def _refuse(
        self,
        device_id: str,
        kind: str,
        name: str,
        body: BaseModel,
        client_id: str,
        status: int,
        code: str,
    ) -> None:
        """Record a refused edit so the same client_id answers the same refusal."""
        try:
            with self.database.uow() as uow:
                uow.lock_stores("mobile")
                store = MobileStore(uow)
                operation, digest = self._journal(
                    store, device_id, kind, name, body, client_id
                )
                # A concurrent copy of this request may have finished it first.
                if operation.content_hash == digest and operation.status == "queued":
                    store.update_operation(
                        operation.operation_id,
                        "failed",
                        error=code,
                        result=str(status),
                        drop_payload=True,
                    )
        except StoreBusy:
            raise ApiError(503, "dictionary_busy", retryable=True) from None

    def tags(self, device_id: str, edit: MobileTagEdit) -> tuple[Operation, bool]:
        def new_id(target: str) -> str:
            digest = hashlib.sha256(f"{edit.client_id}:{target}".encode()).hexdigest()
            return "thr_" + digest[:32]

        def run(uow: UnitOfWork, operation: Operation) -> dict[str, object]:
            plain = BatchTagEdit(**edit.model_dump(exclude={"client_id"}))
            result = apply_tags(
                uow,
                plain.thread_ids,
                plain,
                archive=self.webex(uow),
                new_id=new_id,
                now=datetime.fromisoformat(operation.created_at),
            )
            # Rows an earlier attempt already wrote (an unfinished operation
            # imported from the old server) are reported by their IDs.
            existing = {
                t.thread_id
                for t in FabricStore(uow).entries(ThreadQuery(include_executions=True))
            }
            targets = list(dict.fromkeys(plain.thread_ids))
            made = [new_id(t) for t in targets if new_id(t) in existing]
            skipped = [
                s
                for s in result["skipped_threads"]  # type: ignore[attr-defined]
                if new_id(s["thread_id"]) not in existing
            ]
            return {
                "correction_ids": made,
                "changed": len(made),
                "skipped": len(skipped),
                "skipped_threads": skipped,
            }

        return self._apply(
            device_id, "tags", "tags", edit, edit.client_id, TAG_LOCKS, run
        )

    def dictionary(
        self, device_id: str, name: str, edit: BaseModel, client_id: str
    ) -> tuple[Operation, bool]:
        raw: dict[str, Any] = edit.model_dump(exclude={"client_id"})

        def run(uow: UnitOfWork, _operation: Operation) -> dict[str, object]:
            archive = self.webex(uow)
            if name in ("rename", "kind"):
                return dict(edit_entry(uow, EntryEdit(**raw), archive=archive))
            if name == "alias-add":
                return dict(add_alias(uow, AliasEdit(**raw), archive=archive))
            if name == "alias-remove":
                return dict(remove_alias(uow, AliasEdit(**raw), archive=archive))
            return dict(merge(uow, MergeEdit(**raw), archive=archive))

        return self._apply(
            device_id, "dictionary", name, edit, client_id, DICTIONARY_LOCKS, run
        )
