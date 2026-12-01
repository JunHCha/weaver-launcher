"""Discard a failed Source's derived artifacts so it is processed from scratch.

Only these are touched: ``spinner_result`` rows and the ``pipeline_item`` row
are deleted (the discarded item's revision is kept in
``pipeline_revision_floor``), and the Source is reset as ``sources retry``
does (a new ``interpret`` attempt ``waiting``; its ``pipeline_stage_run`` rows
are backed up and kept). The archive, Spinner attempts, reviews, Fabric, Wiki
and everything else stay.
Call :func:`back_up` and :func:`apply` only while holding
``instance_lock.server_stopped`` (no worker runs); the worker's
``pipeline.reconcile`` queues the Sources again at its next start.
"""

import json
import os
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg

from weaver.db.database import Database
from weaver.fabric import FabricStore
from weaver.loom.summary import REVISION_THRESHOLD
from weaver.schema import Script
from weaver.spinner.pipeline import SpinnerResults

from .progress import PipelineJournal
from .source_retry import RetryTarget, reset_targets

type Row = dict[str, Any]


class ReprocessError(Exception):
    """Apply stopped part-way; the message says what was already changed."""


@dataclass(frozen=True)
class Plan:
    targets: list[RetryTarget]
    #: The targets' ``pipeline_stage_run`` rows (backed up, never deleted).
    stages: list[Row]
    spinner: list[Row]
    pipeline: list[Row]


def approved_sources(
    database: Database, unreadable: list[str] | None = None
) -> set[str]:
    """Sources with any Fabric Thread: their results are never discarded.

    Damaged Thread rows are described in ``unreadable``; they cannot protect a
    Source because its ID is unknown.
    """
    found = set()
    for seq, raw in FabricStore(database).payloads():
        try:
            sid = json.loads(raw)["source_id"]
            if not isinstance(sid, str):
                raise TypeError("source_id is not text")
        except (ValueError, KeyError, TypeError):
            if unreadable is not None:
                unreadable.append(f"seq {seq}")
            continue
        found.add(sid)
    return found


def _ordered(rows: list[Row], source_ids: list[str]) -> list[Row]:
    return sorted(rows, key=lambda row: source_ids.index(row["source_id"]))


def stage_rows(database: Database, source_ids: list[str]) -> list[Row]:
    """Every stage attempt of the Sources as plain JSON values (backups)."""
    with database.connection() as conn:
        rows = conn.execute(
            "SELECT id, source_id, stage, attempt, state, started_at,"
            " finished_at, updated_at, error_code, error_detail, job_id"
            " FROM pipeline_stage_run WHERE source_id = ANY(%s) ORDER BY id",
            (source_ids,),
        ).fetchall()
    return [
        {
            key: value.astimezone(UTC).isoformat()
            if isinstance(value, datetime)
            else value
            for key, value in row.items()
        }
        for row in rows
    ]


def build_plan(database: Database, targets: list[RetryTarget]) -> Plan:
    """Collect everything apply would change, without writing anything."""
    ids = [target.source_id for target in targets]
    return Plan(
        targets,
        _ordered(stage_rows(database, ids), ids),
        _ordered(SpinnerResults(database).rows(ids), ids),
        _ordered(PipelineJournal(database).rows(ids), ids),
    )


def estimate_llm_calls(plan: Plan) -> tuple[int, int]:
    """(min, max) processing calls: one summary, plus one correction if long.

    Length comes from the cached parsed Script; without it both are possible.
    Retries, approval and Wiki compilation are not counted.
    """
    lengths: dict[str, int] = {}
    for row in plan.spinner:
        if row["parsed"]:
            try:
                script = Script.model_validate_json(row["parsed"])
            except ValueError:
                continue  # unknown length: the damaged cache is deleted anyway
            lengths[row["source_id"]] = len(script.text)
    low = high = 0
    for target in plan.targets:
        length = lengths.get(target.source_id)
        low += 2 if length is not None and length > REVISION_THRESHOLD else 1
        high += 1 if length is not None and length <= REVISION_THRESHOLD else 2
    return low, high


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def back_up(state_root: Path, plan: Plan) -> Path:
    """Durably copy every row apply would change.

    The directory gets its final name only once complete; a failed copy is
    removed.
    """
    backups = state_root / "backups"
    backups.mkdir(mode=0o700, exist_ok=True)
    name = f"sources-reprocess-{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}"
    partial = backups / f"{name}.partial"
    partial.mkdir(mode=0o700)
    try:
        _copy(plan, partial)
        final = backups / name
        partial.rename(final)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    _sync_directory(backups)
    _sync_directory(state_root)
    return final


def discard_backup(path: Path) -> None:
    """Remove a backup of changes that were never applied."""
    shutil.rmtree(path)
    _sync_directory(path.parent)


def _copy(plan: Plan, partial: Path) -> None:
    tables = {
        "stage_runs.json": plan.stages,
        "spinner_results.json": plan.spinner,
        "pipeline_items.json": plan.pipeline,
    }
    manifest = {
        "created_at": datetime.now(UTC).isoformat(),
        "targets": [
            {
                "source_id": t.source_id,
                "error_class": t.error_class,
                "captured_at": t.captured_at.isoformat(),
            }
            for t in plan.targets
        ],
        "counts": {name: len(rows) for name, rows in tables.items()},
    }
    for filename, value in {**tables, "manifest.json": manifest}.items():
        _write_private(
            partial / filename, json.dumps(value, ensure_ascii=False).encode()
        )
    _sync_directory(partial)


def _ids(rows: Sequence[Row]) -> list[str]:
    return sorted({row["source_id"] for row in rows})


def apply(database: Database, plan: Plan) -> list[str]:
    """Clean artifacts first and reset the Sources last.

    A failure therefore leaves the Sources failed, never retried against a
    stale cache, and running the command again finishes the work.
    """
    done: list[str] = []
    try:
        count = (
            PipelineJournal(database).discard(_ids(plan.pipeline))
            if plan.pipeline
            else 0
        )
        done.append(f"pipeline items deleted: {count}")
        count = (
            SpinnerResults(database).discard(_ids(plan.spinner)) if plan.spinner else 0
        )
        done.append(f"spinner results deleted: {count}")
        done.append(f"sources reset: {reset_targets(database, plan.targets)}")
    except (OSError, psycopg.Error) as error:
        raise ReprocessError(
            f"apply stopped ({type(error).__name__}). Completed: "
            f"{'; '.join(done) or 'nothing'}. The Sources were not reset; "
            "run the command again."
        ) from error
    return done
