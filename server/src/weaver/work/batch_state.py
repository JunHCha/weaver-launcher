"""What summary batching remembers across restarts (``weaver.work.sources``).

``runtime_batch_fallback``: Sources a batch rejected (or that were in a batch
whose result was not yet stored) take the individual path from then on.
``runtime_batch_day``: the day's run of whole-batch failures; two in a row
pause batching until local midnight. The tables and the store lock keep their
old ``runtime`` names.
"""

from weaver.db.store import Store


class BatchState(Store):
    lock_name = "runtime"

    def batch_fallback_ids(self) -> set[str]:
        """Sources rejected by a batch stay on the individual path."""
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
