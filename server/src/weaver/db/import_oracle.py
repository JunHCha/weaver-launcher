"""The old state read straight from the SQLite files, for the import's checks.

These values never pass through the import's conversion code
(``weaver.db.import_tables``): they come from the simplest SQL on the old
files, and ``compare`` checks them against what the new stores (or, where a
store would parse a domain document, plain SQL on PostgreSQL) report after
the import. A conversion bug therefore shows up as a difference instead of
being compared with itself.
"""

import hashlib
import sqlite3
import struct
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from weaver.db.conn import Conn
from weaver.db.database import UnitOfWork
from weaver.db.import_tables import TABLES, TableSpec

Files = Mapping[str, tuple[sqlite3.Connection, set[str]]]


def clean(value: Any) -> Any:
    """The one change the import makes on purpose: NUL -> U+FFFD in text."""
    if isinstance(value, str):
        return value.replace("\x00", "�")
    if isinstance(value, tuple | list):
        return type(value)(clean(item) for item in value)
    return value


def _bits(value: float | None) -> str | None:
    return None if value is None else struct.pack(">d", float(value)).hex()


@dataclass
class Oracle:
    #: Old row count per table spec label (+ scope), after its filter rule.
    counts: dict[str, int] = field(default_factory=dict)
    values: dict[str, Any] = field(default_factory=dict)


def count_key(spec: TableSpec) -> str:
    scope = spec.fixed.get("scope") or spec.fixed.get("stage")
    return f"{spec.label}->{spec.new}" + (f"[{scope}]" if scope else "")


def _rows(
    files: Files, name: str, table: str, query: str
) -> list[tuple[Any, ...]] | None:
    if name not in files:
        return None
    conn, tables = files[name]
    if table not in tables:
        return []
    return [clean(tuple(row)) for row in conn.execute(query).fetchall()]


def _has_column(files: Files, name: str, table: str, column: str) -> bool:
    conn, tables = files[name]
    if table not in tables:
        return False
    return any(
        row[1] == column for row in conn.execute(f'PRAGMA table_info("{table}")')
    )


def read_oracle(files: Files) -> Oracle:
    oracle = Oracle()
    for spec in TABLES:
        if spec.file_name not in files or spec.upsert:
            continue
        conn, tables = files[spec.file_name]
        if spec.count is not None:
            count = spec.count(conn, tables)
        elif spec.old in tables:
            count = int(
                conn.execute(f'SELECT count(*) FROM "{spec.old}"').fetchone()[0]
            )
        elif spec.fallback is not None:
            count = len(spec.fallback(conn)[0])
        else:
            count = 0
        oracle.counts[count_key(spec)] = count
    v = oracle.values

    def put(key: str, name: str, table: str, query: str) -> None:
        rows = _rows(files, name, table, query)
        if rows is not None:
            v[key] = rows

    put(
        "fabric.threads",
        "fabric.sqlite3",
        "threads",
        "SELECT seq, payload FROM threads ORDER BY seq",
    )
    put(
        "fabric.meta",
        "fabric.sqlite3",
        "fabric_meta",
        "SELECT key, value FROM fabric_meta",
    )
    put("mobile.meta", "mobile.sqlite3", "meta", "SELECT key, value FROM meta")
    put("mobile.feed", "mobile.sqlite3", "feed", "SELECT seq FROM feed")
    put(
        "mobile.devices",
        "mobile.sqlite3",
        "devices",
        "SELECT device_id, revoked_at IS NULL, executor FROM devices",
    )
    put(
        "mobile.operations",
        "mobile.sqlite3",
        "operations",
        "SELECT operation_id, kind, key, status FROM operations",
    )
    put(
        "mobile.checkpoints",
        "mobile.sqlite3",
        "checkpoints",
        "SELECT device_id, epoch, seq FROM checkpoints",
    )
    put(
        "wiki.pages",
        "wiki.sqlite3",
        "pages",
        "SELECT path, content, mtime FROM pages",
    )
    put(
        "wiki.pending",
        "wiki.sqlite3",
        "pending",
        "SELECT rev FROM pending ORDER BY rowid",
    )
    put(
        "wiki.human",
        "wiki.sqlite3",
        "human_edits",
        "SELECT rev FROM human_edits ORDER BY rowid",
    )
    put(
        "llm.months",
        "llm.sqlite3",
        "llm_calls",
        "SELECT month, SUM(charged_nano) FROM llm_calls GROUP BY month",
    )
    put(
        "llm.ids", "llm.sqlite3", "llm_calls", "SELECT id FROM llm_calls ORDER BY rowid"
    )
    if "llm.sqlite3" in files and "cli_daily" in files["llm.sqlite3"][1]:
        # A file without the table predates the subscription CLI: nothing to
        # compare (the import then keeps the slots its calls took).
        put("llm.daily", "llm.sqlite3", "cli_daily", "SELECT day, calls FROM cli_daily")
    put(
        "llm.timeouts",
        "llm.sqlite3",
        "cli_timeouts",
        "SELECT day, calls FROM cli_timeouts",
    )
    if "llm.timeouts" in v and "llm.ids" in v:
        conn, tables = files["llm.sqlite3"]
        if "cli_timeouts" not in tables:
            # The old Ledger built the table from the calls on first open.
            v["llm.timeouts"] = [
                tuple(row)
                for row in conn.execute(
                    "SELECT date(json_extract(record, '$.started_at'), 'localtime'),"
                    " COUNT(*) FROM llm_calls WHERE json_valid(record)"
                    " AND json_extract(record, '$.status') = 'timeout'"
                    " AND json_extract(record, '$.backend')"
                    " IN ('claude_cli', 'codex_cli')"
                    " AND json_extract(record, '$.attempts') > 0"
                    " AND date(json_extract(record, '$.started_at'), 'localtime')"
                    " IS NOT NULL"
                    " GROUP BY 1"
                )
            ]
    put("action.meta", "action-outbox.sqlite3", "meta", "SELECT key, value FROM meta")
    put(
        "action.ids",
        "action-outbox.sqlite3",
        "actions",
        "SELECT action_id, status FROM actions",
    )
    if "context.sqlite3" in files:
        for key, table, query in (
            ("context_wiki_page", "wiki", "SELECT name, kind, summary FROM wiki"),
            ("context_wiki_alias", "wiki_alias", "SELECT name, alias FROM wiki_alias"),
            ("context_learned_entry", "learned", "SELECT name, kind FROM learned"),
            (
                "context_correction",
                "corrections",
                "SELECT observed, name FROM corrections",
            ),
            (
                "context_tree_node",
                "tree_nodes",
                "SELECT name, kind, sphere FROM tree_nodes",
            ),
            ("context_edit", "edited", "SELECT name, payload FROM edited"),
            (
                "context_dismissed_pair",
                "dismissed_tag_pairs",
                "SELECT a, b FROM dismissed_tag_pairs",
            ),
        ):
            put(f"context.{key}", "context.sqlite3", table, query)
        reverted = (
            "reverted"
            if _has_column(files, "context.sqlite3", "project_lifecycle", "reverted")
            else "0"
        )
        put(
            "context.context_project_lifecycle",
            "context.sqlite3",
            "project_lifecycle",
            f"SELECT name, promoted != 0, archived != 0, {reverted} != 0"
            " FROM project_lifecycle",
        )
        # Rows the import keeps as they are (no backfill applies to them).
        flag = (
            "unknown_webex"
            if _has_column(files, "context.sqlite3", "entry_origins", "unknown_webex")
            else "NULL"
        )
        put(
            "context.origins",
            "context.sqlite3",
            "entry_origins",
            f"SELECT name, source_ids, {flag} FROM entry_origins"
            f" WHERE {flag} IS NOT NULL OR unknown_at IS NULL",
        )
    if "summary.sqlite3" in files:
        fallback = (
            "is_fallback"
            if _has_column(files, "summary.sqlite3", "source_times", "is_fallback")
            else "1"
        )
        for key, table, query in (
            (
                "summary_package",
                "packages",
                "SELECT id, revision, package, script FROM packages",
            ),
            (
                "summary_source_time",
                "source_times",
                f"SELECT id, occurred_at, {fallback} != 0 FROM source_times",
            ),
            ("summary_contact", "contacts", "SELECT id, name FROM contacts"),
            (
                "summary_review",
                "reviews",
                "SELECT id, revision, verdict, prepared, stage FROM reviews",
            ),
            (
                "summary_superseded_source",
                "superseded",
                "SELECT source_id, by_source_id FROM superseded",
            ),
        ):
            put(f"summary.{key}", "summary.sqlite3", table, query)
        put(
            "summary.order",
            "summary.sqlite3",
            "packages",
            "SELECT id, revision FROM packages ORDER BY rowid",
        )
    put(
        "proposals",
        "proposals.sqlite3",
        "location_proposals",
        "SELECT fingerprint, proposal_id, status, payload FROM location_proposals",
    )
    put(
        "alerts.log",
        "alerts.sqlite3",
        "alert_log",
        "SELECT alert_id, basis FROM alert_log",
    )
    put(
        "alerts.ack",
        "alerts.sqlite3",
        "alert_ack",
        "SELECT device_id, alert_id FROM alert_ack",
    )
    put(
        "spinner.results",
        "spinner.sqlite3",
        "results",
        "SELECT source_id, version, thread FROM results",
    )
    put(
        "feedback",
        "wiki-feedback.sqlite3",
        "feedback",
        "SELECT seq, feedback_id, status FROM feedback ORDER BY seq",
    )
    put(
        "archive.sources",
        "index.sqlite3",
        "sources",
        "SELECT source_id, sha256 FROM sources ORDER BY rowid",
    )
    put(
        "archive.captures",
        "index.sqlite3",
        "captures",
        "SELECT seq, capture_id, source_id FROM captures ORDER BY seq",
    )
    return oracle


def _sql(conn: Conn, query: str) -> list[tuple[Any, ...]]:
    return [tuple(row.values()) for row in conn.execute(query).fetchall()]


def compare(uow: UnitOfWork, oracle: Oracle, *, backfilled: int) -> list[str]:
    """Differences between the old files and what PostgreSQL now reports."""
    from psycopg import sql

    failures: list[str] = []
    conn = uow.conn
    v = oracle.values

    def check(ok: bool, message: str) -> None:
        if not ok:
            failures.append(message)

    for spec in TABLES:
        key = count_key(spec)
        if key not in oracle.counts:
            continue
        where: sql.Composable = sql.SQL("")
        params: list[Any] = []
        if spec.fixed:
            where = sql.SQL(" WHERE ") + sql.SQL(" AND ").join(
                sql.SQL("{} = %s").format(sql.Identifier(name)) for name in spec.fixed
            )
            params = list(spec.fixed.values())
        row = conn.execute(
            sql.SQL("SELECT count(*) AS n FROM {}{}").format(
                sql.Identifier(spec.new), where
            ),
            params,
        ).fetchone()
        found = int(row["n"]) if row else 0
        if spec.new == "context_entry_origin":
            found -= backfilled
        if spec.new == "llm_call":
            found -= _sql(
                conn,
                "SELECT count(*) FROM llm_call WHERE purpose LIKE 'legacy.%'",
            )[0][0]
        check(
            found == oracle.counts[key],
            f"{spec.new}: {found} rows, the old file has {oracle.counts[key]}",
        )

    if "fabric.threads" in v:
        from weaver.fabric.store import FabricStore

        fabric = FabricStore(uow)
        threads = [(int(s), str(p)) for s, p in v["fabric.threads"]]
        check(fabric.payloads() == threads, "Fabric: Thread log differs")
        check(
            fabric.head() == (threads[-1][0] if threads else 0), "Fabric: head differs"
        )
        check(
            fabric.epoch() == dict(v["fabric.meta"]).get("epoch"),
            "Fabric: epoch differs",
        )
    if "mobile.meta" in v:
        from weaver.mobile.store import MobileStore

        mobile = MobileStore(uow)
        meta = dict(v["mobile.meta"])
        stored = dict(_sql(conn, "SELECT key, value FROM mobile_meta"))
        check(
            all(stored.get(k) == value for k, value in meta.items()),
            "mobile: meta values differ",
        )
        if "server_id" in meta:
            check(mobile.server_id == meta["server_id"], "mobile: server_id differs")
        if "feed_epoch" in meta:
            check(mobile.feed_epoch == meta["feed_epoch"], "mobile: feed_epoch differs")
        head = max((int(s) for (s,) in v.get("mobile.feed", [])), default=0)
        floor = meta.get("feed_floor", "")
        head = max(head, int(floor) if str(floor).isdigit() else 0)
        check(mobile.feed_head() == head, "mobile: feed head differs")
        devices = sorted(
            (d, bool(a), bool(e)) for d, a, e in v.get("mobile.devices", [])
        )
        check(
            sorted((d.device_id, d.active, d.executor) for d in mobile.devices())
            == devices,
            "mobile: paired devices differ",
        )
        for op_id, kind, op_key, status in v.get("mobile.operations", []):
            operation = mobile.operation(op_id)
            check(
                operation is not None
                and (operation.kind, operation.key, operation.status)
                == (kind, op_key, status),
                f"mobile: operation {op_id} differs",
            )
        for device, epoch, seq in v.get("mobile.checkpoints", []):
            check(
                mobile.checkpoint(device) == (epoch, seq),
                "mobile: a checkpoint differs",
            )
    if "wiki.pages" in v:
        from weaver.wiki.store import WikiPages

        def page(content: bytes, mtime: float | None) -> tuple[str, str | None]:
            return hashlib.sha256(content).hexdigest(), _bits(mtime)

        old = {path: page(content, mtime) for path, content, mtime in v["wiki.pages"]}
        new = {row.path: page(row.content, row.mtime) for row in WikiPages(uow).rows()}
        check(old == new, "Wiki: page baselines or mtimes differ")
        check(
            _sql(conn, "SELECT rev FROM wiki_pending_edit ORDER BY row_id")
            == v["wiki.pending"],
            "Wiki: pending edits or their order differ",
        )
        check(
            _sql(conn, "SELECT rev FROM wiki_human_edit ORDER BY row_id")
            == v["wiki.human"],
            "Wiki: human edit history or its order differs",
        )
    if "llm.months" in v:
        from weaver.llm.ledger import Ledger

        ledger = Ledger(uow)
        for month, total in v["llm.months"]:
            check(
                ledger.month_total(month) == total,
                f"LLM: monthly total differs for {month}",
            )
        check(
            _sql(
                conn,
                "SELECT detail -> 'legacy_import' ->> 'id' FROM llm_call"
                " WHERE purpose NOT LIKE 'legacy.%' ORDER BY id",
            )
            == v["llm.ids"],
            "LLM: call order differs",
        )
        check(
            sum(not r["task"].startswith("legacy.") for r in ledger.records())
            == len(v["llm.ids"]),
            "LLM: record count differs",
        )
        recorded_days = [
            str(day)
            for (day,) in _sql(
                conn,
                "SELECT DISTINCT cli_day FROM llm_call WHERE cli_day IS NOT NULL",
            )
        ]
        for key, count, label in (
            ("llm.daily", ledger.daily_calls, "daily CLI calls"),
            ("llm.timeouts", ledger.daily_timeouts, "CLI timeouts"),
        ):
            if key not in v:
                continue
            expected = {str(day): calls for day, calls in v[key]}
            for day in sorted(set(expected) | set(recorded_days)):
                check(
                    count(day) == expected.get(day, 0),
                    f"LLM: {label} differ for {day}",
                )
    if "action.meta" in v:
        from weaver.action.outbox import ActionOutbox

        outbox = ActionOutbox(uow)
        meta_values = dict(v["action.meta"])
        check(outbox.cursor() == meta_values.get("cursor", 0), "Action: cursor differs")
        check(
            outbox.baseline() == meta_values.get("baseline"), "Action: baseline differs"
        )
        check(
            sorted(_sql(conn, "SELECT action_id, status FROM action_outbox"))
            == sorted(v["action.ids"]),
            "Action: Actions differ",
        )
    if "context.context_learned_entry" in v:
        from weaver.context import ContextDictionary

        stored_rows: dict[str, list[tuple[Any, ...]]] = {}
        for item in ContextDictionary(uow, archive=None).fingerprint_rows():
            stored_rows.setdefault(str(item[0]), []).append(tuple(item[1:]))
        for table in (
            "context_wiki_page",
            "context_wiki_alias",
            "context_learned_entry",
            "context_correction",
            "context_tree_node",
            "context_edit",
            "context_dismissed_pair",
            "context_project_lifecycle",
        ):
            old_rows = sorted(
                tuple(
                    bool(x) if isinstance(x, int) and table.endswith("lifecycle") else x
                    for x in r
                )
                for r in v.get(f"context.{table}", [])
            )
            check(
                sorted(stored_rows.get(table, [])) == old_rows,
                f"dictionary: {table} differs",
            )
        origins = {row[0]: row for row in stored_rows.get("context_entry_origin", [])}
        for name, source_ids, flag in v.get("context.origins", []):
            check(
                origins.get(name)
                == (name, source_ids, None if flag is None else bool(flag)),
                "dictionary: an entry origin differs",
            )
    if "summary.summary_package" in v:
        from weaver.loom.summary_state import SummaryJournal

        journal = SummaryJournal(uow)
        journal_rows: dict[str, list[tuple[Any, ...]]] = {}
        for item in journal.fingerprint_rows():
            journal_rows.setdefault(str(item[0]), []).append(tuple(item[1:]))
        for table in (
            "summary_package",
            "summary_source_time",
            "summary_contact",
            "summary_review",
            "summary_superseded_source",
        ):
            old_rows = [
                tuple(
                    bool(x) if table == "summary_source_time" and i == 2 else x
                    for i, x in enumerate(r)
                )
                for r in v.get(f"summary.{table}", [])
            ]
            check(
                sorted(journal_rows.get(table, []), key=repr)
                == sorted(old_rows, key=repr),
                f"review history: {table} differs",
            )
        check(
            _sql(conn, "SELECT id, revision FROM summary_package ORDER BY row_id")
            == v["summary.order"],
            "review history: package order differs",
        )
    if "proposals" in v:
        check(
            sorted(
                _sql(
                    conn,
                    "SELECT fingerprint, proposal_id, status, payload FROM proposal_location",
                )
            )
            == sorted(v["proposals"]),
            "location proposals differ",
        )
    if "alerts.log" in v:
        from weaver.alert.history import AlertHistory

        alerts = AlertHistory(uow)
        for alert_id, basis in v["alerts.log"]:
            check(
                alerts.issued(alert_id) and alerts.basis(alert_id) == basis,
                f"alerts: {alert_id} differs",
            )
        check(
            sorted(_sql(conn, "SELECT device_id, alert_id FROM alert_ack"))
            == sorted(v.get("alerts.ack", [])),
            "alerts: acknowledgements differ",
        )
    if "spinner.results" in v:
        from weaver.spinner.pipeline import RESULT_COLUMNS, SpinnerResults

        results = SpinnerResults(uow).fingerprint_rows()
        width = len(RESULT_COLUMNS)
        position = {name: i for i, name in enumerate(RESULT_COLUMNS)}
        spinner = sorted(
            (r[position["source_id"]], r[position["version"]], r[position["thread"]])
            for r in results
            if len(r) == width
        )
        check(spinner == sorted(v["spinner.results"]), "Spinner: results differ")
    if "feedback" in v:
        check(
            _sql(
                conn,
                "SELECT seq, feedback_id, status FROM wiki_feedback_item ORDER BY seq",
            )
            == v["feedback"],
            "feedback: items or their order differ",
        )
    if "archive.sources" in v:
        from weaver.archive.store import ArchiveIndex

        archive = ArchiveIndex(uow)
        check(
            [source_id for source_id, _ in archive.source_rows()]
            == [source_id for source_id, _ in v["archive.sources"]],
            "archive: Sources or their order differ",
        )
        check(
            _sql(conn, "SELECT source_id, sha256 FROM archive_source ORDER BY row_id")
            == v["archive.sources"],
            "archive: Source digests differ",
        )
        check(
            _sql(
                conn,
                "SELECT seq, capture_id, source_id FROM archive_capture ORDER BY seq",
            )
            == v["archive.captures"],
            "archive: captures differ",
        )
    return failures
