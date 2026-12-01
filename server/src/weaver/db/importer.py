"""One-time import of the per-file SQLite state into PostgreSQL (ADR-054).

``weaver db import-sqlite`` copies every area listed in
``weaver.db.import_tables`` in one PostgreSQL transaction and commits only
when every table reads back equal to its old rows and the stores report the
same Fabric log, phone identity, Wiki baselines, LLM totals and Action cursor.

Guarantees:

- The old files are opened ``mode=ro&immutable=1`` and never written; files
  with a leftover ``-wal``/``-journal`` (an unclean shutdown) are refused, and
  the server's instance locks (an old release's ``weaver.lock`` and the
  database's worker lock, ``instance_lock.server_stopped``) are held for the
  whole run.
- Every problem found before writing (non-empty targets, an earlier import, an
  unfinished re-extraction plan, rows the new constraints reject, unexpected
  schema versions, unknown non-empty tables) is reported together, by file,
  table and rowid, never with row contents, and nothing is written.
- Any failure while writing or verifying rolls everything back, including the
  append-only Fabric log; ``dry_run`` always rolls back and leaves sequences
  untouched (``setval`` runs only after verification, outside dry runs).
- Every target table is locked (EXCLUSIVE) from the emptiness check to COMMIT,
  so no new-code writer can slip in; the old files are checked unchanged
  (mtime, size, no journal) right before COMMIT, so an old process that wrote
  during the import rolls it back.
- Verification compares the stores' reads with values read straight from the
  old files (``weaver.db.import_oracle``), not with the converted rows.
"""

import json
import os
import re
import socket
import sqlite3
import struct
import sys
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from weaver.db.clock import Clock, system_clock
from weaver.db.conn import Conn
from weaver.db.database import UnitOfWork
from weaver.db.import_oracle import Oracle, compare, read_oracle
from weaver.db.import_tables import (
    CHECKED_ONLY,
    CORE_FILES,
    DROPPED,
    DROPPED_PREFIXES,
    HELPER_COLUMNS,
    NOT_OPENED,
    TABLES,
    USER_VERSIONS,
    Column,
    Legacy,
    RowProblem,
    TableSpec,
)
from weaver.db.legacy import mark_imported
from weaver.db.store import storable

Echo = Callable[[str], None]

#: Rows the stores or migrations create before any import; overwritten.
PRESEEDED_MOBILE_META = frozenset({"server_id", "feed_epoch", "schema_version"})
_MAX_LISTED = 20
_SUBMICRO = re.compile(r"[T ]\d{2}:\d{2}:\d{2}\.\d{7,}")
Stamp = tuple[int, int, bool, bool]
_INT4 = (-(2**31), 2**31 - 1)
_INT8 = (-(2**63), 2**63 - 1)


class ImportRefused(Exception):
    """Pre-write checks failed; nothing was written."""

    def __init__(self, problems: list[str], missing: list[str] | None = None) -> None:
        super().__init__(f"{len(problems)} problem(s)")
        self.problems = problems
        self.missing = missing or []


class VerificationFailed(Exception):
    """Written rows did not read back equal; the transaction was rolled back."""

    def __init__(self, failures: list[str]) -> None:
        super().__init__(f"{len(failures)} difference(s)")
        self.failures = failures


class _DryRun(Exception):
    pass


class CommitUnknown(Exception):
    """COMMIT itself failed: whether it took effect is unknown."""


@dataclass
class Loaded:
    spec: TableSpec
    rows: list[dict[str, Any]] = field(default_factory=list)
    #: Old rowid per row (None for rows the import adds, e.g. backfills).
    rowids: list[int | None] = field(default_factory=list)
    old_rows: int = 0
    skipped: int = 0
    sequence_floor: int = 0
    #: Another lower bound for the sequence (mobile ``meta.feed_floor``).
    extra_floor: int = 0
    absent: bool = False
    note: str = ""


@dataclass
class Findings:
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    nul: Counter[str] = field(default_factory=Counter)
    naive: Counter[str] = field(default_factory=Counter)
    spelling: Counter[str] = field(default_factory=Counter)
    precision: Counter[str] = field(default_factory=Counter)
    missing_files: list[str] = field(default_factory=list)


@dataclass
class LegacyRead:
    """Converted rows, the independently read old values and file stamps."""

    tables: list[Loaded]
    oracle: Oracle
    stamps: dict[Path, Stamp]
    has_webex: Callable[[], bool]


@dataclass
class Summary:
    """What a run did, for the report and for callers (tests, the CLI)."""

    tables: list[Loaded]
    findings: Findings
    committed: bool
    backfilled_origins: int = 0


# --- reading the old files ----------------------------------------------------


def legacy_paths(state_root: Path, archive_root: Path) -> dict[str, Path]:
    """Every old file this command reads, by file name."""
    paths = {
        spec.file_name: (archive_root if spec.in_archive else state_root)
        / spec.file_name
        for spec in TABLES
    }
    paths.update({name: state_root / name for name in CHECKED_ONLY})
    return paths


@contextmanager
def open_readonly(path: Path) -> Iterator[sqlite3.Connection]:
    """Read without locking, journaling or ever writing the file."""
    uri = f"{path.resolve().as_uri()}?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        yield conn


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def _sqlite_sequence(conn: sqlite3.Connection, tables: set[str], name: str) -> int:
    if "sqlite_sequence" not in tables:
        return 0
    row = conn.execute(
        "SELECT seq FROM sqlite_sequence WHERE name=?", (name,)
    ).fetchone()
    return int(row[0]) if row and isinstance(row[0], int) else 0


def _json_unstorable(value: Any) -> int:
    if isinstance(value, str):
        return int("\x00" in value)
    if isinstance(value, float):
        return int(value != value or value in (float("inf"), float("-inf")))
    if isinstance(value, dict):
        return sum(_json_unstorable(k) + _json_unstorable(v) for k, v in value.items())
    if isinstance(value, list):
        return sum(_json_unstorable(item) for item in value)
    return 0


def _parse_instant(text: str) -> datetime:
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise RowProblem("unreadable ISO time") from None


def _spelled(value: datetime, style: str) -> str:
    utc = value.astimezone(UTC)
    return utc.isoformat(timespec="microseconds") if style == "us" else utc.isoformat()


def _convert(value: Any, column: Column, label: str, findings: Findings) -> Any:
    if value is None:
        if not column.nullable:
            raise RowProblem(f"{column.source} is NULL")
        return None
    kind = column.kind
    if kind == "text":
        if not isinstance(value, str):
            raise RowProblem(f"{column.source} is not text")
        if "\x00" in value:
            findings.nul[label] += 1
            value = str(storable(value))
        if column.allowed is not None and value not in column.allowed:
            raise RowProblem(f"{column.source} is outside the allowed values")
        return value
    if kind == "int":
        if type(value) is not int:
            raise RowProblem(f"{column.source} is not an integer")
        low, high = _INT4 if column.int4 else _INT8
        if not low <= value <= high:
            raise RowProblem(f"{column.source} is out of range")
        if column.minimum is not None and value < column.minimum:
            raise RowProblem(f"{column.source} is below {column.minimum}")
        return value
    if kind == "float":
        if type(value) not in (int, float):
            raise RowProblem(f"{column.source} is not a number")
        return float(value)
    if kind == "bool":
        if value not in (0, 1) or type(value) is not int:
            raise RowProblem(f"{column.source} is not 0 or 1")
        return bool(value)
    if kind == "bytes":
        if not isinstance(value, bytes):
            raise RowProblem(f"{column.source} is not a blob")
        return value
    if kind == "ts":
        if not isinstance(value, str):
            raise RowProblem(f"{column.source} is not an ISO time")
        parsed = _parse_instant(value)
        if _SUBMICRO.search(value):
            findings.precision[f"{label}.{column.source}"] += 1
        if parsed.tzinfo is None:
            # SQLite's datetime('now') writes naive UTC.
            findings.naive[label] += 1
            parsed = parsed.replace(tzinfo=UTC)
        if column.ts_format and _spelled(parsed, column.ts_format) != value:
            findings.spelling[f"{label}.{column.source}"] += 1
        return parsed
    # json
    if not isinstance(value, str):
        raise RowProblem(f"{column.source} is not JSON text")
    try:
        document = json.loads(value)
    except ValueError:
        raise RowProblem(f"{column.source} is not valid JSON") from None
    replaced = _json_unstorable(document)
    if replaced:
        findings.nul[label] += replaced
        document = storable(document)
    return document


def _check_derived(
    row: dict[str, Any], spec: TableSpec, label: str, findings: Findings
) -> None:
    for column in spec.columns:
        if column.source is not None or column.name not in row:
            continue
        value = row[column.name]
        if value is None and not column.nullable:
            raise RowProblem(f"{column.name} cannot be derived")
        if isinstance(value, str) and "\x00" in value:
            findings.nul[label] += 1
            row[column.name] = str(storable(value))


def _load_table(
    spec: TableSpec,
    conn: sqlite3.Connection,
    tables: set[str],
    legacy: Legacy,
    findings: Findings,
) -> Loaded:
    loaded = Loaded(spec)
    label = spec.label
    if spec.loader is not None:
        raw, notes = spec.loader(conn)
        findings.warnings.extend(f"{spec.file_name}: {note}" for note in notes)
        columns = None
    elif spec.old not in tables:
        if spec.fallback is None:
            loaded.absent = True
            return loaded
        raw, notes = spec.fallback(conn)
        loaded.note = spec.fallback_rule
        findings.warnings.append(f"{label}: {spec.fallback_rule} ({len(raw)} rows)")
        columns = None
    else:
        columns = {
            str(row[1]) for row in conn.execute(f'PRAGMA table_info("{spec.old}")')
        }
        raw = [
            dict(row)
            for row in conn.execute(
                f'SELECT rowid AS "__rowid", * FROM "{spec.old}" ORDER BY rowid'
            )
        ]
        for column in spec.columns:
            source = column.source
            if source is not None and source not in columns and column.required:
                findings.problems.append(f"{label}: column {source} is missing")
                return loaded
        if spec.sqlite_sequence:
            loaded.sequence_floor = _sqlite_sequence(conn, tables, spec.sqlite_sequence)
    loaded.old_rows = len(raw)
    if spec.max_rows is not None and len(raw) > spec.max_rows:
        findings.problems.append(
            f"{label}: {len(raw)} rows where at most {spec.max_rows} is expected"
        )
        return loaded
    for old in raw:
        rowid = int(old["__rowid"])
        try:
            row: dict[str, Any] = {}
            for column in spec.columns:
                source = column.source
                if source is None:
                    continue
                if (columns is not None and source not in columns) or source not in old:
                    # An older file without the column: the old upgrade default.
                    if column.required:
                        raise RowProblem(f"{source} is missing")
                    row[column.name] = column.missing
                    continue
                row[column.name] = _convert(old[source], column, label, findings)
            if spec.row_id:
                row["row_id"] = rowid
            if spec.derive is not None:
                row.update(spec.derive(row, legacy))
                _check_derived(row, spec, label, findings)
        except RowProblem as problem:
            findings.problems.append(f"{label} rowid={rowid}: {problem}")
            continue
        if spec.keep is not None and not spec.keep(row):
            loaded.skipped += 1
            continue
        loaded.rows.append(row)
        loaded.rowids.append(rowid)
    return loaded


def _unknown_tables(
    file_name: str, conn: sqlite3.Connection, tables: set[str], findings: Findings
) -> None:
    consumed = {
        part
        for spec in TABLES
        if spec.file_name == file_name
        for part in spec.old.split("+")
    }
    dropped = DROPPED.get(file_name, {})
    for table in sorted(tables - consumed):
        if table in dropped or table.startswith(DROPPED_PREFIXES):
            continue
        try:
            count = int(conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0])
        except sqlite3.Error:
            findings.problems.append(f"{file_name}:{table}: unreadable table")
            continue
        if count:
            findings.problems.append(
                f"{file_name}:{table}: {count} rows in a table this import does not know"
            )


def _has_webex(loaded: dict[str, Loaded]) -> bool:
    """The archive index has (or, unreadable, may have) a Webex Source."""
    sources = loaded.get("archive_source")
    if sources is None:
        return False
    return any(row["channel"] in ("webex", None) for row in sources.rows)


def file_stamp(path: Path) -> Stamp:
    """What changes when any process writes an SQLite file."""
    info = path.stat()
    return (
        info.st_mtime_ns,
        info.st_size,
        Path(f"{path}-wal").exists(),
        Path(f"{path}-journal").exists(),
    )


def _core_problems(paths: dict[str, Path], findings: Findings) -> None:
    findings.missing_files = sorted(
        str(path) for path in paths.values() if not path.exists()
    )
    missing = [name for name in CORE_FILES if not paths[name].exists()]
    if len(missing) == len(CORE_FILES):
        findings.problems.append(
            "no old state found (none of " + ", ".join(CORE_FILES) + "): nothing to "
            "import; check state_root and archive_root"
        )
    elif missing:
        findings.problems.append(
            "old state is incomplete, missing " + ", ".join(missing) + ": check "
            "state_root and archive_root (or the copy) before importing"
        )


def _lexical(path: str) -> str:
    """A path normalized without any file system access."""
    return os.path.normpath(os.path.expanduser(path))


def _archive_binding(
    connections: dict[str, tuple[sqlite3.Connection, set[str]]],
    archive_root: Path,
    findings: Findings,
    copied_from: str | None = None,
) -> bool:
    """Whether the dictionary was bound to this archive (old ``origin_config``).

    A different binding refuses; no binding means unknown lineage must be
    treated as possibly Webex, as the old dictionary did. ``copied_from``
    (rehearsals) declares archive_root a copy of the archive at that path: the
    binding must then name that path, compared as strings without touching it.
    """
    if "context.sqlite3" not in connections:
        return False
    conn, tables = connections["context.sqlite3"]
    if "origin_config" not in tables:
        return False
    row = conn.execute("SELECT value FROM origin_config WHERE key='archive'").fetchone()
    if row is None or not isinstance(row[0], str):
        return False
    if copied_from is not None:
        if _lexical(row[0]) != _lexical(copied_from):
            findings.problems.append(
                "context.sqlite3:origin_config: the dictionary is bound to another "
                "archive than --archive-copied-from"
            )
    elif Path(row[0]).resolve() != archive_root.resolve():
        findings.problems.append(
            "context.sqlite3:origin_config: the dictionary is bound to another "
            "archive than archive_root; point archive_root at the old archive"
        )
    return True


def read_legacy(
    paths: dict[str, Path],
    archive_root: Path,
    findings: Findings,
    copied_from: str | None = None,
) -> LegacyRead:
    """Typed rows of every present old file, plus pre-write problems."""
    _core_problems(paths, findings)
    present = {name: path for name, path in paths.items() if path.exists()}
    stamps = {path: file_stamp(path) for path in present.values()}
    result: list[Loaded] = []
    by_table: dict[str, Loaded] = {}
    bound = [False]

    def has_webex() -> bool:
        return _has_webex(by_table) if bound[0] else True

    legacy = Legacy(has_webex=has_webex)
    oracle = Oracle()
    with _opened(present, findings) as connections:
        bound[0] = _archive_binding(connections, archive_root, findings, copied_from)
        try:
            oracle = read_oracle(connections)
        except sqlite3.Error as error:
            findings.problems.append(
                f"old files unreadable for verification ({type(error).__name__})"
            )
        for spec in TABLES:
            if spec.file_name not in connections:
                continue
            conn, tables = connections[spec.file_name]
            try:
                loaded = _load_table(spec, conn, tables, legacy, findings)
            except sqlite3.Error as error:
                findings.problems.append(
                    f"{spec.label}: unreadable ({type(error).__name__})"
                )
                continue
            result.append(loaded)
            by_table.setdefault(spec.new, loaded)
            if spec.new == "wiki_generation":
                by_table[f"{spec.new}:{spec.fixed['scope']}"] = loaded
        for name, (conn, tables) in connections.items():
            try:
                _unknown_tables(name, conn, tables, findings)
            except sqlite3.Error as error:
                findings.problems.append(f"{name}: unreadable ({type(error).__name__})")
        if "reextract.sqlite3" in connections:
            conn, tables = connections["reextract.sqlite3"]
            if "plans" in tables:
                (unfinished,) = conn.execute(
                    "SELECT count(*) FROM plans WHERE done=0"
                ).fetchone()
                if unfinished:
                    findings.problems.append(
                        f"reextract.sqlite3:plans: {unfinished} unfinished "
                        "re-extraction plan(s); run `weaver reextract --discard-plan "
                        "--yes` with the previous release first"
                    )
    _cross_checks(result, by_table, archive_root, findings)
    return LegacyRead(result, oracle, stamps, has_webex)


@contextmanager
def _opened(
    present: dict[str, Path], findings: Findings
) -> Iterator[dict[str, tuple[sqlite3.Connection, set[str]]]]:
    """Each readable old file whose schema version is one the import knows."""
    opened: dict[str, tuple[sqlite3.Connection, set[str]]] = {}
    with ExitStack() as stack:
        for name, path in sorted(present.items()):
            try:
                conn = stack.enter_context(open_readonly(path))
                tables = _tables(conn)
                (version,) = conn.execute("PRAGMA user_version").fetchone()
            except sqlite3.Error as error:
                findings.problems.append(
                    f"{name}: not a readable SQLite file ({type(error).__name__})"
                )
                continue
            expected = USER_VERSIONS.get(name)
            if expected is not None and version not in expected:
                findings.problems.append(
                    f"{name}: user_version {version}, expected "
                    + " or ".join(str(v) for v in sorted(expected))
                )
                continue
            opened[name] = (conn, tables)
        yield opened


def _cross_checks(
    result: list[Loaded],
    by_table: dict[str, Loaded],
    archive_root: Path,
    findings: Findings,
) -> None:
    for loaded in result:
        reference = loaded.spec.references
        if reference is None:
            continue
        column, parent_table, parent_column = reference
        parent = by_table.get(parent_table)
        names = {row[parent_column] for row in parent.rows} if parent else set()
        for rowid, row in zip(loaded.rowids, loaded.rows, strict=True):
            if row[column] not in names:
                findings.problems.append(
                    f"{loaded.spec.label} rowid={rowid}: {column} names no "
                    f"{parent_table} row"
                )
    meta = by_table.get("fabric_meta")
    if meta is not None and not any(row["key"] == "epoch" for row in meta.rows):
        findings.problems.append(
            "fabric.sqlite3:fabric_meta: no epoch (phones bookmark the Fabric log "
            "by it)"
        )
    sources = by_table.get("archive_source")
    if sources is not None:
        missing = [
            rowid
            for rowid, row in zip(sources.rowids, sources.rows, strict=True)
            if not _payload_exists(archive_root, row["payload_ref"])
        ]
        if missing:
            listed = ", ".join(str(rowid) for rowid in missing[:_MAX_LISTED])
            more = "" if len(missing) <= _MAX_LISTED else ", ..."
            findings.warnings.append(
                f"index.sqlite3:sources: {len(missing)} payload file(s) missing "
                f"(rowid {listed}{more}); imported as they are"
            )


def _payload_exists(archive_root: Path, payload_ref: str) -> bool:
    relative = Path(payload_ref)
    if relative.is_absolute() or ".." in relative.parts:
        return False
    return (archive_root / relative).is_file()


# --- PostgreSQL ---------------------------------------------------------------


def _written_columns(spec: TableSpec) -> list[str]:
    helpers = HELPER_COLUMNS.get(spec.new, frozenset())
    columns = [c.name for c in spec.columns if c.name not in helpers]
    if spec.row_id:
        columns.append("row_id")
    return [*columns, *spec.fixed]


def _kinds(spec: TableSpec) -> dict[str, str]:
    kinds: dict[str, str] = {c.name: c.kind for c in spec.columns}
    kinds["row_id"] = "int"
    kinds.update({name: "text" for name in spec.fixed})
    return kinds


def target_tables() -> list[str]:
    return sorted({spec.new for spec in TABLES} | {"pipeline_item"})


def database_problems(conn: Conn) -> list[str]:
    """Earlier imports and target tables that already hold data."""
    problems: list[str] = []
    imported = [
        str(row["area"])
        for row in conn.execute(
            "SELECT area FROM legacy_import ORDER BY area"
        ).fetchall()
    ]
    if imported:
        problems.append("PostgreSQL already has imported areas: " + ", ".join(imported))
    for table in target_tables():
        query = sql.SQL("SELECT EXISTS (SELECT 1 FROM {}{}) AS used").format(
            sql.Identifier(table),
            sql.SQL(" WHERE NOT (key = ANY(%s))")
            if table == "mobile_meta"
            else sql.SQL(""),
        )
        params = (sorted(PRESEEDED_MOBILE_META),) if table == "mobile_meta" else ()
        row = conn.execute(query, params).fetchone()
        if row is not None and row["used"]:
            problems.append(f"PostgreSQL table {table} already has rows")
    return problems


def _insert(conn: Conn, loaded: Loaded) -> None:
    """Write the rows; a failure names the table and the first failing rowid."""
    spec = loaded.spec
    if not loaded.rows:
        return
    extra = dict(spec.deferred_defaults)
    placeholder = ["id"] if spec.placeholder_ids else []
    columns = [*_written_columns(spec), *extra, *placeholder]
    kinds = _kinds(spec)
    statement = sql.SQL("INSERT INTO {} ({}){} VALUES ({}){}").format(
        sql.Identifier(spec.new),
        sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.SQL(" OVERRIDING SYSTEM VALUE")
        if spec.identity_column or spec.placeholder_ids
        else sql.SQL(""),
        sql.SQL(", ").join(sql.Placeholder() * len(columns)),
        _upsert_clause(spec, _written_columns(spec)),
    )

    def values(row: dict[str, Any], rowid: int | None) -> list[Any]:
        found = [
            extra[name]
            if name in extra
            else Jsonb(row[name])
            if kinds[name] == "json"
            else spec.fixed.get(name, row.get(name))
            for name in columns[: len(columns) - len(placeholder)]
        ]
        if placeholder:
            assert rowid is not None
            found.append(-(spec.placeholder_ids + rowid))
        return found

    try:
        with conn.transaction(), conn.cursor() as cursor:
            cursor.executemany(
                statement,
                [
                    values(row, rowid)
                    for rowid, row in zip(loaded.rowids, loaded.rows, strict=True)
                ],
            )
    except psycopg.Error as error:
        # Find the row (never print it): one savepoint per row.
        for rowid, row in zip(loaded.rowids, loaded.rows, strict=True):
            try:
                with conn.transaction():
                    conn.execute(statement, values(row, rowid))
            except psycopg.Error as row_error:
                where = f"rowid={rowid}" if rowid is not None else "an added row"
                raise VerificationFailed(
                    [
                        f"{spec.label} -> {spec.new} {where}: write failed "
                        f"({type(row_error).__name__})"
                    ]
                ) from None
        raise VerificationFailed(
            [f"{spec.label} -> {spec.new}: write failed ({type(error).__name__})"]
        ) from None


def _upsert_clause(spec: TableSpec, columns: list[str]) -> sql.Composable:
    if not spec.upsert:
        return sql.SQL("")
    others = [name for name in columns if name not in spec.key]
    return sql.SQL(" ON CONFLICT ({}) DO UPDATE SET {}").format(
        sql.SQL(", ").join(map(sql.Identifier, spec.key)),
        sql.SQL(", ").join(
            sql.SQL("{} = excluded.{}").format(sql.Identifier(n), sql.Identifier(n))
            for n in others
        ),
    )


def _sequence_target(loaded: Loaded) -> int:
    column = loaded.spec.identity_column
    assert column is not None
    highest = max((int(row[column]) for row in loaded.rows), default=0)
    return max(highest, loaded.sequence_floor, loaded.extra_floor)


def _set_sequence(conn: Conn, loaded: Loaded) -> None:
    target = _sequence_target(loaded)
    conn.execute(
        "SELECT setval(pg_get_serial_sequence(%s, %s), %s, %s)",
        (loaded.spec.new, loaded.spec.identity_column, max(target, 1), target > 0),
    )


def _backfill_origins(conn: Conn, loaded: dict[str, Loaded], has_webex: bool) -> int:
    """The old dictionary constructor's rule: every entry without an origin
    row gets one, unknown and Webex whenever the archive has Webex."""
    from weaver.context import ContextDictionary, _key

    origins = loaded["context_entry_origin"]
    known = {row["name"] for row in origins.rows}
    snapshot, _ = ContextDictionary._load(conn)
    added = []
    for entry in snapshot.entries:
        name = _key(entry.name)
        if name in known:
            continue
        known.add(name)
        added.append({"name": name, "source_ids": "[]", "unknown_webex": has_webex})
    if added:
        _insert(conn, Loaded(origins.spec, rows=added, rowids=[None] * len(added)))
        origins.rows.extend(added)
        origins.rowids.extend([None] * len(added))
    return len(added)


# --- verification ---------------------------------------------------------------


def canonical(value: Any, kind: str) -> Any:
    """One comparable form for an old (converted) or a read-back value."""
    if value is None:
        return None
    if kind == "ts":
        assert isinstance(value, datetime)
        return value.astimezone(UTC).isoformat(timespec="microseconds")
    if kind == "float":
        return struct.pack(">d", float(value)).hex()
    if kind == "bytes":
        return bytes(value).hex()
    if kind == "json":
        # Types count: 1 and 1.0 differ, as they do for the code reading them.
        return json.dumps(value, sort_keys=True, ensure_ascii=False)
    return value


def _canonical_row(
    row: dict[str, Any], columns: list[str], kinds: dict[str, str]
) -> str:
    return json.dumps(
        [canonical(row[name], kinds[name]) for name in columns], ensure_ascii=False
    )


def verify_table(conn: Conn, loaded: Loaded) -> list[str]:
    """Rows read back from PostgreSQL equal the converted old rows."""
    spec = loaded.spec
    columns = _written_columns(spec)
    kinds = _kinds(spec)
    key_columns = [*spec.key]
    where: sql.Composable = sql.SQL("")
    params: list[Any] = []
    if spec.fixed:
        where = sql.SQL(" WHERE ") + sql.SQL(" AND ").join(
            sql.SQL("{} = %s").format(sql.Identifier(name)) for name in spec.fixed
        )
        params = list(spec.fixed.values())
    rows = conn.execute(
        sql.SQL("SELECT {} FROM {}{}").format(
            sql.SQL(", ").join(map(sql.Identifier, columns)),
            sql.Identifier(spec.new),
            where,
        ),
        params,
    ).fetchall()

    def key(row: dict[str, Any]) -> str:
        return _canonical_row(row, key_columns, kinds)

    expected = {
        key(full): (rowid, _canonical_row(full, columns, kinds))
        for rowid, row in zip(loaded.rowids, loaded.rows, strict=True)
        for full in [{**row, **spec.fixed}]
    }
    actual = {key(row): _canonical_row(row, columns, kinds) for row in rows}
    failures: list[str] = []

    def where_row(rowid: int | None) -> str:
        return f"rowid={rowid}" if rowid is not None else "added row"

    for name, (rowid, content) in expected.items():
        found = actual.get(name)
        if found is None:
            failures.append(f"{spec.new}: {where_row(rowid)} missing")
        elif found != content:
            failures.append(f"{spec.new}: {where_row(rowid)} differs")
    if not spec.upsert:
        extra = len(actual.keys() - expected.keys())
        if extra:
            failures.append(f"{spec.new}: {extra} unexpected row(s)")
    return failures


def _verify_sequence(conn: Conn, loaded: Loaded) -> list[str]:
    target = _sequence_target(loaded)
    name = conn.execute(
        "SELECT pg_get_serial_sequence(%s, %s) AS name",
        (loaded.spec.new, loaded.spec.identity_column),
    ).fetchone()
    assert name is not None and name["name"]
    row = conn.execute(
        sql.SQL("SELECT last_value, is_called FROM {}").format(sql.SQL(name["name"]))
    ).fetchone()
    assert row is not None
    following = int(row["last_value"]) + (1 if row["is_called"] else 0)
    if following != target + 1:
        return [f"{loaded.spec.new}: next identity value is not {target + 1}"]
    return []


# --- the command ----------------------------------------------------------------


def wal_problems(paths: dict[str, Path]) -> list[str]:
    problems = []
    for path in sorted(paths.values()):
        for suffix in ("-wal", "-journal"):
            if Path(f"{path}{suffix}").exists():
                problems.append(
                    f"{path}{suffix} exists: the old server did not shut down "
                    "cleanly; start and stop the previous release once, then retry"
                )
    return problems


def _lock_targets(conn: Conn) -> None:
    """Hold every target table (and the markers) until COMMIT: readers go on,
    any other writer waits, so the emptiness check stays true."""
    conn.execute("SET LOCAL lock_timeout = '10s'")
    for table in sorted({*target_tables(), "legacy_import", "context_revision"}):
        conn.execute(
            sql.SQL("LOCK TABLE {} IN EXCLUSIVE MODE").format(sql.Identifier(table))
        )


def changed_files(stamps: dict[Path, Stamp]) -> list[str]:
    changed = []
    for path, stamp in sorted(stamps.items()):
        try:
            now = file_stamp(path)
        except OSError:
            changed.append(str(path))
            continue
        if now != stamp:
            changed.append(str(path))
    return changed


def run_import(
    url: str,
    state_root: Path,
    archive_root: Path,
    *,
    dry_run: bool = False,
    clock: Clock = system_clock,
    archive_copied_from: str | None = None,
) -> Summary:
    """Import; raise ``ImportRefused`` before writing, ``VerificationFailed``
    after rolling back, or ``CommitUnknown``. Caller holds ``server_stopped``."""
    from weaver.db.migrate import status

    paths = legacy_paths(state_root, archive_root)
    findings = Findings()
    findings.problems.extend(wal_problems(paths))
    pending = [row for row in status(url) if row.state != "applied"]
    if pending:
        findings.problems.append(
            "database schema is not current; run `weaver db migrate` with this release"
        )
        raise ImportRefused(findings.problems)
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as conn:
        findings.problems.extend(database_problems(conn))
        legacy = read_legacy(paths, archive_root, findings, archive_copied_from)
        if findings.problems:
            raise ImportRefused(findings.problems, findings.missing_files)
        tables = legacy.tables
        by_table = {
            loaded.spec.new: loaded for loaded in tables if not loaded.spec.fixed
        }
        meta = by_table.get("mobile_meta")
        feed = by_table.get("mobile_feed")
        if meta is not None and feed is not None:
            floor = str({r["key"]: r["value"] for r in meta.rows}.get("feed_floor"))
            feed.extra_floor = int(floor) if floor.isdigit() else 0
        present = {
            loaded.spec.area
            for loaded in tables
            if loaded.spec.marked and paths[loaded.spec.file_name].exists()
        }
        summary = Summary(tables, findings, committed=False)
        conn.execute("BEGIN")
        try:
            _lock_targets(conn)
            again = database_problems(conn)
            if again:
                raise ImportRefused(again)
            for loaded in tables:
                _insert(conn, loaded)
            if "context_entry_origin" in by_table:
                summary.backfilled_origins = _backfill_origins(
                    conn, by_table, legacy.has_webex()
                )
            if "context" in present:
                conn.execute("UPDATE context_revision SET revision = revision + 1")
            if "reference_chunk" in by_table:
                from weaver.reference.index import _refresh_stats

                _refresh_stats(conn)
            stamp = clock()
            for area in sorted(present):
                mark_imported(conn, area, at=stamp)
            failures: list[str] = []
            for loaded in tables:
                failures.extend(verify_table(conn, loaded))
            failures.extend(_verify_stats(conn, by_table))
            failures.extend(
                compare(
                    UnitOfWork(conn, clock),
                    legacy.oracle,
                    backfilled=summary.backfilled_origins,
                )
            )
            changed = changed_files(legacy.stamps)
            if changed:
                failures.append(
                    "old files changed during the import (an old process is "
                    "running): " + ", ".join(changed)
                )
            if failures:
                raise VerificationFailed(failures)
            if dry_run:
                raise _DryRun
            # Sequences move outside any rollback: only now, once verified.
            for loaded in tables:
                if loaded.spec.identity_column:
                    _set_sequence(conn, loaded)
                for column in loaded.spec.deferred_defaults:
                    conn.execute(
                        sql.SQL("UPDATE {} SET {} = DEFAULT").format(
                            sql.Identifier(loaded.spec.new), sql.Identifier(column)
                        )
                    )
                if loaded.spec.placeholder_ids:
                    conn.execute(
                        sql.SQL("UPDATE {} SET id = DEFAULT WHERE id < 0").format(
                            sql.Identifier(loaded.spec.new)
                        )
                    )
            failures = [
                failure
                for loaded in tables
                if loaded.spec.identity_column
                for failure in _verify_sequence(conn, loaded)
            ]
            changed = changed_files(legacy.stamps)
            if changed:
                failures.append(
                    "old files changed during the import (an old process is "
                    "running): " + ", ".join(changed)
                )
            if failures:
                raise VerificationFailed(failures)
        except BaseException:
            with suppress(psycopg.Error):
                conn.execute("ROLLBACK")
            if isinstance(sys.exc_info()[1], _DryRun):
                return summary
            raise
        try:
            conn.execute("COMMIT")
        except psycopg.Error as error:
            raise CommitUnknown(type(error).__name__) from None
        summary.committed = True
    return summary


def _verify_stats(conn: Conn, by_table: dict[str, Loaded]) -> list[str]:
    chunks = by_table.get("reference_chunk")
    if chunks is None:
        return []
    row = conn.execute("SELECT chunks, tokens FROM reference_stats").fetchone()
    expected = (len(chunks.rows), sum(r["token_count"] for r in chunks.rows))
    if row is None or (int(row["chunks"]), int(row["tokens"])) != expected:
        return ["reference_stats: corpus totals differ"]
    return []


def render(summary: Summary, *, dry_run: bool) -> list[str]:
    """The report: rows per table, then warnings and text clean-ups."""
    lines: list[str] = []
    lines.append("file:table -> PostgreSQL table: old rows / imported (skipped)")
    for loaded in summary.tables:
        spec = loaded.spec
        state = "absent" if loaded.absent else f"{loaded.old_rows} / {len(loaded.rows)}"
        if loaded.skipped:
            state += f" ({loaded.skipped} skipped: {spec.keep_rule})"
        if loaded.note:
            state += f" [{loaded.note}]"
        stage = f"[{spec.fixed['stage']}]" if "stage" in spec.fixed else ""
        lines.append(f"  {spec.label} -> {spec.new}{stage}: {state}")
    findings = summary.findings
    if summary.backfilled_origins:
        lines.append(
            f"context_entry_origin: {summary.backfilled_origins} entries without an "
            "origin row backfilled (old constructor rule)"
        )
    notes = list(findings.warnings)
    notes += [
        f"{label}: {count} NUL/non-finite value(s) replaced"
        for label, count in sorted(findings.nul.items())
    ]
    notes += [
        f"{label}: {count} time(s) without offset read as UTC"
        for label, count in sorted(findings.naive.items())
    ]
    notes += [
        f"{label}: {count} time(s) with digits below microseconds (truncated)"
        for label, count in sorted(findings.precision.items())
    ]
    notes += [
        f"{label}: {count} time(s) will read back in canonical UTC spelling"
        for label, count in sorted(findings.spelling.items())
    ]
    if notes:
        lines.append("Warnings:")
        lines += [f"  - {note}" for note in notes]
    for path in findings.missing_files:
        lines.append(f"old file not found (nothing imported from it): {path}")
    for name, dropped in sorted(DROPPED.items()):
        for table, reason in sorted(dropped.items()):
            lines.append(f"not imported: {name}:{table} - {reason}")
    for name, reason in sorted(NOT_OPENED.items()):
        lines.append(f"not imported: {name} - {reason}")
    if dry_run:
        lines.append(
            "Dry run: verified and rolled back; nothing was written (identity "
            "sequences are set only by the real run)."
        )
    elif summary.committed:
        lines.append(
            "Imported and verified; committed. The old files were left untouched."
        )
    else:
        lines.append("No old SQLite state found; nothing to import.")
    return lines


def listening(probes: Sequence[tuple[str, int]]) -> list[int]:
    """Ports among ``probes`` that accept a TCP connection (an old server)."""
    found = []
    for host, port in probes:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                found.append(port)
        except OSError:
            continue
    return found


def import_sqlite(
    url: str,
    state_root: Path,
    archive_root: Path,
    *,
    dry_run: bool = False,
    echo: Echo = print,
    clock: Clock = system_clock,
    probes: Sequence[tuple[str, int]] = (),
    archive_copied_from: str | None = None,
) -> int:
    """Run the import holding the server's instance lock; return the exit code.

    ``probes`` are the old listeners' addresses (phone API, web UI):
    any that accepts a connection means an old process still runs. Output
    names files, tables, rowids and ports only: never row contents, the
    database URL or its password.
    """
    from weaver.instance_lock import (
        LEGACY_LOCK_NAME,
        AlreadyRunning,
        WorkerRunning,
        server_stopped,
    )

    if not state_root.is_dir():
        echo(f"Error: state_root {state_root} is not a directory")
        return 1
    ports = listening(probes)
    if ports:
        echo(
            "Error: something still listens on port "
            + ", ".join(str(port) for port in ports)
            + " (an old `mobile serve` or `web`); stop it before importing"
            " (nothing was written)"
        )
        return 1
    if archive_copied_from is not None:
        echo(
            f"archive declared a copy of {archive_copied_from} "
            "(--archive-copied-from, rehearsal only)"
        )
    try:
        with server_stopped(state_root, url):
            summary = run_import(
                url,
                state_root,
                archive_root,
                dry_run=dry_run,
                clock=clock,
                archive_copied_from=archive_copied_from,
            )
    except WorkerRunning:
        echo(
            "Error: a weaver worker runs on this database; stop it before "
            "importing (nothing was written)"
        )
        return 1
    except AlreadyRunning:
        echo(
            f"Error: a server holds {state_root / LEGACY_LOCK_NAME}; stop it "
            "before importing (nothing was written)"
        )
        return 1
    except ImportRefused as refused:
        echo(
            f"Error: import refused before writing anything "
            f"({len(refused.problems)} problem(s)):"
        )
        for problem in refused.problems:
            echo(f"  - {problem}")
        for path in refused.missing:
            echo(f"old file not found: {path}")
        return 1
    except VerificationFailed as failed:
        echo(
            f"Error: verification failed ({len(failed.failures)} difference(s)); "
            "everything was rolled back:"
        )
        for failure in failed.failures[:200]:
            echo(f"  - {failure}")
        if len(failed.failures) > 200:
            echo(f"  - ... {len(failed.failures) - 200} more")
        return 1
    except CommitUnknown as unknown:
        echo(
            f"Error: COMMIT failed ({unknown}); whether the import took effect is "
            "unknown. Check `weaver db status` and the legacy_import table before "
            "retrying."
        )
        return 1
    except Exception as error:  # noqa: BLE001 - report the class, never row text
        echo(f"Error: import failed ({type(error).__name__}); nothing was committed")
        return 1
    for line in render(summary, dry_run=dry_run):
        echo(line)
    return 0
