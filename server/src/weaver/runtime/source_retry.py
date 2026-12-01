"""Select recovery targets separately from their reset step.

Call reset only while holding ``instance_lock.server_stopped`` (no worker
runs). Selection only reads PostgreSQL: runtime progress, review packages and
the archive index. The worker's ``pipeline.reconcile`` gives every reset
Source a new ``source.interpret`` job at its next start.
"""

import json
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

from weaver.archive import ArchiveIndex
from weaver.db.database import Database
from weaver.loom.summary_state import SummaryJournal

from .ledger import RuntimeLedger


@dataclass(frozen=True)
class RetryTarget:
    source_id: str
    error_class: str | None
    captured_at: datetime


def select_targets(
    database: Database,
    *,
    status: str = "failed",
    error_class: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    source_ids: tuple[str, ...] = (),
    limit: int | None = None,
    unreadable: list[str] | None = None,
    unreadable_packages: list[str] | None = None,
    excluded: dict[str, str] | None = None,
    approved: Collection[str] = (),
) -> list[RetryTarget]:
    """Return eligible rows in archive arrival order; dates use captured_at.

    Any package revision protects its Source, regardless of review verdict.
    Missing runtime state means there is no recovery work to do.
    Damaged archive rows cannot be processed again: they are left as they are
    and their IDs are appended to ``unreadable``.
    Damaged package rows are skipped and described in ``unreadable_packages``;
    they cannot protect a Source because its ID is unknown.
    ``approved`` Sources have a Fabric Thread and are never selected.
    ``excluded`` receives the reason for each requested ID that was not selected.
    """
    if status not in {"failed", "retry", "waiting_llm", "done"}:
        raise ValueError("unknown status")
    if limit is not None and limit < 1:
        raise ValueError("limit must be positive")
    if since and until and since >= until:
        raise ValueError("--since must be earlier than --until")
    reasons = dict.fromkeys(source_ids, "no runtime record")
    eligible: dict[str, str | None] = {}
    for sid, current, error, _ in RuntimeLedger(database).statuses():
        if source_ids and sid not in reasons:
            continue
        if current == "done":
            reasons[sid] = "done"
        elif current != status:
            reasons[sid] = f"status is {current}, not {status}"
        elif error_class is not None and error != error_class:
            reasons[sid] = f"error class is {error or '(none)'}, not {error_class}"
        else:
            eligible[sid] = error
    for sid in approved:
        if sid in eligible:
            del eligible[sid]
            reasons[sid] = "has a Fabric Thread"
    if eligible:
        for rowid, raw in SummaryJournal(database).package_rows():
            try:
                sid = json.loads(raw)["source_id"]
                if not isinstance(sid, str):
                    raise TypeError("source_id is not text")
            except (ValueError, KeyError, TypeError):
                if unreadable_packages is not None:
                    unreadable_packages.append(f"rowid {rowid}")
                continue
            if sid in eligible:
                del eligible[sid]
                reasons[sid] = "has a review package"
    targets: list[RetryTarget] = []
    if eligible:
        reasons.update(dict.fromkeys(eligible, "not in archive index"))
        for sid, raw in ArchiveIndex(database).source_rows():
            if sid not in eligible:
                continue
            try:
                captured = datetime.fromisoformat(json.loads(raw)["captured_at"])
                if captured.tzinfo is None:
                    raise ValueError("captured_at without timezone")
            except (ValueError, KeyError, TypeError):
                reasons[sid] = "unreadable archive row"
                if unreadable is not None:
                    unreadable.append(sid)
                continue
            if (since and captured < since) or (until and captured >= until):
                reasons[sid] = "captured_at outside --since/--until"
                continue
            if limit is not None and len(targets) >= limit:
                reasons[sid] = "over --limit"
                continue
            targets.append(RetryTarget(sid, eligible[sid], captured))
            # Requested IDs need their reasons, so only an open query stops early.
            if not source_ids and limit is not None and len(targets) >= limit:
                break
    if excluded is not None:
        selected = {target.source_id for target in targets}
        excluded.update(
            {sid: reasons[sid] for sid in source_ids if sid not in selected}
        )
    return targets


def reset_targets(database: Database, targets: list[RetryTarget]) -> int:
    """Reset runtime state in one transaction; caller holds ``server_stopped``.

    This is the recovery step to extend with explicit artifact cleanup later.
    It deliberately leaves Spinner, pipeline and review artifacts untouched.
    Their unfinished Source jobs (queued, or held for the gate or the policy)
    start over with fresh attempts; a policy hold is checked again when it runs.
    """
    if not targets:
        return 0
    ids = [target.source_id for target in targets]
    with database.uow() as uow:
        uow.lock_stores("runtime")
        changed = RuntimeLedger(uow).reset(ids)
        uow.conn.execute(
            "UPDATE job SET state = 'queued', hold_reason = NULL, attempts = 0,"
            " run_after = %s, locked_by = NULL, heartbeat_at = NULL"
            " WHERE source_id = ANY(%s) AND kind LIKE 'source.%%'"
            " AND (state = 'queued' OR (state = 'held'"
            " AND hold_reason IS DISTINCT FROM 'exhaust'))",
            (uow.clock(), ids),
        )
    return changed
