"""Discard a failed Source's derived artifacts so it is processed from scratch.

Only four places are touched: the ``runtime_source`` row, ``spinner_result``
rows, the ``pipeline_item`` row and its shared-folder projection file. The
discarded item's revision is kept in ``pipeline_revision_floor``. The
archive, Spinner attempts, reviews, Fabric, Wiki and everything else stay.
Call :func:`back_up` and :func:`apply` only while holding the resident
server's InstanceLock.
"""

import json
import os
import re
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg

from weaver.db.database import Database
from weaver.loom.summary import REVISION_THRESHOLD
from weaver.schema import Script
from weaver.spinner.pipeline import SpinnerResults

from .ledger import RuntimeLedger
from .progress import PipelineJournal
from .source_retry import RetryTarget, query_readonly, reset_targets

type Row = dict[str, Any]


class ReprocessError(Exception):
    """Apply stopped part-way; the message says what was already changed."""


@dataclass(frozen=True)
class Plan:
    targets: list[RetryTarget]
    runtime: list[Row]
    spinner: list[Row]
    pipeline: list[Row]
    projections: list[Path]


def approved_sources(state_root: Path, unreadable: list[str] | None = None) -> set[str]:
    """Sources with any Fabric Thread: their results are never discarded.

    Damaged Thread rows are described in ``unreadable``; they cannot protect a
    Source because its ID is unknown.
    """
    path = state_root / "fabric.sqlite3"
    if not path.exists():
        return set()
    found = set()
    for seq, raw in query_readonly(path, "SELECT seq, payload FROM threads"):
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


def build_plan(database: Database, proposals: Path, targets: list[RetryTarget]) -> Plan:
    """Collect everything apply would change, without writing anything."""
    ids = [target.source_id for target in targets]
    directory = proposals / "pipeline"
    if directory.is_symlink():
        raise ValueError("pipeline projection directory is a symlink")
    projections = []
    for sid in ids:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", sid):
            raise ValueError("unsafe source id")
        path = directory / f"{sid}.json"
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"pipeline projection is not a regular file: {sid}")
        if path.exists():
            projections.append(path)
    return Plan(
        targets,
        _ordered(RuntimeLedger(database).rows(ids), ids),
        _ordered(SpinnerResults(database).rows(ids), ids),
        _ordered(PipelineJournal(database, publish_files=False).rows(ids), ids),
        projections,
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
    """Durably copy every row and file apply would change.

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
    (partial / "projections").mkdir(mode=0o700)
    for path in plan.projections:
        _write_private(partial / "projections" / path.name, path.read_bytes())
    tables = {
        "runtime_sources.json": plan.runtime,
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
        "projections": [str(path) for path in plan.projections],
    }
    for filename, value in {**tables, "manifest.json": manifest}.items():
        _write_private(
            partial / filename, json.dumps(value, ensure_ascii=False).encode()
        )
    _sync_directory(partial / "projections")
    _sync_directory(partial)


def _remove(paths: Sequence[Path], done: list[str]) -> None:
    removed = 0
    try:
        for path in paths:
            path.unlink(missing_ok=True)
            removed += 1
    finally:
        done.append(f"projection files removed: {removed}/{len(paths)}")


def _ids(rows: Sequence[Row]) -> list[str]:
    return sorted({row["source_id"] for row in rows})


def apply(database: Database, plan: Plan) -> list[str]:
    """Clean artifacts first and reset runtime last.

    A failure therefore leaves the Sources failed, never retried against a
    stale cache, and running the command again finishes the work.
    """
    done: list[str] = []
    try:
        _remove(plan.projections, done)
        count = (
            PipelineJournal(database, publish_files=False).discard(_ids(plan.pipeline))
            if plan.pipeline
            else 0
        )
        done.append(f"pipeline items deleted: {count}")
        count = (
            SpinnerResults(database).discard(_ids(plan.spinner)) if plan.spinner else 0
        )
        done.append(f"spinner results deleted: {count}")
        done.append(f"runtime sources reset: {reset_targets(database, plan.targets)}")
    except (OSError, psycopg.Error) as error:
        raise ReprocessError(
            f"apply stopped ({type(error).__name__}). Completed: "
            f"{'; '.join(done) or 'nothing'}. Runtime state was not reset; "
            "run the command again."
        ) from error
    return done
