"""Select recovery targets separately from their reset step.

Call reset only while holding ``instance_lock.server_stopped`` (no worker
runs). Selection only reads PostgreSQL: each Source's state
(``weaver.tracking.sources``), review packages and the archive index. Reset
never deletes a stage row: a Source that has no unfinished job gets a new
``interpret`` attempt ``waiting``, which makes it unfinished again, and the
worker's ``pipeline.reconcile`` gives it a new ``source.interpret`` job at its
next start; a Source whose job is still queued or held has that job start
over instead.
"""

import json
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

from weaver.archive import ArchiveIndex
from weaver.db.database import Database
from weaver.loom.summary_state import SummaryJournal
from weaver.tracking.sources import SOURCE_JOB_KINDS, SourceStates, unfinished_job
from weaver.tracking.stages import StageRuns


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

    ``status`` is a ``SourceStates`` state: ``failed`` (final), ``retry``,
    ``waiting_llm`` (``done`` never selects anything). ``error_class`` is the
    error type of the Source's newest stage row.
    Any package revision protects its Source, regardless of review verdict.
    A Source without a stage row or job has no recovery work to do.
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
    reasons = dict.fromkeys(source_ids, "no processing record")
    eligible: dict[str, str | None] = {}
    states = SourceStates(database)
    found = states.of(list(source_ids)) if source_ids else states.all()
    for sid, progress in found.items():
        current, error = progress.state, progress.error_code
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
    """Make the targets unfinished in one transaction; caller holds
    ``server_stopped``. How many Sources changed.

    This is the recovery step to extend with explicit artifact cleanup later.
    It deliberately leaves Spinner, pipeline and review artifacts untouched,
    and every stage row stays. A Source without an unfinished job gets a new
    ``interpret`` attempt ``waiting`` (``pipeline.reconcile`` queues it); the
    unfinished Source jobs (queued, or held for the gate or the policy) start
    over with fresh attempts; a policy hold is checked again when it runs.
    A Source that is ``done`` meanwhile is left alone.
    """
    if not targets:
        return 0
    ids = [target.source_id for target in targets]
    changed = 0
    with database.uow() as uow:
        stages = StageRuns(uow.conn, uow.clock)
        current = SourceStates(uow).of(ids)
        for sid in ids:
            progress = current.get(sid)
            if progress is None or progress.state == "done":
                continue
            changed += 1
            row = uow.conn.execute(
                f"SELECT {unfinished_job('%s', '%s')} AS queued",
                (sid, list(SOURCE_JOB_KINDS)),
            ).fetchone()
            if row is not None and not row["queued"]:
                stages.waiting(sid, "interpret")
        uow.conn.execute(
            "UPDATE job SET state = 'queued', hold_reason = NULL, attempts = 0,"
            " run_after = %s, locked_by = NULL, heartbeat_at = NULL"
            " WHERE source_id = ANY(%s) AND kind LIKE 'source.%%'"
            " AND (state = 'queued' OR (state = 'held'"
            " AND hold_reason IS DISTINCT FROM 'exhaust'))",
            (uow.clock(), ids),
        )
    return changed
