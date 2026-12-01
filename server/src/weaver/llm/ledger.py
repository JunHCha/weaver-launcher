"""Atomic monthly reservations and redacted call records, shared across clients.

Every call is one ``llm_call`` row (``weaver.tracking.llm``), written in the
ledger's own transaction: ``reserve`` commits it ``pending`` before anything
is sent and ``finish`` commits its outcome. A client must build its ``Ledger``
from the ``Database``, never from a business Unit of Work, so that a rolled
back unit keeps the record of a call that was made; when the record cannot be
written the call is not made. The limits are computed from those rows:

- monthly budget: the UTC month's ``charged_nano``; a reservation stays held
  until ``finish`` replaces it with the charge, and a crash leaves it held;
- subscription CLI daily cap: ``take_daily_call`` gives the call a slot of the
  caller's local day (``cli_day``); a call the provider refused for a limit
  (``rate_limited``, ``usage_limited``) gives it back;
- CLI timeouts: the day's ``timeout`` rows; once they reach half the cap, Wiki
  calls pause for the day. The warning is logged once, when the timeout that
  crosses half the cap is recorded.

Integers are nano-USD so reservations never lose cents to float rounding.
Unknown billed usage is never zeroed. The policy backlog (``llm_policy_backlog``)
lives here as well, so a dry run shadows it together with the calls.
"""

import logging
import time as monotonic_time
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from threading import RLock
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from weaver.db.conn import Conn
from weaver.db.database import Database, UnitOfWork
from weaver.db.store import Store, storable
from weaver.tracking.llm import (
    PENDING,
    UNTRACKED,
    LlmCall,
    LlmCalls,
    PromptVersions,
    budget_month,
    current_call_context,
)

from .errors import BudgetExceeded, WikiTimeoutBudgetExceeded
from .prompts import PromptRef


class CallInsideTransaction(RuntimeError):
    """An LLM call was started while this thread holds a Unit of Work.

    The call is not made: it would hold the transaction (and its store locks)
    while waiting on the model, and its record could not outlive a rollback.
    Call the LLM before opening the unit that stores the result.
    """


logger = logging.getLogger(__name__)
NANO_USD = 1_000_000_000
UNKNOWN = "unknown"
_TABLES = ("llm_call", "prompt_version", "llm_policy_backlog")
_ID_SEQUENCE_TABLES = ("llm_call",)


def _instant(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _spelled(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


def _tokens(usage: object, name: str) -> int | None:
    if not isinstance(usage, list) or not usage:
        return None
    total = 0
    for item in usage:
        value = item.get(name, 0) if isinstance(item, dict) else None
        if type(value) is not int:
            return None
        total += value
    return total if total < 2**31 else None


def _duration_ms(elapsed: object) -> int | None:
    if type(elapsed) not in (int, float):
        return None
    assert isinstance(elapsed, int | float)
    if not 0 <= elapsed < 2**31 / 1000:
        return None
    return round(elapsed * 1000)


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def call_row(record: dict[str, Any], started_at: datetime) -> dict[str, Any]:
    """A call record's columns, and its ``detail``: every field no column holds.

    A field moves into a column only when ``record_of`` gives it back exactly.
    """
    detail = dict(record)
    columns: dict[str, Any] = {
        "purpose": _text(record.get("task")) or UNKNOWN,
        "backend": _text(record.get("backend")) or UNKNOWN,
        "model": _text(record.get("model")),
        "outcome": _text(record.get("status")) or UNKNOWN,
        "cli_day": _text(record.get("cli_day")),
        "started_at": started_at,
        "input_tokens": _tokens(record.get("usage"), "input_tokens"),
        "output_tokens": _tokens(record.get("usage"), "output_tokens"),
        "duration_ms": _duration_ms(record.get("elapsed_seconds")),
    }
    for key, column in (
        ("task", "purpose"),
        ("backend", "backend"),
        ("model", "model"),
        ("status", "outcome"),
        ("cli_day", "cli_day"),
    ):
        if key in record and record[key] == columns[column]:
            del detail[key]
    if "started_at" in record and record["started_at"] == _spelled(started_at):
        del detail["started_at"]
    columns["detail"] = detail
    return columns


def record_of(call: LlmCall) -> dict[str, Any]:
    """The call record as the clients wrote it (``detail`` plus the columns)."""
    record: dict[str, Any] = {
        "task": call.purpose,
        "backend": call.backend,
        "status": call.outcome,
        "started_at": _spelled(call.started_at),
    }
    if call.model is not None:
        record["model"] = call.model
    if call.cli_day is not None:
        record["cli_day"] = call.cli_day
    record.update(call.detail)
    return record


#: Slack over a call's own deadline: process kill, reader joins, the record.
CALL_SLACK = timedelta(minutes=1)
#: ``AnthropicClient`` refuses a deadline above 120 s for both attempts.
API_DEADLINE = timedelta(seconds=120)


def longest_call(cli_max_runtime_seconds: float) -> timedelta:
    """How long one call can stay pending while its process lives.

    A CLI call is killed at ``LlmConfig.cli_max_runtime_seconds`` from its
    start (``weaver.llm.cli`` binds that overall deadline; the idle timeout is
    shorter), an API call at ``API_DEADLINE`` (both attempts and backoff).
    No caller retries inside one record.
    """
    return max(timedelta(seconds=cli_max_runtime_seconds), API_DEADLINE) + CALL_SLACK


class Ledger(Store):
    lock_name = "llm_ledger"
    #: Pauses before retrying a failed ``finish`` (seconds); then it gives up.
    finish_retry_delays: tuple[float, ...] = (0.1, 0.5)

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

    # --- policy backlog -----------------------------------------------------------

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

    # --- calls --------------------------------------------------------------------

    def reserve(
        self,
        record: dict[str, Any],
        amount: int,
        *,
        prompt: PromptRef | None = None,
    ) -> int:
        """Record the call (normally ``pending``) holding ``amount``; its id.

        Refused with ``CallInsideTransaction`` when this thread holds a Unit
        of Work, whatever the nested-unit guard policy says.
        """
        self._refuse_inside_transaction()
        now = self.clock()
        month = budget_month(now)
        context = current_call_context()
        with self._write() as conn:
            calls = LlmCalls(conn)
            total = calls.charged_in(month)
            blocked = total + amount > round(self.stop_usd * NANO_USD)
            if blocked:
                record["status"] = BudgetExceeded.code
            held = 0 if blocked else amount
            record["budget_held_usd"] = held / NANO_USD
            if prompt is not None:
                PromptVersions(conn, self.clock).add(
                    prompt.prompt_id,
                    prompt.version,
                    path=prompt.path,
                    symbol=prompt.symbol,
                    inputs=prompt.inputs,
                )
            columns = call_row(record, _instant(record.get("started_at")) or now)
            columns["detail"] = storable(columns["detail"])
            call_id = calls.start(
                LlmCall(
                    **columns,
                    job_id=context.job_id,
                    source_id=context.source_id,
                    stage=context.stage,
                    prompt_id=prompt.prompt_id if prompt else None,
                    prompt_version=prompt.version if prompt else None,
                    month=month,
                    charged_nano=held,
                    finished_at=None if columns["outcome"] == PENDING else now,
                )
            )
        if record["status"] != "pending":
            self._log_call(record)
        if blocked:
            raise BudgetExceeded()
        if total + amount >= round(self.warn_usd * NANO_USD):
            # Only fixed text: no prompt, credential, provider body or task value.
            logger.warning("LLM monthly budget warning threshold reached")
        return call_id

    def _refuse_inside_transaction(self) -> None:
        source = self._source
        if isinstance(source, Database):
            if source.in_unit_of_work():
                raise CallInsideTransaction()
        else:
            # A ledger built from a unit would write the record into it.
            raise CallInsideTransaction()

    def take_daily_call(
        self,
        day: str,
        limit: int,
        *,
        wiki: bool = False,
        call_id: int | None = None,
    ) -> bool:
        """Atomically give call ``call_id`` a slot of ``day``; False at the cap.

        Without ``call_id`` the slot is recorded as its own ``untracked`` row.
        """
        with self._write() as conn:
            calls = LlmCalls(conn)
            if wiki and calls.cli_timeouts_on(day) * 2 >= limit:
                raise WikiTimeoutBudgetExceeded()
            if calls.cli_calls_on(day) >= limit:
                return False
            if call_id is not None:
                calls.take_slot(call_id, day)
            else:
                now = self.clock()
                calls.start(
                    LlmCall(
                        purpose=UNKNOWN,
                        backend=UNKNOWN,
                        outcome=UNTRACKED,
                        started_at=now,
                        cli_day=day,
                        finished_at=now,
                    )
                )
        return True

    def wiki_available(self, day: str, limit: int) -> bool:
        """Whether Wiki may call the CLI today (timeouts below half the cap)."""
        return self.daily_timeouts(day) * 2 < limit

    def finish(self, call_id: int, record: dict[str, Any], charge: int) -> None:
        record["budget_held_usd"] = charge / NANO_USD
        now = self.clock()
        crossed = False
        with self._write() as conn:
            calls = LlmCalls(conn)
            previous = conn.execute(
                "SELECT outcome, started_at FROM llm_call WHERE id = %s", (call_id,)
            ).fetchone()
            started_at = previous["started_at"] if previous else now
            columns = call_row(record, _instant(record.get("started_at")) or started_at)
            calls.finish(
                call_id,
                outcome=columns["outcome"],
                charged_nano=charge,
                finished_at=now,
                detail=storable(columns["detail"]),
                model=columns["model"],
                cli_day=columns["cli_day"],
                input_tokens=columns["input_tokens"],
                output_tokens=columns["output_tokens"],
                duration_ms=columns["duration_ms"],
            )
            limit = record.get("daily_cap")
            day = columns["cli_day"]
            if (
                columns["outcome"] == "timeout"
                and day is not None
                and type(limit) is int
                and previous is not None
                and previous["outcome"] in (PENDING, "abandoned")
            ):
                timeouts = calls.cli_timeouts_on(day)
                crossed = (timeouts - 1) * 2 < limit <= timeouts * 2
        if crossed:
            logger.warning("Wiki CLI paused: daily timeout allowance reached")
        self._log_call(record)

    def settle(self, call_id: int, record: dict[str, Any], charge: int) -> None:
        """``finish``, retried briefly; never raises an unavailable database.

        The call already happened: its result must reach the caller even when
        the record cannot be completed. The row then stays ``pending`` and
        counts as it is (reservation held, daily slot used, no refund).
        """
        for delay in (*self.finish_retry_delays, None):
            try:
                self.finish(call_id, record, charge)
                return
            except psycopg.OperationalError as error:
                if delay is None:
                    logger.error(
                        "LLM call record left pending: %s", type(error).__name__
                    )
                    return
                monotonic_time.sleep(delay)

    def close_abandoned(self, older_than: timedelta = timedelta(0)) -> int:
        """Mark ``pending`` calls started over ``older_than`` ago ``abandoned``.

        Run at startup with ``longest_call(...)``: a younger pending call may
        still run in another live process, and is left for a later start.
        Closed calls keep their reservation and daily slot.
        """
        now = self.clock()
        with self._write() as conn:
            closed = LlmCalls(conn).close_abandoned(now - older_than, now)
        if closed:
            logger.warning("LLM calls left pending by a previous run: %d", closed)
        return closed

    # --- totals -------------------------------------------------------------------

    def month_total(self, month: str) -> int:
        """Charges and held reservations of a UTC ``YYYY-MM``, in nano-USD."""
        with self._read() as conn:
            return LlmCalls(conn).charged_in(month)

    def daily_calls(self, day: str) -> int:
        with self._read() as conn:
            return LlmCalls(conn).cli_calls_on(day)

    def daily_timeouts(self, day: str) -> int:
        with self._read() as conn:
            return LlmCalls(conn).cli_timeouts_on(day)

    def records(self) -> list[dict[str, Any]]:
        with self._read() as conn:
            calls = LlmCalls(conn).all()
        return [record_of(call) for call in calls]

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
        if record["backend"] == "anthropic":
            # API calls retain their monetary budget; the CLI cap does not apply.
            start = datetime.combine(date.fromisoformat(day), time()).astimezone()
            end = datetime.combine(
                date.fromisoformat(day) + timedelta(days=1), time()
            ).astimezone()
            with self._read() as conn:
                today = LlmCalls(conn).attempted_between("anthropic", start, end)
        else:
            today = self.daily_calls(day)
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


class MemoryLedger(Ledger):
    """Dry-run accounting with existing budget/cap reservations copied read-only.

    New calls still obey the configured caps during this invocation, but never
    update the persistent ledger: a dedicated session copies the call, prompt
    version and policy backlog tables into temporary tables, which shadow the
    real ones for that session only and disappear with it.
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

    def _refuse_inside_transaction(self) -> None:
        """Its own session, never a business unit: records nothing lasting."""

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
    """Session-private copies; unqualified names then resolve to ``pg_temp``.

    ``LIKE`` copies no foreign keys, so the copies stand alone.
    """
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
        for name in _ID_SEQUENCE_TABLES:
            conn.execute(
                sql.SQL(
                    "SELECT setval(pg_get_serial_sequence({}, 'id'),"
                    " COALESCE((SELECT max(id) FROM pg_temp.{}), 0) + 1, false)"
                ).format(sql.Literal(f"pg_temp.{name}"), sql.Identifier(name))
            )
    conn.isolation_level = None
