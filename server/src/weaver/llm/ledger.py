"""Atomic monthly reservations and redacted call records, shared across clients.

Integers are nano-USD so reservations never lose cents to float rounding.
A crash leaves its reservation intact. Unknown billed usage is never zeroed.
Tables: ``llm_ledger_*`` and ``llm_policy_backlog`` (migration 0002).
"""

import logging
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import RLock
from typing import Any
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from weaver.db.conn import Conn
from weaver.db.database import Database, UnitOfWork
from weaver.db.store import Store, storable

from .errors import BudgetExceeded, WikiTimeoutBudgetExceeded

logger = logging.getLogger(__name__)
NANO_USD = 1_000_000_000
_TABLES = (
    "llm_ledger_call",
    "llm_ledger_cli_daily",
    "llm_ledger_cli_timeout",
    "llm_ledger_wiki_pause",
    "llm_policy_backlog",
)


def _jsonb(record: dict[str, Any]) -> Jsonb:
    return Jsonb(storable(record))


class Ledger(Store):
    lock_name = "llm_ledger"

    def __init__(
        self,
        source: Database | UnitOfWork,
        *,
        warn_usd: float = 15,
        stop_usd: float = 20,
    ) -> None:
        if not 0 <= warn_usd <= stop_usd:
            raise ValueError("invalid budget limits")
        super().__init__(source)
        self.warn_usd = warn_usd
        self.stop_usd = stop_usd

    def policy_block(self, source_ids: frozenset[str]) -> None:
        blocked_at = self.clock().astimezone(UTC)
        with self._write() as conn, conn.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO llm_policy_backlog (source_id, blocked_at)"
                " VALUES (%s, %s) ON CONFLICT (source_id) DO NOTHING",
                [(sid, blocked_at) for sid in sorted(source_ids)],
            )

    def policy_backlog(self) -> list[tuple[str, str]]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT source_id, blocked_at FROM llm_policy_backlog"
                ' ORDER BY source_id COLLATE "C"'
            ).fetchall()
        return [
            (str(row["source_id"]), row["blocked_at"].astimezone(UTC).isoformat())
            for row in rows
        ]

    def policy_resume(self, reviewed: list[tuple[str, str]]) -> None:
        """Resume only the exact reviewed rows; later denied work stays queued."""
        if not reviewed:
            raise ValueError("empty policy backlog selection")
        with self._write() as conn:
            for sid, at in reviewed:
                row = conn.execute(
                    "SELECT blocked_at FROM llm_policy_backlog WHERE source_id=%s",
                    (sid,),
                ).fetchone()
                if row is None or row["blocked_at"] != datetime.fromisoformat(at):
                    raise ValueError("policy backlog changed; review again")
            with conn.cursor() as cursor:
                cursor.executemany(
                    "DELETE FROM llm_policy_backlog WHERE source_id=%s",
                    [(sid,) for sid, _ in reviewed],
                )

    @staticmethod
    def _reservation_total(conn: Conn, month: str) -> int:
        row = conn.execute(
            "SELECT COALESCE(SUM(charged_nano), 0) AS total FROM llm_ledger_call"
            " WHERE month=%s",
            (month,),
        ).fetchone()
        assert row is not None
        return int(row["total"])

    def reserve(self, record: dict[str, Any], amount: int) -> str:
        call_id = uuid4().hex
        month = self.clock().astimezone(UTC).strftime("%Y-%m")
        with self._write() as conn:
            total = self._reservation_total(conn, month)
            blocked = total + amount > round(self.stop_usd * NANO_USD)
            if blocked:
                record["status"] = BudgetExceeded.code
            held = 0 if blocked else amount
            record["budget_held_usd"] = held / NANO_USD
            conn.execute(
                "INSERT INTO llm_ledger_call (id, month, charged_nano, record)"
                " VALUES (%s, %s, %s, %s)",
                (call_id, month, held, _jsonb(record)),
            )
        if record["status"] != "pending":
            self._log_call(record)
        if blocked:
            raise BudgetExceeded()
        if total + amount >= round(self.warn_usd * NANO_USD):
            # Only fixed text: no prompt, credential, provider body or task value.
            logger.warning("LLM monthly budget warning threshold reached")
        return call_id

    def wiki_available(self, day: str, limit: int) -> bool:
        """Check before reservations; persist warning deduplication across restarts."""
        with self._write() as conn:
            row = conn.execute(
                "SELECT calls FROM llm_ledger_cli_timeout WHERE day=%s", (day,)
            ).fetchone()
            if not row or int(row["calls"]) * 2 < limit:
                return True
            first = (
                conn.execute(
                    "INSERT INTO llm_ledger_wiki_pause (day) VALUES (%s)"
                    " ON CONFLICT (day) DO NOTHING",
                    (day,),
                ).rowcount
                == 1
            )
        if first:
            logger.warning("Wiki CLI paused: daily timeout allowance reached")
        return False

    def take_daily_call(self, day: str, limit: int, *, wiki: bool = False) -> bool:
        """Atomically count one subscription CLI call; False once at the cap."""
        with self._write() as conn:
            if wiki:
                timeouts = conn.execute(
                    "SELECT calls FROM llm_ledger_cli_timeout WHERE day=%s", (day,)
                ).fetchone()
                if timeouts and int(timeouts["calls"]) * 2 >= limit:
                    raise WikiTimeoutBudgetExceeded()
            row = conn.execute(
                "SELECT calls FROM llm_ledger_cli_daily WHERE day=%s", (day,)
            ).fetchone()
            calls = int(row["calls"]) if row else 0
            if calls >= limit:
                return False
            conn.execute(
                "INSERT INTO llm_ledger_cli_daily (day, calls) VALUES (%s, 1)"
                " ON CONFLICT (day) DO UPDATE"
                " SET calls = llm_ledger_cli_daily.calls + 1",
                (day,),
            )
        return True

    def refund_daily_call(self, day: str) -> None:
        """Return one rejected subscription call to its original day."""
        with self._write() as conn:
            conn.execute(
                "UPDATE llm_ledger_cli_daily SET calls = GREATEST(calls - 1, 0)"
                " WHERE day=%s",
                (day,),
            )

    def finish(self, call_id: str, record: dict[str, Any], charge: int) -> None:
        record["budget_held_usd"] = charge / NANO_USD
        with self._write() as conn:
            previous = conn.execute(
                "SELECT record->>'status' AS status FROM llm_ledger_call WHERE id=%s",
                (call_id,),
            ).fetchone()
            if (
                record.get("status") == "timeout"
                and record.get("cli_day")
                and previous
                and previous["status"] == "pending"
            ):
                conn.execute(
                    "INSERT INTO llm_ledger_cli_timeout (day, calls) VALUES (%s, 1)"
                    " ON CONFLICT (day) DO UPDATE"
                    " SET calls = llm_ledger_cli_timeout.calls + 1",
                    (record["cli_day"],),
                )
            conn.execute(
                "UPDATE llm_ledger_call SET charged_nano=%s, record=%s WHERE id=%s",
                (charge, _jsonb(record), call_id),
            )

        self._log_call(record)

    def _log_call(self, record: dict[str, Any]) -> None:
        if not logger.isEnabledFor(logging.INFO):
            return
        if not {"task", "backend", "status", "elapsed_seconds"} <= record.keys():
            return
        # The call's own local day, as the clients counted it (not the store clock).
        day = (
            record.get("cli_day")
            or (
                datetime.fromisoformat(record["started_at"]).astimezone()
                if "started_at" in record
                else self.clock().astimezone()
            )
            .date()
            .isoformat()
        )
        with self._read() as conn:
            row = conn.execute(
                "SELECT calls FROM llm_ledger_cli_daily WHERE day=%s", (day,)
            ).fetchone()
        today = int(row["calls"]) if row else 0
        if record["backend"] == "anthropic":
            # API calls retain their monetary budget; the CLI cap does not apply.
            today = sum(
                1
                for item in self.records()
                if item.get("backend") == "anthropic"
                and item.get("attempts", 0) > 0
                and datetime.fromisoformat(item["started_at"])
                .astimezone()
                .date()
                .isoformat()
                == day
            )
        usage = record.get("usage", [])

        def tokens(name: str) -> str:
            if not usage:
                return "?"
            count = sum(item.get(name, 0) for item in usage)
            return f"{count / 1000:.1f}K" if count >= 1000 else str(count)

        logger.info(
            "%s %s %s %.1fs in=%s out=%s (today %s/%s)",
            record["task"],
            record["backend"],
            record["status"],
            record["elapsed_seconds"],
            tokens("input_tokens"),
            tokens("output_tokens"),
            today,
            record.get("daily_cap", "-"),
        )

    def records(self) -> list[dict[str, Any]]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT record FROM llm_ledger_call ORDER BY row_id"
            ).fetchall()
        return [dict(row["record"]) for row in rows]


class MemoryLedger(Ledger):
    """Dry-run accounting with existing budget/cap reservations copied read-only.

    New calls still obey the configured caps during this invocation, but never
    update the persistent ledger: a dedicated session copies the ledger tables
    into temporary tables, which shadow the real ones for that session only and
    disappear with it.
    """

    def __init__(self, database: Database) -> None:
        self._memory_lock = RLock()
        conn = psycopg.connect(database.url, autocommit=True, row_factory=dict_row)
        try:
            _shadow_tables(conn)
        except BaseException:
            conn.close()
            raise
        # Same SQL as Ledger, on a session that sees only the shadow copies.
        super().__init__(UnitOfWork(conn, database.clock))
        self._closer = weakref.finalize(self, conn.close)

    def close(self) -> None:
        self._closer()

    @contextmanager
    def _tx(self) -> Iterator[Conn]:
        with self._memory_lock, super()._tx() as conn:
            yield conn

    @contextmanager
    def _read(self) -> Iterator[Conn]:
        with self._memory_lock, super()._read() as conn:
            yield conn

    @contextmanager
    def _snapshot(self) -> Iterator[Conn]:
        with self._memory_lock, super()._snapshot() as conn:
            yield conn


def _shadow_tables(conn: Conn) -> None:
    """Session-private copies; unqualified names then resolve to ``pg_temp``."""
    row = conn.execute("SELECT current_schema() AS name").fetchone()
    assert row is not None
    schema = sql.Identifier(row["name"])
    conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    with conn.transaction():
        for name in _TABLES:
            table = sql.Identifier(name)
            conn.execute(
                sql.SQL("CREATE TEMP TABLE {} (LIKE {}.{} INCLUDING ALL)").format(
                    table, schema, table
                )
            )
            conn.execute(
                sql.SQL(
                    "INSERT INTO pg_temp.{} OVERRIDING SYSTEM VALUE SELECT * FROM {}.{}"
                ).format(table, schema, table)
            )
        conn.execute(
            "SELECT setval(pg_get_serial_sequence('pg_temp.llm_ledger_call', 'row_id'),"
            " COALESCE((SELECT max(row_id) FROM pg_temp.llm_ledger_call), 0) + 1,"
            " false)"
        )
    conn.isolation_level = None
