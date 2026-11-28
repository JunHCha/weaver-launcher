"""Discard a failed Source's derived artifacts so it is processed from scratch.

Only four places are touched: the runtime ``sources`` row, Spinner ``results``
rows, the pipeline ``items`` row and its shared-folder projection file. The
discarded item's revision is kept in pipeline ``revision_floors``. The
archive, Spinner ``attempts``, reviews, Fabric, Wiki and everything else stay.
Call :func:`back_up` and :func:`apply` only while holding the resident
server's InstanceLock.
"""

import json
import os
import re
import shutil
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from weaver.loom.summary import REVISION_THRESHOLD
from weaver.schema import Script

from .progress import REVISION_FLOORS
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


def _rows(path: Path, table: str, source_ids: list[str]) -> list[Row]:
    if not path.exists() or not query_readonly(
        path, f"SELECT 1 FROM sqlite_master WHERE type='table' AND name='{table}'"
    ):
        return []
    columns = [
        row[0]
        for row in query_readonly(
            path, f"SELECT name FROM pragma_table_info('{table}')"
        )
    ]
    wanted = set(source_ids)
    rows = (
        dict(zip(columns, values, strict=True))
        for values in query_readonly(path, f"SELECT {', '.join(columns)} FROM {table}")
    )
    found = [row for row in rows if row["source_id"] in wanted]
    return sorted(found, key=lambda row: source_ids.index(row["source_id"]))


def build_plan(state_root: Path, proposals: Path, targets: list[RetryTarget]) -> Plan:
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
        _rows(state_root / "runtime.sqlite3", "sources", ids),
        _rows(state_root / "spinner.sqlite3", "results", ids),
        _rows(state_root / "pipeline.sqlite3", "items", ids),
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


@contextmanager
def _writing(path: Path) -> Iterator[sqlite3.Connection]:
    """One durable transaction on an existing database."""
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True)) as db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA fullfsync=ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db


def _ids(rows: Sequence[Row]) -> list[str]:
    return sorted({row["source_id"] for row in rows})


def _delete(db: sqlite3.Connection, table: str, source_ids: list[str]) -> int:
    return sum(
        db.execute(f"DELETE FROM {table} WHERE source_id=?", (sid,)).rowcount
        for sid in source_ids
    )


def _delete_results(path: Path, rows: Sequence[Row]) -> int:
    if not rows:
        return 0
    with _writing(path) as db:
        return _delete(db, "results", _ids(rows))


def _delete_items(path: Path, rows: Sequence[Row]) -> int:
    """Record each item's revision in the transaction that deletes it."""
    if not rows:
        return 0
    with _writing(path) as db:
        db.execute(REVISION_FLOORS)
        for sid in _ids(rows):
            for (raw,) in db.execute(
                "SELECT payload FROM items WHERE source_id=?", (sid,)
            ).fetchall():
                try:
                    revision = int(json.loads(raw)["revision"])
                except (ValueError, KeyError, TypeError):
                    continue  # a damaged item has no revision to preserve
                db.execute(
                    "INSERT INTO revision_floors VALUES (?, ?) ON CONFLICT(source_id)"
                    " DO UPDATE SET revision=max(revision, excluded.revision)",
                    (sid, revision),
                )
        return _delete(db, "items", _ids(rows))


def _remove(paths: Sequence[Path], done: list[str]) -> None:
    removed = 0
    try:
        for path in paths:
            path.unlink(missing_ok=True)
            removed += 1
    finally:
        done.append(f"projection files removed: {removed}/{len(paths)}")


def apply(state_root: Path, plan: Plan) -> list[str]:
    """Clean artifacts first and reset runtime last.

    A failure therefore leaves the Sources failed, never retried against a
    stale cache, and running the command again finishes the work.
    """
    done: list[str] = []
    try:
        _remove(plan.projections, done)
        count = _delete_items(state_root / "pipeline.sqlite3", plan.pipeline)
        done.append(f"pipeline items deleted: {count}")
        count = _delete_results(state_root / "spinner.sqlite3", plan.spinner)
        done.append(f"spinner results deleted: {count}")
        done.append(f"runtime sources reset: {reset_targets(state_root, plan.targets)}")
    except (OSError, sqlite3.Error) as error:
        raise ReprocessError(
            f"apply stopped ({type(error).__name__}). Completed: "
            f"{'; '.join(done) or 'nothing'}. Runtime state was not reset; "
            "run the command again."
        ) from error
    return done
