"""Offer dispatchable Actions to the phone and record the results it reports.

The phone's executor lists ``Action``s over HTTP and reports each final
``ActionResult``. A result becomes one ``실행`` Thread in Fabric and then
updates the outbox; replaying the same report is a no-op, so a crash between
the two steps only repeats idempotent work.
"""

import time
from collections.abc import Callable

from weaver.fabric import Fabric
from weaver.schema import Action, ActionResult, ExecutionValue, ThreadDraft

from .outbox import ActionOutbox, ActionRecord, execution_thread_id


class ActionResultRejected(Exception):
    """A reported result cannot be applied now; only ``code`` is safe to log."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ActionDispatch:
    """Dispatchable Actions as sent to the executor, and its reported results."""

    def __init__(
        self,
        outbox: ActionOutbox,
        fabric: Fabric,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.outbox = outbox
        self.fabric = fabric
        self.clock = clock

    def dispatchable(self) -> list[Action]:
        """Actions the executor may run now, in ``seq`` order, as sent over HTTP."""
        return [
            to_wire(record, external_id)
            for record, external_id in self.outbox.dispatchable(self.clock())
        ]

    def dispatchable_one(self, action_id: str) -> Action | None:
        """One offered Action, looking only at its own lineage."""
        record = self.outbox.get(action_id)
        if record is None:
            return None
        for offered, external_id in self.outbox.dispatchable(
            self.clock(), lineage=record.lineage
        ):
            if offered.action_id == action_id:
                return to_wire(offered, external_id)
        return None

    # ---- phone to server -------------------------------------------------------------

    def apply_result(self, result: ActionResult) -> None:
        """Idempotent: replaying the same report is a no-op."""
        record = self.outbox.get(result.action_id)
        if record is None:
            raise ActionResultRejected("unknown_action")
        if record.status != "pending":
            if (record.status, record.external_id, record.error) == (
                result.outcome,
                result.external_id,
                result.error,
            ):
                return  # the same report again
            raise ActionResultRejected("result_conflict")
        if record.next_attempt_at is not None and record.next_attempt_at > self.clock():
            raise ActionResultRejected("apply_backoff")
        self.fabric.append([execution_draft(record, result)])
        self.outbox.finish(
            result.action_id,
            outcome=result.outcome,
            external_id=result.external_id,
            error=result.error,
            attempts=result.attempts,
        )


def to_wire(record: ActionRecord, external_id: str | None) -> Action:
    return Action(
        schema_version=2,
        action_id=record.action_id,
        kind=record.kind,
        thread_id=record.thread_id,
        seq=record.seq,
        input_version=record.input_version,
        payload=record.payload,
        external_id=external_id,
    )


def execution_draft(record: ActionRecord, result: ActionResult) -> ThreadDraft:
    """The ``실행`` Thread for a result.

    Times come from the report, not the clock, so a replay is byte-identical
    and Fabric accepts it as the same row.
    """
    value = ExecutionValue(
        action_id=record.action_id,
        action=record.kind,
        outcome=result.outcome,
        external_id=result.external_id,
        error=result.error,
    )
    return ThreadDraft(
        thread_id=execution_thread_id(record.action_id),
        kind="실행",
        content=f"{record.kind} {result.outcome}",
        occurred_at=result.finished_at,
        recorded_at=result.finished_at,
        tags=[],
        field=None,
        value=value.model_dump(mode="json"),
        source_id=record.source_id,
        actor="system",
        direction=None,
        resolves=None,
        retracts=None,
        correction=None,
        executes=record.thread_id,
    )
