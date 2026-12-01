"""Refuse to start over unimported per-file SQLite state (ADR-054 stage 2).

Each ported area names the SQLite file it replaced in ``state_root`` (the
archive index lives in ``archive_root``). When that file still exists but
``legacy_import`` has no row for the area, the data was never imported:
starting would create a fresh server identity, empty LLM caps and alert
history, or an archive whose bodies no index names. The import command records
the row with ``mark_imported`` in the same transaction that copies the area.
"""

from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from weaver.db.conn import Conn

# Rebuilt rather than imported (ADR-054), so their old files never block a
# start: runtime.sqlite3 (runtime ledger), pipeline.sqlite3 (progress),
# wiki-queries.sqlite3 (the query pages' bookmark; the pages are regenerated
# from Fabric on the next run) and reextract.sqlite3 (re-extraction plans are
# made again from the current state).
LEGACY_FILES: Mapping[str, str] = {
    "llm": "llm.sqlite3",
    "alert": "alerts.sqlite3",
    "mobile": "mobile.sqlite3",
    "action": "action-outbox.sqlite3",
    "spinner": "spinner.sqlite3",
    "webex": "webex-provenance.sqlite3",
    "wiki": "wiki.sqlite3",
    "wiki_compiler": "wiki-compiler.sqlite3",
    "wiki_documents": "wiki-documents.sqlite3",
    "wiki_digest": "wiki-digest.sqlite3",
    "wiki_feedback": "wiki-feedback.sqlite3",
    "wiki_checkbox": "wiki-checkbox.sqlite3",
    "reference": "reference.sqlite3",
    "fabric": "fabric.sqlite3",
    "context": "context.sqlite3",
    "proposals": "proposals.sqlite3",
    "summary": "summary.sqlite3",
}
# Areas whose old file is under ``archive_root`` instead.
ARCHIVE_LEGACY_FILES: Mapping[str, str] = {
    "archive": "index.sqlite3",
}


def unimported(conn: Conn, state_root: Path, archive_root: Path) -> list[Path]:
    """Old files under either root whose area has not been imported."""
    candidates = {area: state_root / name for area, name in LEGACY_FILES.items()}
    candidates |= {
        area: archive_root / name for area, name in ARCHIVE_LEGACY_FILES.items()
    }
    present = {area: path for area, path in candidates.items() if path.exists()}
    if not present:
        return []
    rows = conn.execute(
        "SELECT area FROM legacy_import WHERE area = ANY(%s)", (list(present),)
    ).fetchall()
    done = {row["area"] for row in rows}
    return [path for area, path in sorted(present.items()) if area not in done]


def mark_imported(conn: Conn, area: str, *, at: datetime) -> None:
    """Record that ``area`` was imported; call inside the import transaction."""
    if area not in LEGACY_FILES and area not in ARCHIVE_LEGACY_FILES:
        raise ValueError(f"unknown legacy area: {area}")
    conn.execute(
        "INSERT INTO legacy_import (area, imported_at) VALUES (%s, %s)"
        " ON CONFLICT (area) DO NOTHING",
        (area, at),
    )
