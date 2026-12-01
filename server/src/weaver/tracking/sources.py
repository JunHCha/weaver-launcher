"""Where each Source stands, from its stage rows and its jobs (ADR-054).

A Source's processing is decided by its newest ``interpret``/``summarize``
row in ``pipeline_stage_run`` (the highest ``id``) and its unfinished
``source.*`` jobs (``queued``, ``running`` or ``held``):

- **final, done**: that row is ``summarize``/``done``;
- **final, failed**: that row is ``failed`` and no unfinished job exists (a
  retry also closes the stage ``failed``, but its job is queued again);
- otherwise it is not final.

``FINAL_ROW`` is that rule as SQL; ``pipeline.reconcile``, a capture's
registration and ``sources retry/reprocess`` all use it, so a Source the
import brought over as finished (its ``summarize`` row) is never queued
again. Only the newest row counts: ``sources retry`` makes a Source unfinished
again by adding a new ``interpret`` ``waiting`` attempt, and nothing is
deleted.

``SourceStates`` names the state of every Source that has a stage row or an
unfinished job (operator views; ``--status`` of the ``sources`` commands):

- ``done``, ``failed``: final, as above;
- ``waiting_llm``: its job is held for the LLM gate or the policy, or its
  newest row is ``held`` (a batch member handed back while the gate closed);
- ``retry``: its job is queued again after a failed attempt (the newest row
  is ``failed``);
- ``processing``: anything else (waiting, running, deferred, or an open row
  whose job ``pipeline.reconcile`` has yet to register).
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, get_args

from weaver.db.conn import Conn
from weaver.db.database import Database, UnitOfWork

SourceState = Literal["done", "failed", "retry", "waiting_llm", "processing"]
SOURCE_STATES: tuple[SourceState, ...] = get_args(SourceState)
#: Job kinds of a Source's processing (``weaver.work.sources``).
SOURCE_JOB_KINDS = ("source.interpret", "source.summarize")
UNFINISHED_JOB_STATES = ("queued", "running", "held")

#: ``{s}``'s newest interpret/summarize row is final: ``summarize``/``done``,
#: or ``failed`` (a caller also requires that no unfinished job exists).
FINAL_ROW = (
    "EXISTS (SELECT 1 FROM pipeline_stage_run p"
    " WHERE p.source_id = {s} AND p.stage IN ('interpret', 'summarize')"
    " AND p.id = (SELECT max(q.id) FROM pipeline_stage_run q"
    "   WHERE q.source_id = {s} AND q.stage IN ('interpret', 'summarize'))"
    " AND ((p.stage = 'summarize' AND p.state = 'done') OR p.state = 'failed'))"
)
#: ``{s}`` has an unfinished ``source.*`` job (the kinds are parameter ``{k}``).
UNFINISHED_JOB = (
    "EXISTS (SELECT 1 FROM job j WHERE j.source_id = {s}"
    " AND j.kind = ANY({k}) AND j.state IN ('queued', 'running', 'held'))"
)


def final_row(source: str) -> str:
    return FINAL_ROW.format(s=source)


def unfinished_job(source: str, kinds: str) -> str:
    return UNFINISHED_JOB.format(s=source, k=kinds)


@dataclass(frozen=True)
class SourceStatus:
    source_id: str
    state: SourceState
    #: The error type of the newest row (failed, retry, waiting_llm only).
    error_code: str | None
    #: When the newest row last changed; None without a row.
    updated_at: datetime | None


_LATEST = (
    "WITH latest AS ("
    " SELECT DISTINCT ON (source_id) source_id, stage, state, error_code, updated_at"
    " FROM pipeline_stage_run WHERE stage IN ('interpret', 'summarize')"
    " ORDER BY source_id, id DESC),"
    " open_job AS ("
    " SELECT DISTINCT ON (source_id) source_id, state, hold_reason"
    " FROM job WHERE source_id IS NOT NULL AND kind = ANY(%(kinds)s)"
    " AND state IN ('queued', 'running', 'held')"
    " ORDER BY source_id, id DESC)"
    " SELECT source_id, l.stage, l.state, l.error_code, l.updated_at,"
    " j.state AS job_state, j.hold_reason"
    " FROM latest l FULL JOIN open_job j USING (source_id)"
)


def classify(
    stage: str | None,
    state: str | None,
    job_state: str | None,
    hold_reason: str | None,
) -> SourceState:
    """The rule of the module docstring for one Source's newest row and job."""
    if stage == "summarize" and state == "done":
        return "done"
    if job_state is None:
        return "failed" if state == "failed" else "processing"
    if state == "held" or (job_state == "held" and hold_reason in ("gate", "policy")):
        return "waiting_llm"
    if job_state == "queued" and state == "failed":
        return "retry"
    return "processing"


class SourceStates:
    """Read-only: each Source's state (see the module docstring)."""

    def __init__(self, source: Database | UnitOfWork | Conn) -> None:
        self._source = source

    def all(self) -> dict[str, SourceStatus]:
        """Every Source with a stage row or an unfinished job."""
        return self._query("", {})

    def of(self, source_ids: list[str]) -> dict[str, SourceStatus]:
        return self._query(" WHERE source_id = ANY(%(ids)s)", {"ids": source_ids})

    def counts(self) -> dict[str, int]:
        """Sources per state (states without any are left out)."""
        found: dict[str, int] = {}
        for status in self.all().values():
            found[status.state] = found.get(status.state, 0) + 1
        return dict(sorted(found.items()))

    def _query(self, where: str, params: dict[str, object]) -> dict[str, SourceStatus]:
        query = _LATEST + where + ' ORDER BY source_id COLLATE "C"'
        values = {"kinds": list(SOURCE_JOB_KINDS), **params}
        if isinstance(self._source, Database):
            with self._source.connection() as conn:
                rows = conn.execute(query, values).fetchall()
        else:
            conn = (
                self._source.conn
                if isinstance(self._source, UnitOfWork)
                else self._source
            )
            rows = conn.execute(query, values).fetchall()
        found: dict[str, SourceStatus] = {}
        for row in rows:
            state = classify(
                row["stage"], row["state"], row["job_state"], row["hold_reason"]
            )
            found[str(row["source_id"])] = SourceStatus(
                str(row["source_id"]),
                state,
                row["error_code"]
                if state in ("failed", "retry", "waiting_llm")
                else None,
                row["updated_at"],
            )
        return found
