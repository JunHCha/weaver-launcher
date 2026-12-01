"""Prompt versions, LLM call records and the LLM gate.

A prompt's version is the SHA-256 of its code template (``weaver.llm.prompts``),
so editing a prompt creates a new version and each ``llm_call`` records the
version actually sent.

Every LLM call is one ``llm_call`` row, written by ``weaver.llm.ledger.Ledger``
in its own Unit of Work: ``pending`` just before the call, then its outcome
right after it returns or fails. A business unit that rolls back never takes
the record with it, so accounting always matches the calls actually made. The
limits are computed from these rows:

- the monthly budget is ``SUM(charged_nano)`` over the rows of a UTC month;
- the subscription CLI daily cap counts the rows whose call took a slot of
  that local day (``cli_day``), except the ones the provider refused for a
  limit (``rate_limited``, ``usage_limited``): those return their slot;
- the day's CLI timeouts are its ``timeout`` rows with a ``cli_day``.

A row still ``pending`` belongs to a call in flight, or to a process that died
during the call: it keeps its budget reservation and its daily slot (the call
may have reached the provider), and the next start marks it ``abandoned``,
which counts the same way.

The call context (``job_id``, ``source_id``, ``stage``) comes from
``call_context`` scopes set by whoever starts the work; outside any scope the
columns stay NULL.

The gate is one row: while it is closed the gate-dependent lanes (``llm`` and
``wiki``) are not claimed, and reopening it requeues only the jobs held for the
gate (``hold_reason = 'gate'``, any lane). Jobs held for another reason, such as
an LLM policy refusal, stay held: reopening the gate must never send input the
policy refused. Gate holds use ``JobQueue.hold_for_gate``, which checks the gate
under the same row lock. ``LlmGate`` changes the gate inside a Unit of Work and
publishes ``llm.gate`` (payload: the new state) in it whenever the gate opens
or closes; closing an already closed gate again (a new ``resume_at``) is not
a change of state. ``gate_status`` reads it on any connection.
"""

import hashlib
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from psycopg.types.json import Jsonb

from weaver.db.clock import Clock
from weaver.db.conn import Conn
from weaver.jobs.queue import JobQueue

if TYPE_CHECKING:
    from weaver.db.database import UnitOfWork

GateState = Literal["open", "closed"]

PENDING = "pending"
ABANDONED = "abandoned"
SUCCEEDED = "succeeded"
#: Provider limit refusals: the call returns its daily slot.
SLOT_RETURNED = ("rate_limited", "usage_limited")
TIMEOUT = "timeout"
RATE_LIMITED = "rate_limited"
UNTRACKED = "untracked"
LEGACY_ADJUSTMENT = "legacy_adjustment"
#: Rows that are calls actually made. The import's day-counter adjustments
#: (purpose ``legacy.*``) and slots taken without a call (``untracked``) count
#: toward the limits but are not calls: listings and statistics use this.
REAL_CALL = (
    f"outcome NOT IN ('{UNTRACKED}', '{LEGACY_ADJUSTMENT}')"
    " AND left(purpose, 7) <> 'legacy.'"
)


def prompt_version_of(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class PromptVersion:
    prompt_id: str
    version: str
    path: str
    symbol: str
    inputs: list[str]
    first_seen_at: datetime


class PromptVersions:
    def __init__(self, conn: Conn, clock: Clock) -> None:
        self.conn = conn
        self.clock = clock

    def register(
        self,
        prompt_id: str,
        body: str,
        *,
        path: str,
        symbol: str,
        inputs: Sequence[str] = (),
    ) -> str:
        """Record the body's version once (first sighting wins); return it."""
        version = prompt_version_of(body)
        self.add(prompt_id, version, path=path, symbol=symbol, inputs=inputs)
        return version

    def add(
        self,
        prompt_id: str,
        version: str,
        *,
        path: str,
        symbol: str,
        inputs: Sequence[str] = (),
    ) -> None:
        """Record an already computed version once (first sighting wins)."""
        self.conn.execute(
            "INSERT INTO prompt_version (prompt_id, version, path, symbol, inputs,"
            " first_seen_at) VALUES (%s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (prompt_id, version) DO NOTHING",
            (prompt_id, version, path, symbol, Jsonb(list(inputs)), self.clock()),
        )

    def all(self) -> list[PromptVersion]:
        rows = self.conn.execute(
            "SELECT prompt_id, version, path, symbol, inputs, first_seen_at"
            " FROM prompt_version ORDER BY prompt_id, first_seen_at, version"
        ).fetchall()
        return [PromptVersion(**row) for row in rows]


# --- call context -------------------------------------------------------------


@dataclass(frozen=True)
class CallContext:
    job_id: int | None = None
    source_id: str | None = None
    stage: str | None = None


_NO_CONTEXT = CallContext()
_context: ContextVar[CallContext | None] = ContextVar("llm_call_context", default=None)


@contextmanager
def call_context(
    *,
    job_id: int | None = None,
    source_id: str | None = None,
    stage: str | None = None,
) -> Iterator[None]:
    """Attribute the LLM calls made inside to this job, Source and stage.

    Values left None are inherited from an enclosing scope.
    """
    parent = current_call_context()
    token = _context.set(
        CallContext(
            job_id if job_id is not None else parent.job_id,
            source_id if source_id is not None else parent.source_id,
            stage if stage is not None else parent.stage,
        )
    )
    try:
        yield
    finally:
        _context.reset(token)


def current_call_context() -> CallContext:
    return _context.get() or _NO_CONTEXT


# --- call rows ------------------------------------------------------------------


def budget_month(at: datetime) -> str:
    """The monthly budget's key: the UTC calendar month."""
    return at.astimezone(UTC).strftime("%Y-%m")


@dataclass(frozen=True)
class LlmCall:
    purpose: str
    backend: str
    outcome: str
    started_at: datetime
    job_id: int | None = None
    source_id: str | None = None
    stage: str | None = None
    model: str | None = None
    prompt_id: str | None = None
    prompt_version: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    duration_ms: int | None = None
    #: UTC ``YYYY-MM`` the call's charge counts in (default: from started_at).
    month: str | None = None
    charged_nano: int = 0
    #: The local day whose subscription CLI slot the call took, if it took one.
    cli_day: str | None = None
    finished_at: datetime | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    id: int | None = None


_COLUMNS = (
    "purpose",
    "backend",
    "outcome",
    "started_at",
    "job_id",
    "source_id",
    "stage",
    "model",
    "prompt_id",
    "prompt_version",
    "input_tokens",
    "output_tokens",
    "duration_ms",
    "month",
    "charged_nano",
    "cli_day",
    "finished_at",
    "detail",
)
_SELECT = "SELECT id, " + ", ".join(_COLUMNS) + " FROM llm_call"


class LlmCalls:
    """SQL over ``llm_call``; callers decide the transaction.

    Two kinds of reads: the limits (``charged_in``, ``cli_calls_on``,
    ``cli_timeouts_on``) count every row, adjustments included, because they
    stand for what the old counters held; listings and statistics (``all``,
    ``for_source``, ``attempted_between``, ``rate_limits_since_success``) see
    only ``REAL_CALL`` rows.
    """

    def __init__(self, conn: Conn) -> None:
        self.conn = conn

    def start(self, call: LlmCall) -> int:
        """Insert the call's row (normally ``pending``); return its id."""
        values = asdict(call)
        values.pop("id")
        values["month"] = call.month or budget_month(call.started_at)
        values["detail"] = Jsonb(call.detail)
        row = self.conn.execute(
            f"INSERT INTO llm_call ({', '.join(_COLUMNS)}) VALUES ("
            + ", ".join(f"%({name})s" for name in _COLUMNS)
            + ") RETURNING id",
            values,
        ).fetchone()
        assert row is not None
        return int(row["id"])

    def take_slot(self, call_id: int, day: str) -> None:
        self.conn.execute(
            "UPDATE llm_call SET cli_day = %s WHERE id = %s", (day, call_id)
        )

    def finish(
        self,
        call_id: int,
        *,
        outcome: str,
        charged_nano: int,
        finished_at: datetime,
        detail: dict[str, Any],
        model: str | None = None,
        cli_day: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        duration_ms: int | None = None,
    ) -> None:
        self.conn.execute(
            "UPDATE llm_call SET outcome = %s, charged_nano = %s, finished_at = %s,"
            " detail = %s, model = COALESCE(%s, model),"
            " cli_day = COALESCE(%s, cli_day), input_tokens = %s,"
            " output_tokens = %s, duration_ms = %s WHERE id = %s",
            (
                outcome,
                charged_nano,
                finished_at,
                Jsonb(detail),
                model,
                cli_day,
                input_tokens,
                output_tokens,
                duration_ms,
                call_id,
            ),
        )

    def close_abandoned(self, before: datetime, at: datetime) -> int:
        """Mark calls still pending from before ``before`` as abandoned."""
        return self.conn.execute(
            "UPDATE llm_call SET outcome = %s, finished_at = %s"
            " WHERE outcome = %s AND started_at < %s",
            (ABANDONED, at, PENDING, before),
        ).rowcount

    def all(self) -> list[LlmCall]:
        rows = self.conn.execute(_SELECT + f" WHERE {REAL_CALL} ORDER BY id").fetchall()
        return [LlmCall(**row) for row in rows]

    def for_source(self, source_id: str) -> list[LlmCall]:
        rows = self.conn.execute(
            _SELECT + f" WHERE source_id = %s AND {REAL_CALL} ORDER BY started_at, id",
            (source_id,),
        ).fetchall()
        return [LlmCall(**row) for row in rows]

    def charged_in(self, month: str) -> int:
        """The monthly budget's use: every charge and open reservation."""
        row = self.conn.execute(
            "SELECT COALESCE(SUM(charged_nano), 0) AS total FROM llm_call"
            " WHERE month = %s",
            (month,),
        ).fetchone()
        assert row is not None
        return int(row["total"])

    def cli_calls_on(self, day: str) -> int:
        """Subscription CLI slots used on ``day`` (the daily cap's measure)."""
        row = self.conn.execute(
            "SELECT count(*) AS n FROM llm_call"
            " WHERE cli_day = %s AND outcome <> ALL(%s)",
            (day, list(SLOT_RETURNED)),
        ).fetchone()
        assert row is not None
        return int(row["n"])

    def cli_timeouts_on(self, day: str) -> int:
        """Subscription CLI calls of ``day`` that timed out."""
        row = self.conn.execute(
            "SELECT count(*) AS n FROM llm_call WHERE cli_day = %s AND outcome = %s",
            (day, TIMEOUT),
        ).fetchone()
        assert row is not None
        return int(row["n"])

    def attempted_between(self, backend: str, start: datetime, end: datetime) -> int:
        """Calls of ``backend`` started in [start, end) that reached the provider."""
        row = self.conn.execute(
            "SELECT count(*) AS n FROM llm_call"
            f" WHERE {REAL_CALL} AND backend = %s"
            " AND started_at >= %s AND started_at < %s"
            " AND jsonb_typeof(detail -> 'attempts') = 'number'"
            " AND (detail ->> 'attempts')::numeric > 0",
            (backend, start, end),
        ).fetchone()
        assert row is not None
        return int(row["n"])

    def rate_limits_since_success(self) -> int:
        """``rate_limited`` calls after the last ``succeeded`` one (gate backoff)."""
        row = self.conn.execute(
            "SELECT count(*) AS n FROM llm_call WHERE outcome = %s AND id > COALESCE("
            "(SELECT max(id) FROM llm_call WHERE outcome = %s), 0)",
            (RATE_LIMITED, SUCCEEDED),
        ).fetchone()
        assert row is not None
        return int(row["n"])


# --- gate -------------------------------------------------------------------------


@dataclass(frozen=True)
class GateStatus:
    state: GateState
    reason: str | None
    resume_at: datetime | None
    updated_at: datetime


def gate_status(conn: Conn) -> GateStatus:
    row = conn.execute(
        "SELECT state, reason, resume_at, updated_at FROM llm_gate"
    ).fetchone()
    assert row is not None, "llm_gate row is created by migration 0001"
    return GateStatus(**row)


class LlmGate:
    """The gate's changes in ``uow``; opening or closing it publishes ``llm.gate``."""

    def __init__(self, uow: "UnitOfWork") -> None:
        self.uow = uow
        self.conn = uow.conn
        self.clock: Clock = uow.clock

    def status(self) -> GateStatus:
        return gate_status(self.conn)

    def close(self, reason: str, *, resume_at: datetime | None = None) -> None:
        was = self._lock()
        self.conn.execute(
            "UPDATE llm_gate SET state = 'closed', reason = %s, resume_at = %s,"
            " updated_at = %s",
            (reason, resume_at, self.clock()),
        )
        if was != "closed":
            self._announce("closed")

    def reopen(self) -> int:
        """Open the gate and requeue the jobs held for it; return how many."""
        was = self._lock()
        self.conn.execute(
            "UPDATE llm_gate SET state = 'open', reason = NULL, resume_at = NULL,"
            " updated_at = %s",
            (self.clock(),),
        )
        if was != "open":
            self._announce("open")
        return JobQueue(self.conn, self.clock).resume_held("gate")

    def _lock(self) -> str | None:
        row = self.conn.execute("SELECT state FROM llm_gate FOR UPDATE").fetchone()
        return None if row is None else str(row["state"])

    def _announce(self, state: GateState) -> None:
        from weaver.events import topics  # topics names the gate's states

        payload: topics.GatePayload = {"state": state}
        self.uow.publish(topics.LLM_GATE, payload=payload)
