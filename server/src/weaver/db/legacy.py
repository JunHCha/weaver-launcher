"""Refuse to start over unimported per-file SQLite state (ADR-054 stage 2).

Each ported area names the SQLite file it replaced in ``state_root``. When that
file still exists but ``legacy_import`` has no row for the area, the data was
never imported: starting would create a fresh server identity, empty LLM caps
and alert history. The import command records the row with ``mark_imported``
in the same transaction that copies the area.

Later bundles add their areas to ``LEGACY_FILES``.
"""

from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from weaver.db.conn import Conn

LEGACY_FILES: Mapping[str, str] = {
    "llm": "llm.sqlite3",
    "alert": "alerts.sqlite3",
    "mobile": "mobile.sqlite3",
    "action": "action-outbox.sqlite3",
}


def unimported(conn: Conn, state_root: Path) -> list[Path]:
    """Old files under ``state_root`` whose area has not been imported."""
    present = {
        area: state_root / name
        for area, name in LEGACY_FILES.items()
        if (state_root / name).exists()
    }
    if not present:
        return []
    rows = conn.execute(
        "SELECT area FROM legacy_import WHERE area = ANY(%s)", (list(present),)
    ).fetchall()
    done = {row["area"] for row in rows}
    return [path for area, path in sorted(present.items()) if area not in done]


def mark_imported(conn: Conn, area: str, *, at: datetime) -> None:
    """Record that ``area`` was imported; call inside the import transaction."""
    if area not in LEGACY_FILES:
        raise ValueError(f"unknown legacy area: {area}")
    conn.execute(
        "INSERT INTO legacy_import (area, imported_at) VALUES (%s, %s)"
        " ON CONFLICT (area) DO NOTHING",
        (area, at),
    )
