"""Shared rig for the worker's Source chain: real stores, a scripted LLM backend.

``ScriptedLlm`` stands at the provider boundary. Like every production client
it records each call in ``llm_call`` through the real ``Ledger`` (pending, then
its outcome), so the limits and the gate's rate-limit backoff are computed from
real rows. Each call answers ``loom.summary`` with a valid draft unless the
script says to raise; a ``loom.summary_batch`` call answers one item per
Source (quoting its whole text as the evidence), except for the Source IDs in
``drop``.
"""

import hashlib
import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from server.tests.harness.loop import Server, capture, manifest, start, write_config

from weaver.config import ServerConfig
from weaver.db.database import Database, UnitOfWork
from weaver.jobs.queue import Job
from weaver.jobs.worker import Worker
from weaver.llm.errors import UsageLimited
from weaver.llm.ledger import Ledger
from weaver.llm.policy import LlmPolicy
from weaver.schema import Source
from weaver.tracking.sources import SourceStates
from weaver.work.assemble import Plugins
from weaver.work.sources import INTERPRET, SUMMARIZE, SourceWork, enqueue_interpret

TEXT = "합성 회의 메모: 검색 시안을 금요일에 검토하기로 했다."


class AnyOrigin:
    def resolve(self, source_id: str) -> tuple[str, str | None]:
        return ("share_text", None)


class ClosedOriginPolicy(LlmPolicy):
    """The real policy with its backlog; ``closed`` makes every origin an
    excluded Webex Space (a Source the policy refuses)."""

    def __init__(self, database: Database) -> None:
        from weaver.llm.policy import LedgerBacklog

        self.closed = False
        policy = self

        class Origin:
            def resolve(self, source_id: str) -> tuple[str, str | None]:
                return ("webex", None) if policy.closed else ("share_text", None)

        super().__init__(
            Origin(),
            shared_sources=lambda: (),
            webex_present=lambda: False,
            backlog=LedgerBacklog(Ledger(database)),
        )


def open_policy() -> LlmPolicy:
    """The real policy over an allow-all resolver (no Webex in these Sources)."""
    return LlmPolicy(
        AnyOrigin(), shared_sources=lambda: (), webex_present=lambda: False
    )


class ScriptedLlm:
    def __init__(self, database: Database, *, backend: str = "anthropic") -> None:
        self.database = database
        self.backend = backend
        self.script: list[BaseException | None] = []
        self.calls: list[str] = []
        #: Batch members (by Source ID) each call of a batch carried.
        self.batches: list[list[str]] = []
        self.drop: set[str] = set()
        #: The subscription CLI's daily call cap (None: no cap). A call over
        #: it is refused before the provider, as ``ClaudeCliClient`` does.
        self.cap: int | None = None
        #: Calls that reached the provider.
        self.sent: list[str] = []
        self.during: Callable[[], None] | None = None
        self.lock = threading.Lock()
        self.active = 0
        self.overlapped = False

    def fail(self, *errors: BaseException | None) -> "ScriptedLlm":
        self.script.extend(errors)
        return self

    def generate_json(self, task: str, system: str, user: str, schema: Any) -> Any:
        return self._call(task, user, schema)

    def generate_text(self, task: str, system: str, user: str) -> str:
        return str(self._call(task, user, None))

    def _call(self, task: str, user: str, schema: Any) -> Any:
        with self.lock:
            self.active += 1
            self.overlapped |= self.active > 1
        try:
            self.calls.append(task)
            ledger = Ledger(self.database)
            record: dict[str, Any] = {
                "task": task,
                "backend": self.backend,
                "status": "pending",
            }
            call_id = ledger.reserve(record, 0)
            if self.during is not None:
                self.during()
            if self.cap is not None and not ledger.take_daily_call(
                self.database.clock().date().isoformat(), self.cap, call_id=call_id
            ):
                record["status"] = UsageLimited.code
                ledger.settle(call_id, record, 0)
                raise UsageLimited()
            self.sent.append(task)
            outcome = self.script.pop(0) if self.script else None
            if outcome is not None:
                record["status"] = getattr(outcome, "code", "backend_error")
                ledger.settle(call_id, record, 0)
                raise outcome
            record["status"] = "succeeded"
            ledger.settle(call_id, record, 0)
            if schema is None:
                return json.loads(user).get("script", "")
            payload = json.loads(user)
            if task == "loom.approve":
                return schema.model_validate(self.approval(payload))
            if task.startswith("loom.summary_batch"):
                return schema.model_validate({"items": self._items(payload)})
            return schema.model_validate(
                {"script": payload["script"], "body": "합성 요약", "questions": []}
            )
        finally:
            with self.lock:
                self.active -= 1

    def approval(self, payload: dict[str, Any]) -> dict[str, Any]:
        """``loom.approve``: the body, a new area and organization and one
        decision tagged with both."""
        return {
            "body": "합성 승인 요약: 검색 시안 검토",
            "new_entries": [
                {"name": "업무 운영", "kind": "area", "aliases": []},
                {"name": "합성상사", "kind": "organization", "aliases": []},
            ],
            "corrections": [],
            "threads": [
                {
                    "kind": "결정",
                    "content": "검색 시안을 금요일에 검토한다",
                    "occurred_at": payload["source_occurred_at"],
                    "tags": ["업무 운영", "합성상사"],
                    "field": None,
                    "value": None,
                    "direction": None,
                    "resolves": None,
                    "retracts": None,
                }
            ],
        }

    def _items(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        members = [source["source_id"] for source in payload["sources"]]
        self.batches.append(members)
        return [
            {
                "source_id": source["source_id"],
                "script": source["script"],
                "body": "합성 요약",
                "questions": [],
                "segments": [],
                "evidence_quote": source["script"],
            }
            for source in payload["sources"]
            if source["source_id"] not in self.drop
        ]


def rig(
    database: Database,
    tmp_path: Path,
    *,
    backend: str = "anthropic",
    extra: str = "",
    policy: LlmPolicy | None = None,
) -> tuple[ServerConfig, Server, ScriptedLlm]:
    config = write_config(tmp_path, f'\n[llm]\nbackend = "{backend}"\n' + extra)
    llm = ScriptedLlm(database, backend=backend)
    server = start(
        config, database, Plugins(client=llm, policy=policy or open_policy())
    )
    return config, server, llm


def send(
    config: ServerConfig,
    database: Database,
    text: str = TEXT,
    *,
    n: int = 1,
    channel: str = "share_text",
) -> Source:
    body = text.encode()
    cap = f"cap_01ARZ3NDEKTSV4RRFFQ69G5F{n:02d}"
    return capture(
        config,
        database,
        manifest(
            cap,
            body,
            channel=channel,
            occurred_at="2026-01-01T00:00:00Z" if channel == "call" else None,
        ),
        body,
    )


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def advance(database: Database, seconds: float) -> None:
    database.clock.advance(seconds=seconds)  # type: ignore[attr-defined]


def jobs(database: Database, kind: str | None = None) -> list[dict[str, Any]]:
    with database.connection() as conn:
        rows = conn.execute(
            "SELECT id, kind, lane, state, hold_reason, attempts, source_id,"
            " run_after FROM job WHERE (%s::text IS NULL OR kind = %s) ORDER BY id",
            (kind, kind),
        ).fetchall()
    return [dict(row) for row in rows]


def gate(database: Database) -> dict[str, Any]:
    with database.connection() as conn:
        row = conn.execute("SELECT state, reason, resume_at FROM llm_gate").fetchone()
    assert row is not None
    return dict(row)


def stages(database: Database, source_id: str) -> list[tuple[str, str]]:
    with database.connection() as conn:
        rows = conn.execute(
            "SELECT DISTINCT ON (stage) stage, state FROM pipeline_stage_run"
            " WHERE source_id = %s ORDER BY stage, attempt DESC",
            (source_id,),
        ).fetchall()
    return sorted((row["stage"], row["state"]) for row in rows)


def source_row(database: Database, source_id: str) -> dict[str, Any] | None:
    """The Source's state (``SourceStates``), its error type and the attempts
    of its newest Source job; None while it has neither stage row nor job."""
    status = SourceStates(database).of([source_id]).get(source_id)
    if status is None:
        return None
    with database.connection() as conn:
        row = conn.execute(
            "SELECT attempts FROM job WHERE source_id = %s AND kind = ANY(%s)"
            " ORDER BY id DESC LIMIT 1",
            (source_id, [INTERPRET, SUMMARIZE]),
        ).fetchone()
    return {
        "status": status.state,
        "error_class": status.error_code,
        "attempts": int(row["attempts"]) if row is not None else 0,
    }


def imported_final(
    uow: UnitOfWork, source_id: str, state: str, error_code: str | None = None
) -> None:
    """The final ``summarize`` row ``db import-sqlite`` writes for an old
    server's finished (``done``) or failed Source."""
    now = uow.clock()
    uow.conn.execute(
        "INSERT INTO pipeline_stage_run (source_id, stage, attempt, state,"
        " finished_at, updated_at, error_code) VALUES (%s, 'summarize', 1, %s,"
        " %s, %s, %s)",
        (source_id, state, now, now, error_code),
    )


def packages(database: Database, source_id: str) -> int:
    with database.connection() as conn:
        rows = conn.execute("SELECT package FROM summary_package").fetchall()
    return sum(json.loads(row["package"])["source_id"] == source_id for row in rows)


def until_due(database: Database, kind: str) -> None:
    """Move the database clock to the next run of ``kind``'s queued job."""
    with database.connection() as conn:
        row = conn.execute(
            "SELECT min(run_after) AS at FROM job WHERE kind = %s AND state = 'queued'",
            (kind,),
        ).fetchone()
    assert row is not None and row["at"] is not None
    gap = row["at"] - database.clock()
    if gap > timedelta(0):
        advance(database, gap.total_seconds())


def job_for(kind: str, source_id: str, *, attempts: int = 1, job_id: int = 1) -> Job:
    """A claimed job as a handler receives it (for handlers called directly)."""
    now = datetime.now(UTC)
    return Job(
        id=job_id,
        kind=kind,
        lane="llm",
        payload={"source_id": source_id},
        source_id=source_id,
        state="running",
        run_after=now,
        attempts=attempts,
        max_attempts=20,
        locked_by="test",
        heartbeat_at=now,
        last_error=None,
        dedupe_key=None,
        created_at=now,
        finished_at=None,
        hold_reason=None,
        defers=0,
        exhaust_failures=0,
        exhaustion_unhandled=False,
    )


def chain(database: Database, work: SourceWork) -> Worker:
    """A worker running only the Source chain of ``work``."""
    worker = Worker(database, worker_id="chain")
    worker.register(INTERPRET, work.interpret, on_exhausted=work.on_exhausted)
    worker.register(SUMMARIZE, work.summarize, on_exhausted=work.on_exhausted)
    return worker


def process(database: Database, worker: Worker, source: Source) -> str | None:
    """Queue ``source`` (as a capture or the repair would) and run its chain;
    its state (``SourceStates``)."""
    with database.uow() as uow:
        enqueue_interpret(uow, source.source_id, source.channel)
    while worker.run_once() is not None:
        pass
    row = source_row(database, source.source_id)
    return None if row is None else str(row["status"])


def queued_job(database: Database, kind: str, source_id: str) -> Job:
    """A stored job of ``kind`` for ``source_id`` (stage rows reference it)."""
    with database.uow() as uow:
        job = uow.jobs.get(uow.jobs.enqueue(kind, source_id=source_id).id)
    assert job is not None
    return job
