"""Prompt versions, LLM call records and the LLM gate.

A prompt's version is the SHA-256 of its body, so editing a prompt creates a
new version and each ``llm_call`` records the version actually sent. The daily
call cap counts ``llm_call`` rows in the local day.

Rule: record an ``llm_call`` in its own Unit of Work committed right after the
call returns (or fails), never inside the unit that stores the result. A call
made counts against the cap even when the result unit later rolls back.

The gate is one row: while it is closed the gate-dependent lanes (``llm`` and
``wiki``) are not claimed, and reopening it requeues only the jobs held for the
gate (``hold_reason = 'gate'``, any lane). Jobs held for another reason, such as
an LLM policy refusal, stay held: reopening the gate must never send input the
policy refused. Gate holds use ``JobQueue.hold_for_gate``, which checks the gate
under the same row lock.
"""

import hashlib
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from weaver.db.clock import Clock
from weaver.db.conn import Conn
from weaver.jobs.queue import JobQueue

GateState = Literal["open", "closed"]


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
        self.conn.execute(
            "INSERT INTO prompt_version (prompt_id, version, path, symbol, inputs,"
            " first_seen_at) VALUES (%s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (prompt_id, version) DO NOTHING",
            (prompt_id, version, path, symbol, Jsonb(list(inputs)), self.clock()),
        )
        return version

    def all(self) -> list[PromptVersion]:
        rows = self.conn.execute(
            "SELECT prompt_id, version, path, symbol, inputs, first_seen_at"
            " FROM prompt_version ORDER BY prompt_id, first_seen_at, version"
        ).fetchall()
        return [PromptVersion(**row) for row in rows]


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


_CALL_COLUMNS = (
    "purpose, backend, outcome, started_at, job_id, source_id, stage, model,"
    " prompt_id, prompt_version, input_tokens, output_tokens, duration_ms"
)


class LlmCalls:
    def __init__(self, conn: Conn) -> None:
        self.conn = conn

    def record(self, call: LlmCall) -> int:
        row = self.conn.execute(
            f"INSERT INTO llm_call ({_CALL_COLUMNS}) VALUES"
            " (%(purpose)s, %(backend)s, %(outcome)s, %(started_at)s, %(job_id)s,"
            " %(source_id)s, %(stage)s, %(model)s, %(prompt_id)s,"
            " %(prompt_version)s, %(input_tokens)s, %(output_tokens)s,"
            " %(duration_ms)s) RETURNING id",
            asdict(call),
        ).fetchone()
        assert row is not None
        return int(row["id"])

    def for_source(self, source_id: str) -> list[LlmCall]:
        rows = self.conn.execute(
            f"SELECT {_CALL_COLUMNS} FROM llm_call WHERE source_id = %s"
            " ORDER BY started_at, id",
            (source_id,),
        ).fetchall()
        return [LlmCall(**row) for row in rows]

    def count_on(self, day: date, zone: ZoneInfo) -> int:
        """Calls started during ``day`` in ``zone`` (the daily cap's measure)."""
        start = datetime.combine(day, time(), zone)
        end = datetime.combine(day + timedelta(days=1), time(), zone)
        row = self.conn.execute(
            "SELECT count(*) AS n FROM llm_call"
            " WHERE started_at >= %s AND started_at < %s",
            (start, end),
        ).fetchone()
        assert row is not None
        return int(row["n"])


@dataclass(frozen=True)
class GateStatus:
    state: GateState
    reason: str | None
    resume_at: datetime | None
    updated_at: datetime


class LlmGate:
    def __init__(self, conn: Conn, clock: Clock) -> None:
        self.conn = conn
        self.clock = clock

    def status(self) -> GateStatus:
        row = self.conn.execute(
            "SELECT state, reason, resume_at, updated_at FROM llm_gate"
        ).fetchone()
        assert row is not None, "llm_gate row is created by migration 0001"
        return GateStatus(**row)

    def close(self, reason: str, *, resume_at: datetime | None = None) -> None:
        self.conn.execute(
            "UPDATE llm_gate SET state = 'closed', reason = %s, resume_at = %s,"
            " updated_at = %s",
            (reason, resume_at, self.clock()),
        )

    def reopen(self) -> int:
        """Open the gate and requeue the jobs held for it; return how many."""
        self.conn.execute(
            "UPDATE llm_gate SET state = 'open', reason = NULL, resume_at = NULL,"
            " updated_at = %s",
            (self.clock(),),
        )
        return JobQueue(self.conn, self.clock).resume_held("gate")
