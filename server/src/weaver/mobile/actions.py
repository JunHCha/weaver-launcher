"""Accept an executor phone's ActionResult into the operation journal."""

from pydantic import ValidationError

from weaver.action import ActionDispatch
from weaver.schema import ActionResult

from .errors import ApiError
from .store import MobileStore, Operation, canonical, content_hash


def submit_result(
    store: MobileStore,
    actions: ActionDispatch,
    device_id: str,
    action_id: str,
    raw: bytes,
) -> Operation:
    """Journal one result; the resident runtime applies it later.

    The same result for an Action returns its existing operation (a retry
    after a lost 202); a different one is a conflict.
    """
    try:
        result = ActionResult.model_validate_json(raw)
    except ValidationError:
        raise ApiError(422, "invalid_result") from None
    if result.action_id != action_id:
        raise ApiError(422, "id_mismatch")
    if actions.outbox.get(action_id) is None:
        raise ApiError(404, "unknown_action")
    digest = content_hash(canonical(result.model_dump(mode="json")))
    operation, _created = store.enqueue(
        "action_result",
        device_id,
        action_id,
        digest,
        action_id,
        None,
        result.model_dump_json(),
    )
    if operation.content_hash != digest:
        raise ApiError(409, "result_conflict")
    return operation
