"""How each per-file SQLite table becomes a PostgreSQL table (ADR-054 import).

``TABLES`` lists every imported table in insertion order (parents before the
rows that reference them, the archive index before the dictionary whose
lineage backfill asks it about Webex). ``DROPPED`` names the old tables that are
deliberately left behind; any other non-empty old table refuses the import, so
a table this mapping does not know is never lost silently.
"""

import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from weaver.db.legacy import ARCHIVE_LEGACY_FILES, LEGACY_FILES

Kind = Literal["text", "int", "float", "bool", "bytes", "ts", "json"]
TsFormat = Literal["us", "auto"] | None


class RowProblem(ValueError):
    """An old row the new schema cannot hold (reported, never printed)."""


_REQUIRED: Any = object()


@dataclass(frozen=True)
class Column:
    name: str
    kind: Kind
    #: Old column name; "" means the same name, None means derived.
    old: str | None = ""
    nullable: bool = False
    #: Value used when the old table lacks the column (an older file).
    missing: Any = _REQUIRED
    int4: bool = False
    minimum: int | None = None
    allowed: frozenset[str] | None = None
    #: How the store prints this instant (to report changed spellings).
    ts_format: TsFormat = None

    @property
    def source(self) -> str | None:
        return self.name if self.old == "" else self.old

    @property
    def required(self) -> bool:
        return self.missing is _REQUIRED


@dataclass(frozen=True)
class Legacy:
    """Context the row hooks may consult (filled in insertion order)."""

    has_webex: Callable[[], bool]


Derive = Callable[[dict[str, Any], Legacy], dict[str, Any]]
Counter = Callable[[sqlite3.Connection, set[str]], int]
Loader = Callable[[sqlite3.Connection], tuple[list[dict[str, Any]], list[str]]]


@dataclass(frozen=True)
class TableSpec:
    area: str
    old: str
    new: str
    columns: tuple[Column, ...]
    key: tuple[str, ...]
    #: Old file name; defaults to the area's legacy file.
    file: str = ""
    #: Write the old rowid into ``row_id`` (an identity column).
    row_id: bool = False
    #: Identity column written with OVERRIDING SYSTEM VALUE and setval'd.
    identity: str | None = None
    #: sqlite_sequence name whose value floors the identity sequence.
    sqlite_sequence: str | None = None
    fixed: Mapping[str, Any] = field(default_factory=dict)
    derive: Derive | None = None
    keep: Callable[[dict[str, Any]], bool] | None = None
    keep_rule: str = ""
    #: Rows read when the old table is absent (an older file's upgrade rule).
    fallback: Loader | None = None
    fallback_rule: str = ""
    #: Rows always produced by this loader instead of reading ``old``.
    loader: Loader | None = None
    upsert: bool = False
    max_rows: int | None = None
    #: (column, parent table, parent column): rows must name an imported parent.
    references: tuple[str, str, str] | None = None
    #: Whether a legacy-import marker is written for this area.
    marked: bool = True
    #: Old row count after the filter, counted straight from the old file
    #: (default: every row of ``old``); compared with the imported count.
    count: Counter | None = None
    #: Placeholders written instead of column defaults backed by a sequence
    #: (sequences never roll back); the real run sets ``DEFAULT`` only after
    #: verification, so a dry run or a failure leaves the sequence untouched.
    deferred_defaults: Mapping[str, Any] = field(default_factory=dict)
    #: An identity ``id`` the rows get only after verification: written as the
    #: placeholder ``-(placeholder_ids + old rowid)`` (OVERRIDING SYSTEM VALUE,
    #: so a dry run or a failure never moves the sequence), then set to
    #: ``DEFAULT``. 0 means the table's identity is not handled this way.
    placeholder_ids: int = 0

    @property
    def file_name(self) -> str:
        if self.file:
            return self.file
        return {**LEGACY_FILES, **ARCHIVE_LEGACY_FILES}[self.area]

    @property
    def in_archive(self) -> bool:
        return self.area in ARCHIVE_LEGACY_FILES

    @property
    def identity_column(self) -> str | None:
        return "row_id" if self.row_id else self.identity

    @property
    def label(self) -> str:
        return f"{self.file_name}:{self.old}"


def text(name: str, old: str | None = "", **options: Any) -> Column:
    return Column(name, "text", old, **options)


def integer(name: str, old: str | None = "", **options: Any) -> Column:
    return Column(name, "int", old, **options)


def int4(name: str, old: str | None = "", **options: Any) -> Column:
    return Column(name, "int", old, int4=True, **options)


def real(name: str, old: str | None = "", **options: Any) -> Column:
    return Column(name, "float", old, **options)


def flag(name: str, old: str | None = "", **options: Any) -> Column:
    return Column(name, "bool", old, **options)


def instant(name: str, old: str | None = "", **options: Any) -> Column:
    return Column(name, "ts", old, **options)


def document(name: str, old: str | None = "", **options: Any) -> Column:
    return Column(name, "json", old, **options)


def blob(name: str, old: str | None = "", **options: Any) -> Column:
    return Column(name, "bytes", old, **options)


# --- row hooks --------------------------------------------------------------


def _cli_timeouts_backfill(conn: sqlite3.Connection) -> dict[str, int]:
    """The old Ledger's upgrade rule for files made before ``cli_timeouts``:
    timed-out subscription CLI calls counted on their local start day."""
    rows = conn.execute(
        "SELECT date(json_extract(record, '$.started_at'), 'localtime') AS day,"
        " COUNT(*) AS calls FROM llm_calls"
        " WHERE json_valid(record) AND json_extract(record, '$.status')='timeout'"
        " AND json_extract(record, '$.backend') IN ('claude_cli', 'codex_cli')"
        " AND json_extract(record, '$.attempts') > 0"
        " AND date(json_extract(record, '$.started_at'), 'localtime') IS NOT NULL"
        " GROUP BY date(json_extract(record, '$.started_at'), 'localtime')"
        " ORDER BY day"
    ).fetchall()
    return {str(day): int(calls) for day, calls in rows}


#: Purpose prefix of the rows the import adds to match the old day counters.
LEGACY_ADJUSTMENT = "legacy."
_CLI_BACKENDS = ("claude_cli", "codex_cli")
_SLOT_RETURNED = ("rate_limited", "usage_limited")


def _day_counters(
    conn: sqlite3.Connection, tables: set[str], table: str
) -> dict[str, int] | None:
    if table not in tables:
        return None
    return {
        str(day): int(calls)
        for day, calls in conn.execute(f'SELECT day, calls FROM "{table}"')
        if isinstance(day, str) and type(calls) is int
    }


def _local_midnight(day: str) -> datetime:
    from datetime import date, time

    try:
        return datetime.combine(date.fromisoformat(day), time()).astimezone()
    except ValueError:
        return datetime(1970, 1, 1, tzinfo=UTC)


def _llm_calls(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[str]]:
    """``llm_calls`` as ``llm_call`` rows whose limits equal the old counters.

    Each old call keeps its month and charge; its record is split into
    columns and ``detail`` exactly as the new Ledger writes it, with the old
    id in ``detail.legacy_import.id``. A subscription CLI call made before
    records carried ``cli_day`` (it took a slot when ``attempts`` > 0) gets the
    local day of its start, the old counters' own upgrade rule. A day whose
    old ``cli_timeouts`` or ``cli_daily`` counter still differs from the rows
    (refunds before they were recorded, corrections) is matched with added
    ``legacy.*`` rows, or by taking the slot off its newest calls; the
    differences are reported.
    """
    from weaver.llm.ledger import call_row
    from weaver.tracking.llm import budget_month

    tables = {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "llm_calls" not in tables:
        return [], []
    rows: list[dict[str, Any]] = []
    notes: list[str] = []
    inferred = undated = 0
    for rowid, old_id, month, charged, text_record in conn.execute(
        "SELECT rowid, id, month, charged_nano, record FROM llm_calls ORDER BY rowid"
    ):
        row: dict[str, Any] = {
            "__rowid": rowid,
            "id": rowid,
            "month": month,
            "charged_nano": charged,
        }
        try:
            record = json.loads(text_record) if isinstance(text_record, str) else None
        except ValueError:
            record = None
        if not isinstance(record, dict):
            # Reported by the column conversion (rowid, never the content).
            row.update(
                dict.fromkeys(
                    ("purpose", "backend", "outcome", "model", "cli_day"), None
                )
            )
            row.update(
                started_at=None,
                input_tokens=None,
                output_tokens=None,
                duration_ms=None,
                detail=text_record,
            )
            rows.append(row)
            continue
        started = _instant(record.get("started_at"))
        if started is None:
            undated += 1
            started = _instant(f"{month}-01T00:00:00+00:00") or _local_midnight("")
        columns = call_row(record, started)
        legacy: dict[str, Any] = {"id": old_id}
        attempts = record.get("attempts")
        if (
            columns["cli_day"] is None
            and columns["backend"] in _CLI_BACKENDS
            and isinstance(attempts, int | float)
            and not isinstance(attempts, bool)
            and attempts > 0
        ):
            columns["cli_day"] = started.astimezone().date().isoformat()
            legacy["cli_day"] = "local day of started_at"
            inferred += 1
        columns["detail"]["legacy_import"] = legacy
        columns["started_at"] = started.isoformat()
        columns["detail"] = json.dumps(columns["detail"], allow_nan=True)
        row.update(columns)
        rows.append(row)
    if inferred:
        notes.append(
            f"llm_calls: {inferred} CLI call(s) recorded before cli_day: slot day "
            "taken from started_at (local time)"
        )
    if undated:
        notes.append(
            f"llm_calls: {undated} call(s) without a readable started_at: dated "
            "to the first of their month"
        )
    next_id = max((int(row["id"]) for row in rows), default=0) + 1

    def counted(day: str, timeouts: bool) -> list[dict[str, Any]]:
        return [
            row
            for row in rows
            if row.get("cli_day") == day
            and (
                row["outcome"] == "timeout"
                if timeouts
                else row["outcome"] not in _SLOT_RETURNED
            )
        ]

    def adjust(expected: dict[str, int], timeouts: bool) -> None:
        nonlocal next_id
        name = "cli_timeouts" if timeouts else "cli_daily"
        days = sorted(
            set(expected) | {str(r["cli_day"]) for r in rows if r.get("cli_day")}
        )
        differing = added = uncounted = unmatched = 0
        for day in days:
            have = counted(day, timeouts)
            difference = expected.get(day, 0) - len(have)
            if not difference:
                continue
            differing += 1
            if difference > 0:
                started = _local_midnight(day)
                for _ in range(difference):
                    rows.append(
                        {
                            "__rowid": next_id,
                            "id": next_id,
                            "purpose": f"{LEGACY_ADJUSTMENT}{name}",
                            "backend": "legacy",
                            "model": None,
                            "outcome": "timeout" if timeouts else "legacy_adjustment",
                            "started_at": started.isoformat(),
                            "month": budget_month(started),
                            "charged_nano": 0,
                            "cli_day": day,
                            "input_tokens": None,
                            "output_tokens": None,
                            "duration_ms": None,
                            "detail": json.dumps(
                                {"legacy_import": {"adjusts": name, "day": day}}
                            ),
                        }
                    )
                    next_id += 1
                    added += 1
                continue
            # Newest first; the day counter cannot take back a timeout.
            candidates = [
                row for row in reversed(have) if timeouts or row["outcome"] != "timeout"
            ]
            for row in candidates[:-difference]:
                detail = json.loads(row["detail"])
                detail["legacy_import"]["uncounted_cli_day"] = day
                row["detail"] = json.dumps(detail, allow_nan=True)
                row["cli_day"] = None
                uncounted += 1
            unmatched += max(0, -difference - len(candidates))
        if differing:
            notes.append(
                f"{name}: {differing} day(s) differ from the calls; {added} "
                f"adjustment row(s) added, {uncounted} call(s) no longer counted"
                + (f", {unmatched} not matched" if unmatched else "")
            )

    timeouts = _day_counters(conn, tables, "cli_timeouts")
    if timeouts is None:
        timeouts = _cli_timeouts_backfill(conn)
        notes.append("cli_timeouts absent: counted from timed-out CLI calls")
    adjust(timeouts, True)
    daily = _day_counters(conn, tables, "cli_daily")
    if daily is not None:
        adjust(daily, False)
    return rows, notes


def _count_llm_calls(conn: sqlite3.Connection, tables: set[str]) -> int:
    if "llm_calls" not in tables:
        return 0
    return int(conn.execute("SELECT count(*) FROM llm_calls").fetchone()[0])


def _instant(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _revision_floors(
    conn: sqlite3.Connection,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Each progress item's highest revision: the old floor or its live item."""
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    floors: dict[str, int] = {}
    warnings: list[str] = []
    if "revision_floors" in tables:
        for rowid, source_id, revision in conn.execute(
            "SELECT rowid, source_id, revision FROM revision_floors ORDER BY rowid"
        ):
            if not isinstance(source_id, str) or type(revision) is not int:
                warnings.append(f"revision_floors rowid={rowid}: unreadable, skipped")
                continue
            floors[source_id] = max(floors.get(source_id, revision), revision)
    if "items" in tables:
        for rowid, source_id, payload in conn.execute(
            "SELECT rowid, source_id, payload FROM items ORDER BY rowid"
        ):
            try:
                revision = json.loads(payload)["revision"]
                if not isinstance(source_id, str) or type(revision) is not int:
                    raise ValueError
            except (ValueError, TypeError, KeyError):
                warnings.append(f"items rowid={rowid}: no readable revision, skipped")
                continue
            floors[source_id] = max(floors.get(source_id, revision), revision)
    return [
        {"__rowid": number, "source_id": source_id, "revision": revision}
        for number, (source_id, revision) in enumerate(sorted(floors.items()), 1)
    ], warnings


def _webex_body(row: dict[str, Any], legacy: Legacy) -> dict[str, Any]:
    from weaver.spinner.webex import WebexProvenanceStore

    try:
        value = WebexProvenanceStore._decode(row["body"])
    except (ValueError, TypeError, KeyError) as error:
        raise RowProblem(f"unreadable provenance ({type(error).__name__})") from None
    if value.source_id != row["source_id"]:
        raise RowProblem("provenance names another source_id")
    return {
        "body": value.model_dump_json(),
        "space_id": value.space_id,
        "day": value.day,
    }


def source_channel(source_json: str) -> str | None:
    """``channel`` of a stored Source; NULL (possibly Webex) when unreadable."""
    try:
        value = json.loads(source_json)
    except ValueError:
        return None
    channel = value.get("channel") if isinstance(value, dict) else None
    return channel if isinstance(channel, str) else None


def _archive_channel(row: dict[str, Any], legacy: Legacy) -> dict[str, Any]:
    return {"channel": source_channel(row["source_json"])}


def _reference_search(row: dict[str, Any], legacy: Legacy) -> dict[str, Any]:
    from weaver.reference.index import _search_columns

    tags = row["tags"]
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise RowProblem("tags_json is not a list of strings")
    search, token_count = _search_columns(
        row["heading"], row["text"], " ".join(tags), row["folder"]
    )
    return {"search": search, "token_count": token_count}


def _origin_flag(row: dict[str, Any], legacy: Legacy) -> dict[str, Any]:
    """The old constructor's backfill: an unknown write recorded before the
    flag existed counts as Webex when the archive has (or may have) Webex."""
    flag_value = row.get("unknown_webex_raw")
    if flag_value is None:
        unknown = legacy.has_webex() if row.get("unknown_at") is not None else None
    elif flag_value in (0, 1):
        unknown = bool(flag_value)
    else:
        raise RowProblem("unknown_webex is not 0, 1 or NULL")
    return {"unknown_webex": unknown}


def _done_or_failed(row: dict[str, Any]) -> bool:
    return row["state"] in ("done", "failed")


def _final_error(row: dict[str, Any], legacy: Legacy) -> dict[str, Any]:
    """A failed Source keeps its error type (``failed`` when the old row had
    none, as migration 0011 does); a finished one has no error."""
    if row["state"] != "failed":
        return {"error_code": None}
    return {"error_code": row["error_class"] or "failed"}


#: Stages a decided review (approve, edit or reject) closed, as the phone
#: request's rejection and ``review.apply`` record them (``weaver.work.reviews``).
DECIDED_STAGES = ("review", "approve", "fabric")
#: Placeholder ``pipeline_stage_run`` ids of one spec never meet another's.
_STAGE_ID_BASE = 1_000_000_000
_DECIDED = (
    " FROM reviews r JOIN packages p ON p.id = r.id AND p.revision = r.revision"
    " WHERE r.stage = 'APPLIED'"
)


def _decided_stage(stage: str) -> Loader:
    """``stage`` rows (``done``) of every Source whose review was decided in
    the old ``summary.sqlite3``, so the dashboard does not show an imported
    Source as only summarized.

    One row per Source (its newest decided review). Times are only what the
    old review recorded: ``review`` finishes at the Verdict's reception
    (``received_at``, unknown before approvals were jobs: NULL) and
    ``approve``/``fabric`` at its application (``applied_at``); ``updated_at``
    is the latest of the two. A review with neither time, or whose rows
    cannot be read, gets no row (reported)."""

    def load(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[str]]:
        tables = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if not {"reviews", "packages"} <= tables:
            return [], []
        found: dict[str, dict[str, Any]] = {}
        unreadable = untimed = 0
        for rowid, verdict, prepared, package in conn.execute(
            "SELECT r.rowid, r.verdict, r.prepared, p.package"
            + _DECIDED
            + " ORDER BY r.rowid"
        ):
            try:
                action = json.loads(verdict)["action"]
                record = json.loads(prepared)
                source_id = json.loads(package)["source_id"]
                if not isinstance(record, dict) or not isinstance(source_id, str):
                    raise TypeError("unexpected review shape")
            except (ValueError, KeyError, TypeError):
                unreadable += 1
                continue
            if action not in ("approve", "edit", "reject"):
                continue  # feedback: a new revision waits for review
            received, applied = record.get("received_at"), record.get("applied_at")
            if not isinstance(received, str):
                received = None
            if not isinstance(applied, str):
                applied = None
            if received is None and applied is None:
                untimed += 1
                continue
            finished = received if stage == "review" else applied
            times = [t for t in (received, applied) if t is not None]
            found[source_id] = {
                "__rowid": rowid,
                "source_id": source_id,
                "state": "done",
                "finished_at": finished,
                "updated_at": max(times, key=_instant_key),
            }
        notes = []
        if stage == DECIDED_STAGES[0] and unreadable:
            notes.append(
                f"reviews: {unreadable} unreadable review(s) get no decided stage rows"
            )
        if stage == DECIDED_STAGES[0] and untimed:
            notes.append(
                f"reviews: {untimed} decided review(s) without a time get no"
                " decided stage rows"
            )
        return list(found.values()), notes

    return load


def _instant_key(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _count_decided(conn: sqlite3.Connection, tables: set[str]) -> int:
    """Sources with a decided, timed review, counted straight from SQLite."""
    if not {"reviews", "packages"} <= tables:
        return 0
    return int(
        conn.execute(
            "SELECT count(DISTINCT json_extract(p.package, '$.source_id'))"
            + _DECIDED
            + " AND json_valid(r.verdict) AND json_valid(r.prepared)"
            " AND json_valid(p.package)"
            " AND json_type(p.package, '$.source_id') = 'text'"
            " AND json_extract(r.verdict, '$.action') IN ('approve', 'edit', 'reject')"
            " AND (json_type(r.prepared, '$.applied_at') = 'text'"
            "   OR json_type(r.prepared, '$.received_at') = 'text')"
        ).fetchone()[0]
    )


def _count_final(conn: sqlite3.Connection, tables: set[str]) -> int:
    if "sources" not in tables:
        return 0
    return int(
        conn.execute(
            "SELECT count(*) FROM sources WHERE status IN ('done', 'failed')"
        ).fetchone()[0]
    )


def _count_floors(conn: sqlite3.Connection, tables: set[str]) -> int:
    parts = []
    if "revision_floors" in tables:
        parts.append(
            "SELECT source_id FROM revision_floors WHERE typeof(revision)='integer'"
        )
    if "items" in tables:
        parts.append(
            "SELECT source_id FROM items WHERE json_valid(payload)"
            " AND json_type(payload, '$.revision')='integer'"
        )
    if not parts:
        return 0
    query = " UNION ".join(parts)
    return int(conn.execute(f"SELECT count(*) FROM ({query})").fetchone()[0])


# --- the mapping ------------------------------------------------------------

US: TsFormat = "us"
AUTO: TsFormat = "auto"

_COMPILER_SCOPED = (
    ("bookmark", "wiki_compiler_bookmark", (integer("seq"),), ("scope",), 1),
    (
        "edits",
        "wiki_compiler_edit",
        (text("rev"), text("drafts")),
        ("scope", "rev"),
        None,
    ),
    (
        "edit_failures",
        "wiki_compiler_edit_failure",
        (text("rev"), int4("attempts")),
        ("scope", "rev"),
        None,
    ),
    (
        "edit_entries",
        "wiki_compiler_edit_entry",
        (text("rev"), text("entries")),
        ("scope", "rev"),
        None,
    ),
    (
        "edit_proposals",
        "wiki_compiler_edit_proposal",
        (text("rev"), text("payload")),
        ("scope", "rev"),
        None,
    ),
    (
        "edit_hunks",
        "wiki_compiler_edit_hunk",
        (
            text("rev"),
            int4("hunk"),
            text("path"),
            text("classification"),
            text("payload"),
        ),
        ("scope", "rev", "hunk"),
        None,
    ),
    (
        "compiled_pages",
        "wiki_compiler_page",
        (text("path"), text("fingerprint"), text("hash")),
        ("scope", "path"),
        None,
    ),
)


def _generations(area: str, scope: str) -> TableSpec:
    return TableSpec(
        area,
        "generations",
        "wiki_generation",
        (text("path"), text("fingerprint"), text("result")),
        ("scope", "path"),
        fixed={"scope": scope},
    )


def _compiler_tables(area: str, scope: str) -> list[TableSpec]:
    specs = [
        TableSpec(area, old, new, columns, key, fixed={"scope": scope}, max_rows=limit)
        for old, new, columns, key, limit in _COMPILER_SCOPED
    ]
    return [*specs, _generations(area, scope)]


TABLES: tuple[TableSpec, ...] = (
    # llm.sqlite3: calls and their day counters become llm_call rows.
    TableSpec(
        "llm",
        "llm_calls+cli_daily+cli_timeouts",
        "llm_call",
        (
            integer("id"),
            text("purpose"),
            text("backend"),
            text("model", nullable=True),
            text("outcome"),
            instant("started_at"),
            text("month"),
            integer("charged_nano"),
            text("cli_day", nullable=True),
            int4("input_tokens", nullable=True),
            int4("output_tokens", nullable=True),
            int4("duration_ms", nullable=True),
            document("detail"),
        ),
        ("id",),
        identity="id",
        loader=_llm_calls,
        count=_count_llm_calls,
    ),
    TableSpec(
        "llm",
        "llm_policy_backlog",
        "llm_policy_backlog",
        (text("source_id"), instant("blocked_at", ts_format=AUTO)),
        ("source_id",),
    ),
    # alerts.sqlite3
    TableSpec(
        "alert",
        "alert_log",
        "alert_log",
        (
            text("alert_id"),
            text("package_id"),
            text("thread_id"),
            text("basis"),
            instant("created_at"),
        ),
        ("alert_id",),
        row_id=True,
    ),
    TableSpec(
        "alert",
        "alert_delivery",
        "alert_delivery",
        (text("alert_id"), text("body", nullable=True), flag("projected")),
        ("alert_id",),
        references=("alert_id", "alert_log", "alert_id"),
    ),
    TableSpec(
        "alert",
        "alert_ack",
        "alert_ack",
        (text("device_id"), text("alert_id"), instant("received_at")),
        ("device_id", "alert_id"),
    ),
    TableSpec(
        "alert",
        "wiki_alert_events",
        "alert_wiki_event",
        (text("event_id"), text("alert_id")),
        ("event_id",),
        references=("alert_id", "alert_log", "alert_id"),
    ),
    TableSpec(
        "alert",
        "wiki_alert_seen",
        "alert_wiki_seen",
        (text("alert_id"),),
        ("alert_id",),
        references=("alert_id", "alert_log", "alert_id"),
    ),
    # mobile.sqlite3
    TableSpec(
        "mobile",
        "meta",
        "mobile_meta",
        (text("key"), text("value")),
        ("key",),
        upsert=True,
    ),
    TableSpec(
        "mobile",
        "devices",
        "mobile_device",
        (
            text("device_id"),
            text("label"),
            text("node_id"),
            text("login_name", nullable=True),
            text("token_hash"),
            text("scopes"),
            flag("executor", missing=False),
            instant("created_at", ts_format=US),
            instant("revoked_at", nullable=True, ts_format=US),
        ),
        ("device_id",),
        row_id=True,
    ),
    TableSpec(
        "mobile",
        "shepherds",
        "mobile_shepherd",
        (text("instance_id"), text("device_id"), text("transport")),
        ("instance_id",),
    ),
    TableSpec(
        "mobile",
        "operations",
        "mobile_operation",
        (
            text("operation_id"),
            text("kind"),
            text("device_id"),
            text("key"),
            text("content_hash"),
            text("status"),
            text("error", nullable=True),
            text("target_id"),
            int4("target_revision", nullable=True),
            text("payload", nullable=True),
            text("result", nullable=True),
            instant("created_at", ts_format=US),
            instant("updated_at", ts_format=US),
        ),
        ("operation_id",),
        row_id=True,
    ),
    TableSpec(
        "mobile",
        "feed",
        "mobile_feed",
        (
            integer("seq", minimum=1),
            text("kind"),
            text("resource_id"),
            int4("revision", nullable=True),
            text("op"),
            text("digest"),
            text("body", nullable=True),
        ),
        ("seq",),
        identity="seq",
        sqlite_sequence="feed",
    ),
    TableSpec(
        "mobile",
        "checkpoints",
        "mobile_checkpoint",
        (
            text("device_id"),
            text("epoch"),
            integer("seq"),
            instant("updated_at", ts_format=US),
        ),
        ("device_id",),
    ),
    TableSpec(
        "mobile",
        "staged",
        "mobile_staged",
        (
            text("capture_id"),
            text("device_id"),
            text("sha256"),
            integer("size"),
            instant("created_at", ts_format=US),
        ),
        ("capture_id",),
    ),
    # action-outbox.sqlite3
    TableSpec(
        "action",
        "actions",
        "action_outbox",
        (
            text("action_id"),
            text("idempotency_key"),
            text("kind"),
            text("thread_id"),
            integer("seq"),
            text("source_id"),
            int4("input_version"),
            text("payload"),
            text("lineage"),
            int4("position"),
            text(
                "status",
                allowed=frozenset({"pending", "completed", "failed", "skipped"}),
            ),
            int4("attempts", missing=0),
            real("next_attempt_at", nullable=True),
            text("error", nullable=True),
            text("external_id", nullable=True),
        ),
        ("action_id",),
        row_id=True,
    ),
    TableSpec(
        "action", "meta", "action_meta", (text("key"), integer("value")), ("key",)
    ),
    # spinner.sqlite3
    TableSpec(
        "spinner",
        "results",
        "spinner_result",
        (
            text("source_id"),
            text("version"),
            text("source"),
            text("parsed", nullable=True),
            text("thread", nullable=True),
        ),
        ("source_id", "version"),
    ),
    TableSpec(
        "spinner",
        "attempts",
        "spinner_attempt",
        (
            integer("id", minimum=1),
            text("source_id"),
            text("version"),
            int4("attempt"),
            text("stage"),
            text("status"),
            text("error_class", nullable=True),
            real("elapsed_seconds", nullable=True),
        ),
        ("id",),
        identity="id",
    ),
    # webex-provenance.sqlite3
    TableSpec(
        "webex",
        "provenance",
        "webex_provenance",
        (
            text("source_id"),
            text("body"),
            text("space_id", None),
            text("day", None, nullable=True),
        ),
        ("source_id",),
        derive=_webex_body,
    ),
    # archive_root/index.sqlite3 (before the dictionary's Webex backfill)
    TableSpec(
        "archive",
        "sources",
        "archive_source",
        (
            text("source_id"),
            text("sha256"),
            text("payload_ref"),
            text("source_json"),
            text("channel", None, nullable=True),
        ),
        ("source_id",),
        row_id=True,
        derive=_archive_channel,
    ),
    TableSpec(
        "archive",
        "captures",
        "archive_capture",
        (
            integer("seq", minimum=1),
            text("capture_id"),
            text("source_id"),
            text("sha256"),
            text("manifest_json"),
            text("receipt_json"),
            text("capture_host", nullable=True, missing=None),
        ),
        ("seq",),
        identity="seq",
        references=("source_id", "archive_source", "source_id"),
    ),
    # runtime.sqlite3: only finished Sources, as their final ``summarize``
    # stage row (ADR-054 supplement): the worker's reconcile never queues
    # them again (weaver.tracking.sources).
    TableSpec(
        "runtime",
        "sources",
        "pipeline_stage_run",
        (
            text("source_id"),
            text("state", old="status"),
            text("error_class", nullable=True),
            text("error_code", old=None, nullable=True),
            instant("finished_at", old="updated_at"),
            instant("updated_at", ts_format=AUTO),
        ),
        ("source_id",),
        file="runtime.sqlite3",
        fixed={"stage": "summarize", "attempt": 1},
        placeholder_ids=_STAGE_ID_BASE,
        derive=_final_error,
        keep=_done_or_failed,
        keep_rule="status not done/failed (queued again by the worker)",
        marked=False,
        count=_count_final,
    ),
    # pipeline.sqlite3: revision floors only (ADR-054 supplement)
    TableSpec(
        "pipeline",
        "items+revision_floors",
        "pipeline_revision_floor",
        (text("source_id"), int4("revision")),
        ("source_id",),
        file="pipeline.sqlite3",
        loader=_revision_floors,
        marked=False,
        count=_count_floors,
    ),
    # wiki.sqlite3
    TableSpec(
        "wiki", "page_ids", "wiki_page_id", (text("path"), text("id")), ("path",)
    ),
    TableSpec(
        "wiki",
        "pages",
        "wiki_page",
        (
            text("path"),
            blob("content"),
            text("rev"),
            flag("readonly"),
            text("candidate", nullable=True),
            real("since", nullable=True),
            real("mtime", nullable=True),
        ),
        ("path",),
        deferred_defaults={"version": 0},
    ),
    TableSpec(
        "wiki",
        "pending",
        "wiki_pending_edit",
        (text("rev"), text("payload")),
        ("rev",),
        row_id=True,
    ),
    TableSpec(
        "wiki",
        "human_edits",
        "wiki_human_edit",
        (text("rev"), text("payload")),
        ("rev",),
        row_id=True,
    ),
    TableSpec(
        "wiki",
        "binding",
        "wiki_binding",
        (text("vault"), text("folder")),
        ("vault", "folder"),
        max_rows=1,
    ),
    # wiki-compiler.sqlite3 (section compiler; also promotion history)
    *_compiler_tables("wiki_compiler", "wiki-compiler"),
    TableSpec(
        "wiki_compiler",
        "section_failures",
        "wiki_compiler_section_failure",
        (text("path"), text("section"), int4("attempts")),
        ("path", "section"),
    ),
    TableSpec(
        "wiki_compiler",
        "unclassified",
        "wiki_compiler_unclassified",
        (text("id"), real("first_seen"), text("payload")),
        ("id",),
        row_id=True,
    ),
    TableSpec(
        "wiki_compiler",
        "batches",
        "wiki_compiler_batch",
        (
            integer("seq"),
            text("fingerprint"),
            text("result"),
            text("bases"),
            instant("created_at", ts_format=AUTO),
        ),
        ("seq",),
    ),
    TableSpec(
        "wiki_compiler",
        "batch_failures",
        "wiki_compiler_batch_failure",
        (text("fingerprint"), text("reason")),
        ("fingerprint",),
    ),
    TableSpec(
        "wiki_compiler",
        "wiki_promotions",
        "wiki_compiler_promotion",
        (text("name"), text("payload"), flag("rejected", missing=False)),
        ("name",),
        row_id=True,
    ),
    TableSpec(
        "wiki_compiler",
        "wiki_project_corrections",
        "wiki_compiler_project_correction",
        (text("thread_id"), text("name"), text("payload")),
        ("thread_id",),
        row_id=True,
    ),
    TableSpec(
        "wiki_compiler",
        "wiki_project_activity",
        "wiki_compiler_project_activity",
        (text("name"), integer("archive_seq")),
        ("name",),
    ),
    # wiki-documents.sqlite3 (PARA document compiler)
    *_compiler_tables("wiki_documents", "wiki-documents"),
    TableSpec(
        "wiki_documents",
        "documents",
        "wiki_document",
        (
            text("key"),
            text("fingerprint"),
            text("title"),
            text("bullets"),
            text("cautions"),
        ),
        ("key",),
    ),
    TableSpec(
        "wiki_documents", "dirty", "wiki_document_dirty", (text("key"),), ("key",)
    ),
    TableSpec(
        "wiki_documents",
        "doc_failures",
        "wiki_document_failure",
        (text("fingerprint"), int4("attempts")),
        ("fingerprint",),
    ),
    TableSpec(
        "wiki_documents",
        "kept_old",
        "wiki_document_kept_old",
        (text("path"),),
        ("path",),
    ),
    # wiki-digest.sqlite3
    TableSpec(
        "wiki_digest",
        "pages",
        "wiki_digest_page",
        (text("path"), text("fingerprint")),
        ("path",),
    ),
    TableSpec(
        "wiki_digest",
        "bookmark",
        "wiki_digest_bookmark",
        (integer("seq"),),
        ("seq",),
        max_rows=1,
    ),
    _generations("wiki_digest", "wiki-digest"),
    TableSpec(
        "wiki_digest",
        "summaries",
        "wiki_digest_summary",
        (text("path"), text("text")),
        ("path",),
    ),
    TableSpec(
        "wiki_digest",
        "cards",
        "wiki_digest_card",
        (
            text("day"),
            text("key"),
            text("headline"),
            text("bullets"),
            text("thread_ids"),
        ),
        ("day", "key"),
    ),
    # wiki-feedback.sqlite3
    TableSpec(
        "wiki_feedback",
        "feedback",
        "wiki_feedback_item",
        (
            integer("seq", minimum=1),
            text("feedback_id"),
            text("client_key"),
            text("document_id"),
            text("page_key"),
            text("bullet_id", nullable=True),
            text("text"),
            text("chips"),
            text("status"),
            text("classification", nullable=True),
            text("result", nullable=True),
            text("thread_ids"),
            text("directive", nullable=True),
            flag("directive_active", missing=False),
            text("plan", nullable=True),
            int4("attempts", missing=0),
            flag("retract_pending", missing=False),
            instant("undone_at", nullable=True, missing=None, ts_format=US),
            text("undone_key", nullable=True, missing=None),
            instant("created_at", ts_format=US),
            instant("updated_at", ts_format=US),
        ),
        ("seq",),
        identity="seq",
        sqlite_sequence="feedback",
    ),
    TableSpec(
        "wiki_feedback",
        "changed",
        "wiki_feedback_changed",
        (text("page_key"),),
        ("page_key",),
    ),
    # wiki-checkbox.sqlite3
    TableSpec(
        "wiki_checkbox",
        "discard_alerts",
        "wiki_checkbox_discard_alert",
        (text("path"), text("digest")),
        ("path", "digest"),
    ),
    TableSpec(
        "wiki_checkbox",
        "rendered_done",
        "wiki_checkbox_rendered_done",
        (text("block"),),
        ("block",),
    ),
    # reference.sqlite3 (FTS tables are rebuilt as search/token_count)
    TableSpec(
        "reference",
        "files",
        "reference_file",
        (text("sphere"), text("path"), text("digest")),
        ("sphere", "path"),
    ),
    TableSpec(
        "reference",
        "chunks",
        "reference_chunk",
        (
            integer("id", minimum=1),
            text("sphere"),
            text("path"),
            text("heading"),
            int4("ordinal"),
            text("text"),
            document("tags", "tags_json"),
            text("folder"),
            document("links", "links_json"),
            text("frontmatter", "frontmatter_json"),
            text("search", None),
            int4("token_count", None),
        ),
        ("id",),
        identity="id",
        derive=_reference_search,
    ),
    TableSpec(
        "reference",
        "vault_state",
        "reference_vault_state",
        (text("sphere"), text("last_commit", nullable=True), instant("indexed_at")),
        ("sphere",),
    ),
    # fabric.sqlite3
    TableSpec(
        "fabric",
        "threads",
        "fabric_thread",
        (integer("seq", minimum=1), text("thread_id"), text("payload")),
        ("seq",),
    ),
    TableSpec(
        "fabric", "fabric_meta", "fabric_meta", (text("key"), text("value")), ("key",)
    ),
    TableSpec(
        "fabric",
        "web_tag_corrections",
        "fabric_web_tag_correction",
        (text("thread_id"),),
        ("thread_id",),
    ),
    # context.sqlite3
    TableSpec(
        "context",
        "wiki",
        "context_wiki_page",
        (text("name"), text("kind"), text("summary")),
        ("name",),
    ),
    TableSpec(
        "context",
        "wiki_alias",
        "context_wiki_alias",
        (text("name"), text("alias")),
        ("name", "alias"),
    ),
    TableSpec(
        "context",
        "learned",
        "context_learned_entry",
        (text("name"), text("kind")),
        ("name",),
        row_id=True,
    ),
    TableSpec(
        "context",
        "corrections",
        "context_correction",
        (text("observed"), text("name")),
        ("observed",),
    ),
    TableSpec(
        "context",
        "tree_nodes",
        "context_tree_node",
        (text("name"), text("kind"), text("sphere")),
        ("name",),
    ),
    TableSpec(
        "context",
        "edited",
        "context_edit",
        (text("name"), text("payload")),
        ("name",),
    ),
    TableSpec(
        "context",
        "project_lifecycle",
        "context_project_lifecycle",
        (
            text("name"),
            flag("promoted"),
            flag("archived"),
            flag("reverted", missing=False),
        ),
        ("name",),
    ),
    TableSpec(
        "context",
        "entry_origins",
        "context_entry_origin",
        (
            text("name"),
            text("source_ids"),
            Column(
                "unknown_webex_raw", "int", "unknown_webex", nullable=True, missing=None
            ),
            text("unknown_at", nullable=True, missing=None),
            flag("unknown_webex", None, nullable=True),
        ),
        ("name",),
        derive=_origin_flag,
    ),
    TableSpec(
        "context",
        "dismissed_tag_pairs",
        "context_dismissed_pair",
        (text("a"), text("b")),
        ("a", "b"),
    ),
    # proposals.sqlite3
    TableSpec(
        "proposals",
        "location_proposals",
        "proposal_location",
        (
            text("fingerprint"),
            text("proposal_id"),
            text("status", allowed=frozenset({"pending", "accepted", "rejected"})),
            instant("updated_at"),
            text("payload"),
        ),
        ("fingerprint",),
    ),
    # summary.sqlite3
    TableSpec(
        "summary",
        "packages",
        "summary_package",
        (text("id"), int4("revision"), text("package"), text("script")),
        ("id", "revision"),
        row_id=True,
    ),
    TableSpec(
        "summary",
        "source_times",
        "summary_source_time",
        (text("id"), text("occurred_at"), flag("is_fallback", missing=True)),
        ("id",),
    ),
    TableSpec(
        "summary",
        "contacts",
        "summary_contact",
        (text("id"), text("name")),
        ("id",),
    ),
    TableSpec(
        "summary",
        "reviews",
        "summary_review",
        (
            text("id"),
            int4("revision"),
            text("verdict"),
            text("prepared"),
            # A PREPARED review (side effects half replayed) is refused: the
            # old server applies it before it stops (migration 0010).
            text("stage", allowed=frozenset({"APPLIED"})),
        ),
        ("id", "revision"),
        row_id=True,
    ),
    # The stages a decided review closed (weaver.work.reviews), per Source.
    *(
        TableSpec(
            "summary",
            "reviews+packages",
            "pipeline_stage_run",
            (
                text("source_id"),
                text("state"),
                instant("finished_at", nullable=True, missing=None),
                instant("updated_at"),
            ),
            ("source_id",),
            fixed={"stage": stage, "attempt": 1},
            placeholder_ids=_STAGE_ID_BASE * (2 + index),
            loader=_decided_stage(stage),
            marked=False,
            count=_count_decided,
        )
        for index, stage in enumerate(DECIDED_STAGES)
    ),
    TableSpec(
        "summary",
        "superseded",
        "summary_superseded_source",
        (text("source_id"), text("by_source_id")),
        ("source_id",),
        row_id=True,
    ),
)

#: Columns read only to derive others; never written.
HELPER_COLUMNS: Mapping[str, frozenset[str]] = {
    "context_entry_origin": frozenset({"unknown_webex_raw", "unknown_at"}),
    "pipeline_stage_run": frozenset({"error_class"}),
}

#: Old tables left behind on purpose, per file, with the reason.
DROPPED: Mapping[str, Mapping[str, str]] = {
    "llm.sqlite3": {
        "cli_wiki_pauses": "the Wiki pause is derived from timed-out calls; the "
        "table only kept its warning from repeating",
    },
    "context.sqlite3": {
        "origin_config": "archive binding comes from the configuration",
        "hidden": "never read",
    },
    "mobile.sqlite3": {
        "transports": "files transport removed; every feature is HTTP",
    },
    "reextract.sqlite3": {
        "plans": "re-extraction journal, rebuilt; unfinished plans refuse",
        "runs": "re-extraction journal, rebuilt",
    },
    "runtime.sqlite3": {
        "batch_fallback": "rebuilt by the worker",
        "batch_daily": "rebuilt by the worker",
    },
    "summary.sqlite3": {
        # Each row is a finished package's review file still to write; the
        # package itself is in ``packages``, so nothing is lost.
        "pending_projections": "review file projection removed with files transport",
    },
    "wiki-compiler.sqlite3": {
        "wiki_evidence": "per-run search index, rebuilt in memory",
        "wiki_evidence_tags": "per-run search index, rebuilt in memory",
    },
}
#: Old files never opened: their state is rebuilt (ADR-054).
NOT_OPENED: Mapping[str, str] = {
    "wiki-queries.sqlite3": "query page bookmark, rebuilt from Fabric",
}
#: Prefixes of SQLite-internal or FTS tables, rebuilt or meaningless.
DROPPED_PREFIXES = ("sqlite_", "chunks_fts", "wiki_evidence_fts")

#: Expected ``PRAGMA user_version`` of files whose stores checked it.
USER_VERSIONS: Mapping[str, frozenset[int]] = {
    "fabric.sqlite3": frozenset({2}),
    "context.sqlite3": frozenset({2}),
    # Version 1 lacks captures.capture_host (imported as NULL, as the old
    # store's upgrade did).
    "index.sqlite3": frozenset({1, 2}),
}

#: Areas every old server has: when some of these files are missing, the
#: configured roots are wrong (or the copy is incomplete) and the import
#: refuses instead of moving part of the state.
CORE_FILES = (
    "fabric.sqlite3",
    "context.sqlite3",
    "summary.sqlite3",
    "mobile.sqlite3",
    "index.sqlite3",
)

#: Files read only to refuse unsafe states, never imported.
CHECKED_ONLY = ("reextract.sqlite3",)
