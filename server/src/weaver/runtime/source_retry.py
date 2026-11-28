"""Select recovery targets separately from their reset step.

Call reset only while holding the resident server's InstanceLock. Selection
uses read-only connections and never constructs stores or runs migrations.
A closed WAL database is read without creating its -wal/-shm files.
"""

import json
import sqlite3
from collections.abc import Collection
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from weaver.archive.store import INDEX_NAME


@dataclass(frozen=True)
class RetryTarget:
    source_id: str
    error_class: str | None
    captured_at: datetime


def _closed_wal_state(path: Path) -> tuple[int, int] | None:
    """Identify a WAL database that no connection has open, else None."""
    with path.open("rb") as file:
        header = file.read(20)
    if header[18:20] != b"\x02\x02" or Path(f"{path}-wal").exists():
        return None
    stat = path.stat()
    return stat.st_mtime_ns, stat.st_size


def _fetch(path: Path, options: str, sql: str) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(f"{path.as_uri()}?{options}", uri=True)) as db:
        return db.execute(sql).fetchall()


def query_readonly(path: Path, sql: str) -> list[tuple[Any, ...]]:
    """Read without writing; mode=ro alone creates -wal/-shm on a closed WAL DB.

    immutable=1 ignores locks and the WAL, so its result is used only if no
    writer appeared meanwhile. Otherwise, and for open or non-WAL databases,
    read with mode=ro.
    """
    path = path.resolve()
    before = _closed_wal_state(path)
    if before is not None:
        try:
            rows = _fetch(path, "mode=ro&immutable=1", sql)
        except sqlite3.DatabaseError:
            pass
        else:
            if _closed_wal_state(path) == before:
                return rows
    return _fetch(path, "mode=ro", sql)


def select_targets(
    state_root: Path,
    archive_root: Path,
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
    runtime = state_root / "runtime.sqlite3"
    if runtime.exists():
        for sid, current, error in query_readonly(
            runtime, "SELECT source_id, status, error_class FROM sources"
        ):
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
    summary = state_root / "summary.sqlite3"
    if eligible and summary.exists():
        for rowid, raw in query_readonly(
            summary, "SELECT rowid, package FROM packages"
        ):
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
        for sid, raw in query_readonly(
            archive_root / INDEX_NAME,
            "SELECT source_id, source_json FROM sources ORDER BY rowid",
        ):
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


def reset_targets(state_root: Path, targets: list[RetryTarget]) -> int:
    """Reset runtime state in one transaction; caller holds InstanceLock.

    This is the recovery step to extend with explicit artifact cleanup later.
    It deliberately leaves Spinner, pipeline and review artifacts untouched.
    """
    if not targets:
        return 0
    with closing(sqlite3.connect(state_root / "runtime.sqlite3")) as db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA fullfsync=ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            changed = 0
            for target in targets:
                changed += db.execute(
                    "UPDATE sources SET status='retry', error_class=NULL, attempts=0,"
                    " contract_failures=0, timeout_failures=0, next_attempt_at=NULL,"
                    " updated_at=? WHERE source_id=? AND status != 'done'",
                    (datetime.now(UTC).isoformat(), target.source_id),
                ).rowcount
    return changed
