"""Per-source runtime progress; never source text.

Records which archived Sources the resident loop finished (``done``), which
wait for an LLM (``waiting_llm``), which failed permanently (``failed``) and
which retry after a backoff (``retry``). Spinner, Loom and the archive keep their
own durable completion state; this ledger only avoids re-handing finished work
to them. Tables: ``runtime_source``, ``runtime_batch_fallback`` and
``runtime_batch_day``.
"""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from weaver.db.store import Store

type Status = Literal["done", "waiting_llm", "failed", "retry"]

#: Columns of a ``runtime_source`` row, in the order backups record them.
SOURCE_COLUMNS = (
    "source_id",
    "status",
    "error_class",
    "attempts",
    "contract_failures",
    "next_attempt_at",
    "updated_at",
    "timeout_failures",
)


@dataclass(frozen=True)
class Progress:
    status: Status
    attempts: int
    contract_failures: int
    next_attempt_at: float | None
    timeout_failures: int = 0


def _instant(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


class RuntimeLedger(Store):
    lock_name = "runtime"

    def batch_fallback_ids(self) -> set[str]:
        """Sources rejected by a batch stay on the individual path across restarts."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT source_id FROM runtime_batch_fallback"
            ).fetchall()
        return {str(row["source_id"]) for row in rows}

    def batch_paused(self, day: str) -> bool:
        with self._read() as conn:
            row = conn.execute(
                "SELECT consecutive_failures FROM runtime_batch_day WHERE day=%s",
                (day,),
            ).fetchone()
        return row is not None and int(row["consecutive_failures"]) >= 2

    def mark_batch_fallback(self, source_id: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO runtime_batch_fallback VALUES (%s) ON CONFLICT DO NOTHING",
                (source_id,),
            )

    def clear_batch_fallback(self, source_ids: frozenset[str]) -> None:
        with self._tx() as conn:
            conn.execute(
                "DELETE FROM runtime_batch_fallback WHERE source_id = ANY(%s)",
                (sorted(source_ids),),
            )

    def record_batch_result(
        self,
        day: str,
        failed: frozenset[str],
        *,
        whole_failure: bool,
        pending: frozenset[str] = frozenset(),
    ) -> None:
        """Atomically remember fallbacks and update the day's failure streak."""
        with self._write() as conn:
            for source_id in sorted(failed | pending):
                conn.execute(
                    "INSERT INTO runtime_batch_fallback VALUES (%s)"
                    " ON CONFLICT DO NOTHING",
                    (source_id,),
                )
            conn.execute(
                "INSERT INTO runtime_batch_day VALUES (%s, %s)"
                " ON CONFLICT (day) DO UPDATE SET consecutive_failures="
                "CASE WHEN excluded.consecutive_failures=1"
                " THEN runtime_batch_day.consecutive_failures+1 ELSE 0 END",
                (day, int(whole_failure)),
            )

    # ---- progress ----------------------------------------------------------------

    def final_ids(self) -> set[str]:
        """done/failed Sources: excluded from the archive query itself."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT source_id FROM runtime_source"
                " WHERE status IN ('done', 'failed')"
            ).fetchall()
        return {str(row["source_id"]) for row in rows}

    def progress(self) -> dict[str, Progress]:
        """Non-final rows only (waiting_llm/retry)."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT source_id, status, attempts, contract_failures,"
                " next_attempt_at, timeout_failures FROM runtime_source"
                " WHERE status NOT IN ('done', 'failed')"
            ).fetchall()
        return {
            str(row["source_id"]): Progress(
                row["status"],
                int(row["attempts"]),
                int(row["contract_failures"]),
                row["next_attempt_at"],
                int(row["timeout_failures"]),
            )
            for row in rows
        }

    def record(
        self,
        source_id: str,
        status: Status,
        *,
        attempts: int = 0,
        contract_failures: int = 0,
        error_class: str | None = None,
        next_attempt_at: float | None = None,
        timeout_failures: int = 0,
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO runtime_source (source_id, status, error_class,"
                " attempts, contract_failures, next_attempt_at, updated_at,"
                " timeout_failures) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (source_id) DO UPDATE SET status=excluded.status,"
                " error_class=excluded.error_class, attempts=excluded.attempts,"
                " contract_failures=excluded.contract_failures,"
                " next_attempt_at=excluded.next_attempt_at,"
                " updated_at=excluded.updated_at,"
                " timeout_failures=excluded.timeout_failures",
                (
                    source_id,
                    status,
                    error_class,
                    attempts,
                    contract_failures,
                    next_attempt_at,
                    self.clock(),
                    timeout_failures,
                ),
            )

    def counts(self) -> dict[str, int]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM runtime_source"
                ' GROUP BY status ORDER BY status COLLATE "C"'
            ).fetchall()
        return {str(row["status"]): int(row["n"]) for row in rows}

    def failures(self, limit: int = 50) -> list[dict[str, str | None]]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT source_id, error_class FROM runtime_source"
                " WHERE status = 'failed' ORDER BY updated_at DESC LIMIT %s",
                (limit,),
            ).fetchall()
        return [
            {"source_id": row["source_id"], "error_class": row["error_class"]}
            for row in rows
        ]

    # ---- operator views and recovery ---------------------------------------------

    def statuses(self) -> list[tuple[str, str, str | None, str]]:
        """(source_id, status, error_class, updated_at ISO) for every Source."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT source_id, status, error_class, updated_at"
                ' FROM runtime_source ORDER BY source_id COLLATE "C"'
            ).fetchall()
        return [
            (
                str(row["source_id"]),
                str(row["status"]),
                row["error_class"],
                _instant(row["updated_at"]),
            )
            for row in rows
        ]

    def rows(self, source_ids: Collection[str]) -> list[dict[str, Any]]:
        """Whole rows for ``source_ids`` as plain JSON values (backups)."""
        with self._read() as conn:
            rows = conn.execute(
                f"SELECT {', '.join(SOURCE_COLUMNS)} FROM runtime_source"
                " WHERE source_id = ANY(%s)",
                (list(source_ids),),
            ).fetchall()
        return [{**row, "updated_at": _instant(row["updated_at"])} for row in rows]

    def reset(self, source_ids: Collection[str]) -> int:
        """Put unfinished Sources back to ``retry`` with fresh counters, atomically."""
        changed = 0
        with self._write() as conn:
            for source_id in source_ids:
                changed += conn.execute(
                    "UPDATE runtime_source SET status='retry', error_class=NULL,"
                    " attempts=0, contract_failures=0, timeout_failures=0,"
                    " next_attempt_at=NULL, updated_at=%s"
                    " WHERE source_id=%s AND status != 'done'",
                    (self.clock(), source_id),
                ).rowcount
        return changed
