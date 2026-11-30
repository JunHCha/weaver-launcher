"""Numbered SQL migrations shipped as package data (``weaver/db/migrations``).

Files are named ``NNNN_name.sql`` and applied in order, each in its own
transaction together with its ``schema_migration`` record. A session advisory
lock serializes concurrent runs, so a second ``migrate`` waits and then finds
nothing to do. Editing an applied file, or running code older than the
database, is refused rather than silently diverging.
"""

import hashlib
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from importlib import resources
from importlib.resources.abc import Traversable
from typing import Any, Literal

import psycopg
from psycopg.rows import dict_row

from weaver.db import locks
from weaver.db.clock import Clock, system_clock
from weaver.db.conn import Conn

_NAME = re.compile(r"(\d{4})_([a-z0-9_]+)\.sql")


class MigrationError(RuntimeError):
    """Migration files and the database disagree; nothing further was applied."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str
    checksum: str


@dataclass(frozen=True)
class MigrationStatus:
    version: int
    name: str
    state: Literal["applied", "pending", "changed", "unknown"]
    applied_at: datetime | None


def migrations_dir() -> Traversable:
    return resources.files("weaver.db") / "migrations"


def load_migrations(directory: Traversable | None = None) -> list[Migration]:
    found: dict[int, Migration] = {}
    for entry in (directory or migrations_dir()).iterdir():
        if not entry.name.endswith(".sql"):
            continue
        match = _NAME.fullmatch(entry.name)
        if match is None:
            raise MigrationError(f"{entry.name}: expected NNNN_name.sql")
        version = int(match.group(1))
        if version in found:
            raise MigrationError(f"{entry.name}: duplicate version {version:04d}")
        body = entry.read_bytes()
        found[version] = Migration(
            version,
            match.group(2),
            body.decode("utf-8"),
            hashlib.sha256(body).hexdigest(),
        )
    return [found[version] for version in sorted(found)]


def migrate(
    url: str,
    *,
    migrations: list[Migration] | None = None,
    clock: Clock = system_clock,
) -> list[Migration]:
    """Apply pending migrations; return the ones applied by this call."""
    wanted = load_migrations() if migrations is None else migrations
    with _locked(url) as conn:
        applied = _applied(conn)
        _check(wanted, applied)
        done: list[Migration] = []
        for migration in wanted:
            if migration.version in applied:
                continue
            with conn.transaction():
                conn.execute(migration.sql.encode("utf-8"))
                conn.execute(
                    "INSERT INTO schema_migration (version, name, checksum,"
                    " applied_at) VALUES (%s, %s, %s, %s)",
                    (migration.version, migration.name, migration.checksum, clock()),
                )
            done.append(migration)
        return done


def status(
    url: str, *, migrations: list[Migration] | None = None
) -> list[MigrationStatus]:
    """Every known or recorded migration with its state, in version order."""
    wanted = {
        m.version: m for m in (load_migrations() if migrations is None else migrations)
    }
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as conn:
        exists = conn.execute(
            "SELECT to_regclass('schema_migration') IS NOT NULL AS present"
        ).fetchone()
        applied = _applied(conn) if exists and exists["present"] else {}
    result: list[MigrationStatus] = []
    for version in sorted(wanted.keys() | applied.keys()):
        migration = wanted.get(version)
        record = applied.get(version)
        if record is None:
            assert migration is not None
            result.append(MigrationStatus(version, migration.name, "pending", None))
        elif migration is None:
            result.append(
                MigrationStatus(
                    version, record["name"], "unknown", record["applied_at"]
                )
            )
        else:
            state: Literal["applied", "changed"] = (
                "applied" if record["checksum"] == migration.checksum else "changed"
            )
            result.append(
                MigrationStatus(version, migration.name, state, record["applied_at"])
            )
    return result


@contextmanager
def _locked(url: str) -> Iterator[Conn]:
    """Autocommit session holding the migration lock; closing releases it."""
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as conn:
        conn.execute(
            "SELECT pg_advisory_lock(%s, %s)", (locks.NAMESPACE, locks.MIGRATIONS)
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migration ("
            " version integer PRIMARY KEY, name text NOT NULL,"
            " checksum text NOT NULL, applied_at timestamptz NOT NULL)"
        )
        yield conn


def _applied(conn: Conn) -> dict[int, dict[str, Any]]:
    rows = conn.execute(
        "SELECT version, name, checksum, applied_at FROM schema_migration"
    ).fetchall()
    return {int(row["version"]): row for row in rows}


def _check(wanted: list[Migration], applied: dict[int, dict[str, Any]]) -> None:
    known = {migration.version: migration for migration in wanted}
    unknown = sorted(applied.keys() - known.keys())
    if unknown:
        raise MigrationError(
            f"database has migrations this code does not know: {unknown}"
        )
    changed = sorted(
        version
        for version, record in applied.items()
        if record["checksum"] != known[version].checksum
    )
    if changed:
        raise MigrationError(f"applied migrations were edited: {changed}")
