"""Apply an executor phone's ActionResult inside the request.

One Unit of Work (store locks ``action_outbox``, ``fabric``, ``mobile``)
journals the result, appends its ``실행`` Thread, finishes the outbox entry and
marks the operation ``applied``; the 202 answer then already says ``applied``.
The same result sent again returns the same operation and changes nothing; a
different result for the same Action is a conflict. A result the outbox refuses
(the Action already finished differently) is recorded as a failed operation. If
the Fabric append fails, nothing is kept and the phone may send it again.
"""

import logging
import threading
from dataclasses import dataclass

import psycopg
from psycopg_pool import PoolTimeout
from pydantic import ValidationError

from weaver.action import ActionDispatch, ActionOutbox, ActionResultRejected
from weaver.db.database import Database, UnitOfWork
from weaver.fabric import FabricError, FabricStore
from weaver.schema import ActionResult

from .errors import ApiError
from .store import MobileStore, Operation, canonical, content_hash

logger = logging.getLogger("weaver.mobile")
RESULT_LOCKS = ("action_outbox", "fabric", "mobile")


def parse_result(action_id: str, raw: bytes) -> ActionResult:
    try:
        result = ActionResult.model_validate_json(raw)
    except ValidationError:
        raise ApiError(422, "invalid_result") from None
    if result.action_id != action_id:
        raise ApiError(422, "id_mismatch")
    return result


def report_result(
    database: Database, device_id: str, action_id: str, raw: bytes
) -> Operation:
    """Journal and apply one result; return its (normally applied) operation."""
    result = parse_result(action_id, raw)
    try:
        with database.uow() as uow:
            outcome = _report(uow, device_id, result)
    except FabricError as error:
        logger.warning("mobile action result: %s", type(error).__name__)
        raise ApiError(503, "fabric_failed", retryable=True) from None
    if isinstance(outcome, ApiError):
        raise outcome
    return outcome


def _report(
    uow: UnitOfWork, device_id: str, result: ActionResult
) -> Operation | ApiError:
    uow.lock_stores(*RESULT_LOCKS)
    store = MobileStore(uow)
    dispatch = ActionDispatch(ActionOutbox(uow), FabricStore(uow))
    if dispatch.outbox.get(result.action_id) is None:
        return ApiError(404, "unknown_action")
    digest = content_hash(canonical(result.model_dump(mode="json")))
    operation, _created = store.enqueue(
        "action_result",
        device_id,
        result.action_id,
        digest,
        result.action_id,
        None,
        result.model_dump_json(),
    )
    if operation.content_hash != digest:
        return ApiError(409, "result_conflict")
    if operation.status not in ("queued", "applying"):
        return operation  # applied (or refused) already: a resend changes nothing
    try:
        dispatch.apply_result(result)
    except ActionResultRejected as error:
        logger.info("mobile action result %s: %s", operation.operation_id, error.code)
        store.update_operation(operation.operation_id, "failed", error=error.code)
    else:
        store.update_operation(operation.operation_id, "applied", drop_payload=True)
    finished = store.operation(operation.operation_id)
    assert finished is not None
    return finished


@dataclass(frozen=True)
class PendingResults:
    """What one pass over results an older server left queued did."""

    applied: int = 0
    failed: int = 0
    remaining: int = 0


def finish_pending_results(database: Database) -> PendingResults:
    """Apply results an older server accepted but never applied.

    Before results were applied inside the request, a 202 only journaled them
    for the resident loop, and the phone keeps polling such an operation. A
    result that can never apply (no payload, an unreadable payload, an unknown
    Action, a conflicting result) is closed as ``failed`` with the code the old
    applier used, so the phone stops polling. A temporary failure (Fabric,
    a busy store, the database) leaves it queued for the next pass. Never
    raises: ``weaver api`` starts either way.
    """
    try:
        pending = MobileStore(database).pending("action_result")
    except (psycopg.Error, PoolTimeout) as error:
        logger.warning("pending action results unreadable: %s", type(error).__name__)
        return PendingResults(remaining=1)
    counts = {"applied": 0, "failed": 0, "remaining": 0}
    for operation in pending:
        counts[_finish_one(database, operation)] += 1
    return PendingResults(**counts)


def _finish_one(database: Database, operation: Operation) -> str:
    code = None
    result = None
    if operation.payload is None:
        code = "payload_lost"
    else:
        try:
            result = ActionResult.model_validate_json(operation.payload)
        except ValidationError:
            code = "payload_lost"
    try:
        with database.uow() as uow:
            if result is not None:
                outcome = _report(uow, operation.device_id, result)
                if isinstance(outcome, Operation):
                    return "applied" if outcome.status == "applied" else "failed"
                code = outcome.code  # unknown_action, result_conflict
            uow.lock_stores("mobile")
            MobileStore(uow).update_operation(
                operation.operation_id, "failed", error=code
            )
            logger.info("pending action result %s: %s", operation.operation_id, code)
            return "failed"
    except (FabricError, psycopg.Error, PoolTimeout) as error:
        logger.warning(
            "pending action result %s kept: %s",
            operation.operation_id,
            type(error).__name__,
        )
        return "remaining"


def retry_pending_results(
    database: Database, stopping: threading.Event, *, interval: float = 60.0
) -> threading.Thread | None:
    """One pass now; while some stay queued, another every ``interval`` until
    none remain or ``stopping`` is set. Returns the retry thread, if any.

    A stopgap inside the api process for journals an older server left behind;
    PR-5 removes it together with the loop's ``LegacyTick`` work.
    """

    def report(outcome: PendingResults) -> None:
        if outcome != PendingResults():
            logger.info(
                "pending action results: applied=%d failed=%d remaining=%d",
                outcome.applied,
                outcome.failed,
                outcome.remaining,
            )

    first = finish_pending_results(database)
    report(first)
    if not first.remaining:
        return None

    def again() -> None:
        while not stopping.wait(interval):
            outcome = finish_pending_results(database)
            report(outcome)
            if not outcome.remaining:
                return

    thread = threading.Thread(target=again, name="weaver-pending-results", daemon=True)
    thread.start()
    return thread
