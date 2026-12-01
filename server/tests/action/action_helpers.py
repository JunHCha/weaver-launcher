"""Synthetic Threads and results for Action tests; no LLM, phone or vault."""

from datetime import UTC, datetime
from pathlib import Path

from weaver.action import ActionDispatch, ActionEngine, ActionJob, ActionOutbox
from weaver.action.outbox import ActionRecord
from weaver.fabric import FabricStore
from weaver.schema import ActionResult, ThreadDraft

ROOT = Path(__file__).resolve().parents[3]
SOURCE = "src_01ARZ3NDEKTSV4RRFFQ69G5FAV"
WHEN = datetime(2026, 11, 7, tzinfo=UTC)


def draft(key: str, **changes: object) -> ThreadDraft:
    data: dict[str, object] = dict(
        thread_id=key,
        kind="기록",
        content=key,
        occurred_at=WHEN,
        recorded_at=WHEN,
        tags=[],
        field=None,
        value=None,
        source_id=SOURCE,
        actor="ai_approved",
        direction=None,
        resolves=None,
        retracts=None,
        correction=None,
    )
    data.update(changes)
    return ThreadDraft.model_validate(data)


def schedule(
    key: str,
    *,
    title: str = "주간 회의",
    start: str = "2026-12-01T10:00:00+09:00",
    tags: tuple[str, ...] = ("홍길동",),
    blocked_by: str | None = None,
    updates: str | None = None,
) -> ThreadDraft:
    return draft(
        key,
        kind="일정",
        content=title,
        tags=list(tags),
        field="schedule",
        value={"start": start, "end": None, "timezone": "Asia/Seoul"},
        blocked_by=blocked_by,
        updates=updates,
    )


def request(key: str) -> ThreadDraft:
    return draft(key, kind="요청", direction="받음")


def decision(key: str, resolves: str) -> ThreadDraft:
    return draft(key, kind="결정", resolves=resolves)


def retraction(key: str, target: str) -> ThreadDraft:
    return draft(key, retracts=target)


class Rig:
    """Fabric and outbox in PostgreSQL; ``root`` is a scratch directory."""

    def __init__(self, tmp_path, database):
        self.tmp_path = tmp_path
        self.database = database
        self.root = tmp_path / "sync"
        self.root.mkdir(exist_ok=True)
        self.fabric = FabricStore(database)
        self.open()

    def open(self) -> None:
        """Reopen every store, as a restart does."""
        self.outbox = ActionOutbox(self.database)
        self.engine = ActionEngine(self.fabric, self.outbox)
        self.dispatch = ActionDispatch(self.outbox, self.fabric)
        self.job = ActionJob(self.fabric, self.outbox)

    def add(self, *drafts: ThreadDraft) -> None:
        self.fabric.append(list(drafts))

    def actions(self) -> list[ActionRecord]:
        return self.outbox.all()

    def kinds(self) -> list[str]:
        return [a.kind for a in self.actions()]

    def report(
        self, record: ActionRecord, *args: object, **kwargs: object
    ) -> ActionResult:
        """The phone reports a result; it is applied as the phone API's worker does."""
        result = self.result(record, *args, **kwargs)  # type: ignore[arg-type]
        self.dispatch.apply_result(result)
        return result

    def result(
        self,
        record: ActionRecord,
        outcome: str = "completed",
        *,
        external_id: str | None = "content://calendar/events/7",
        error: str | None = None,
        finished: str = "2026-11-07T15:45:00+09:00",
    ) -> ActionResult:
        """The result the phone would report."""
        if outcome == "failed":
            external_id, error = None, error or "provider_error"
        result = ActionResult.model_validate(
            {
                "schema_version": 2,
                "action_id": record.action_id,
                "outcome": outcome,
                "external_id": external_id,
                "attempts": 1,
                "finished_at": finished,
                "error": error,
            }
        )
        return result
