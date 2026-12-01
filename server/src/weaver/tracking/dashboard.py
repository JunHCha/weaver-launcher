"""The pipeline dashboard's read model (``GET /api/pipeline/*``).

Every view is read in one read-only REPEATABLE READ transaction, so its counts,
rows and links describe one moment. The JSON shapes and their rules are
``weaver.web.pipeline_models``; this module fills them from the tables:

- **stages**: ``pipeline_stage_run``. A Source's state in a stage is its newest
  attempt there; its ``current`` attempt is its newest attempt of any stage
  (the highest ``id``, the row ``weaver.tracking.sources`` judges a Source
  by), so a retried Source is where the retry put it, not at the stage that
  failed. Counts are one aggregate over each stage's newest attempts, where a
  ``waiting``/``running``/``failed``/``held`` attempt counts only while it is
  its Source's current one (a stage filter finds exactly those Sources).
- **titles**: the LLM-made package title only (``summary_package``), never the
  phone item's title, which falls back to a draft's first line or a
  placeholder; a package title that is its draft's first line (what the
  summary stores when the LLM gave none) is ``None`` too (``_llm_title``).
- **verdicts**: ``summary_review`` and the newest ``review.apply`` job of the
  review's dedupe key: ``APPLIED`` is applied; ``RECEIVED`` follows the job
  (running: applying, held: held, failed: stopped, otherwise received).
- **lineage**: a Thread named by the ``threads`` of a review's ``prepared``
  came from that review (``exact``); one that only shares the review's Source
  is matched ``by_source``. The extraction call is the review's
  ``apply_llm_call_id``, or the newest successful ``approve`` call of its
  apply job (``exact``); without either it is unknown (``none``), as for
  imported history. The summary call is ``summary_package.llm_call_id``. A
  ``compiled`` edge joins a Thread the Wiki documents compiler has read (its
  ``seq`` at or below the ``wiki-documents`` bookmark) to each Wiki page of
  its Source: which page took which Thread is not recorded.
- **Thread references**: the Threads that retract, amend or correct one are
  found through ``weaver_thread_refs`` (an index), never by scanning bodies.
- **LLM calls**: only ``REAL_CALL`` rows; an ``outcome`` or gate reason that is
  not a short code is reported as a generic code.

Bodies never leave through these views except ``content`` (the Source's text,
Script, drafts and verdict inputs) and the opened Thread's own record in
``thread``. Failures are reported as codes (``error_type``), never as text.
"""

import base64
import binascii
import json
import re
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from functools import cache
from pathlib import PurePosixPath
from typing import Any, cast, get_args

from pydantic import ValidationError

from weaver.action.outbox import execution_thread_id
from weaver.db.conn import Conn
from weaver.db.database import Database
from weaver.events.sse import public_payload
from weaver.fabric.store import effective_tags
from weaver.jobs.queue import JobHoldReason, JobState
from weaver.llm.prompts import REGISTRY
from weaver.loom.summary import _topic as topic_of
from weaver.schema import Thread
from weaver.tracking.llm import REAL_CALL, gate_status, prompt_version_of
from weaver.tracking.stages import STAGE_STATES, STAGES, Stage, StageHistory, StageState
from weaver.web.editing import canonical_threads
from weaver.web.pipeline_models import (
    LINEAGE_LABELS,
    PAGE_LIMIT_DEFAULT,
    PROMPT_SLOTS,
    STAGE_TABLE,
    VERDICT_ACTION_LABELS,
    BatchRef,
    Channel,
    ContentRevision,
    ContentVerdict,
    CurrentStage,
    EdgeKind,
    GateStatus,
    HoldCounts,
    JobRef,
    JobRow,
    JobsSummary,
    Lineage,
    LineageConfidence,
    LineageEdge,
    LineageNode,
    LlmCallConfidence,
    LlmCallRow,
    PipelineFlows,
    PipelineSummary,
    PromptDetail,
    PromptList,
    PromptRow,
    PromptStats,
    PromptVersionRow,
    ReviewConfidence,
    ReviewRevision,
    ReviewTrace,
    SourceContent,
    SourceInfo,
    SourcePage,
    SourceRow,
    SourceTrace,
    StageAttempt,
    StageCounts,
    StageStates,
    StageSummary,
    StageTrace,
    ThreadDetail,
    ThreadOrigin,
    ThreadRef,
    VerdictCounts,
    VerdictPage,
    VerdictRef,
    VerdictRow,
    VerdictState,
    WikiPageRef,
    WorkerStatus,
    render_template,
)
from weaver.work.status import worker_lock_held

#: Newest Threads on the summary.
RECENT_THREADS = 10
#: A trace lists at most this many of the Source's newest jobs and calls.
TRACE_JOBS = 50
TRACE_CALLS = 100
TRACE_THREADS = 500
#: A prompt's statistics window and its recent calls.
PROMPT_WINDOW_DAYS = 7
PROMPT_RECENT_CALLS = 20
#: The Wiki compiler whose bookmark says a Thread reached the Wiki (the PARA
#: documents compiler, as the phone's compiled marker reads it).
WIKI_SCOPE = "wiki-documents"
APPLY_KIND = "review.apply"
#: Thread ID prefixes of Threads written from a person's Wiki edit.
_WIKI_EDIT_PREFIXES = ("wiki:", "wiki-field:", "wiki-check:")
#: Thread kinds the Wiki leaves out (so no ``compiled`` edge).
_NOT_COMPILED = ("태그정정", "거절", "실행")
_CODE = re.compile(r"^[A-Za-z][A-Za-z0-9_.\-]{0,63}$")
_CURSOR = re.compile(r"^(?P<kind>[sv])1:(?P<row>[1-9][0-9]{0,17})$")
#: Wrappers the worker puts before a job's real error type.
_WRAPPERS = ("RetryAt", "PermanentJobError", "HoldJob", "Defer", "LlmGateClosed")
_ABANDONED = re.compile(r"^on_exhausted failed \d+ times; failed without it: ")
_CHANNELS: frozenset[str] = frozenset(get_args(Channel))
_THREAD_KINDS = frozenset(("요청", "결정", "일정", "기록", "태그정정", "거절", "실행"))
#: What ``weaver.loom.summary`` titles a package whose draft has no line, and
#: the suffix it adds for a Webex part or correction (``work.sources``).
_UNTITLED = "검토할 내용"
_TITLE_SUFFIX = re.compile(r"(?: \(\d+/\d+\))?(?: 정정 \d+)?$")


class InvalidCursor(ValueError):
    """A ``cursor`` that this list never issued."""


# --- small helpers ------------------------------------------------------------------


def error_type(text: str | None) -> str | None:
    """A job's failure as its error type (``weaver.events.sse.public_payload``),
    looking through the worker's wrappers (``RetryAt: TimeoutError: ...``)."""
    if not text:
        return None
    text = _ABANDONED.sub("", text)
    head, _, rest = text.partition(": ")
    if head in _WRAPPERS and rest:
        text = rest
    found = public_payload({"error": text}).get("error_type")
    return str(found) if found is not None else None


def short_code(text: str | None, *, default: str) -> str:
    """``text`` when it is a short code, else ``default`` (never a sentence)."""
    if text is not None and _CODE.match(text):
        return text
    return default


def _error_code(code: str | None) -> str | None:
    """A stage's error code; one that is not a short code is never shown."""
    return None if code is None else short_code(code, default="error")


def _json(text: object) -> dict[str, Any]:
    if not isinstance(text, str):
        return {}
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _time(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _stage(value: object) -> Stage | None:
    for stage in STAGES:
        if value == stage:
            return stage
    return None


def encode_cursor(kind: str, row_id: int) -> str:
    return base64.urlsafe_b64encode(f"{kind}1:{row_id}".encode()).decode().rstrip("=")


def decode_cursor(kind: str, cursor: str | None) -> int | None:
    if cursor is None or cursor == "":
        return None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        text = base64.urlsafe_b64decode(padded.encode("ascii")).decode("ascii")
    except (binascii.Error, UnicodeError, ValueError):
        raise InvalidCursor("unreadable cursor") from None
    match = _CURSOR.match(text)
    if match is None or match["kind"] != kind:
        raise InvalidCursor("unreadable cursor")
    return int(match["row"])


@cache
def current_versions() -> dict[str, str]:
    """Each registered prompt's version in this code (its template's hash)."""
    return {spec.prompt_id: prompt_version_of(spec.template()) for spec in REGISTRY}


@cache
def _prompt_stage() -> dict[str, Stage]:
    return {prompt: info.key for info in STAGE_TABLE for prompt in info.prompts}


_CALL_COLUMNS = (
    "id, job_id, source_id, stage, purpose, backend, model, prompt_id,"
    " prompt_version, input_tokens, output_tokens, duration_ms, outcome, started_at"
)

#: Every review with where its verdict is (module docstring) and its job.
_VERDICTS = f"""
SELECT r.row_id, r.id, r.revision, r.verdict, r.prepared, r.stage,
       r.apply_job_id, r.apply_llm_call_id,
       j.id AS job_id, j.kind AS job_kind, j.state AS job_state,
       j.hold_reason AS job_hold_reason, j.attempts AS job_attempts,
       j.last_error AS job_last_error, j.finished_at AS job_finished_at,
       CASE WHEN r.stage = 'APPLIED' THEN 'applied'
            WHEN j.state = 'running' THEN 'applying'
            WHEN j.state = 'held' THEN 'held'
            WHEN j.state = 'failed' THEN 'stopped'
            ELSE 'received' END AS place
FROM summary_review r
LEFT JOIN LATERAL (
    SELECT id, kind, state, hold_reason, attempts, last_error, finished_at
    FROM job
    WHERE dedupe_key = '{APPLY_KIND}:' || r.id || ':' || r.revision
      AND kind = '{APPLY_KIND}'
    ORDER BY id DESC LIMIT 1
) j ON true
"""


# --- the read model -------------------------------------------------------------------


class Dashboard:
    """The dashboard's views over ``database``; times in ``zone``."""

    def __init__(self, database: Database, zone: tzinfo) -> None:
        self.database = database
        self.zone = zone

    @contextmanager
    def _snapshot(self) -> Iterator[Conn]:
        with self.database.connection() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            yield conn

    def _at(self, value: datetime | None) -> datetime | None:
        return None if value is None else value.astimezone(self.zone)

    # ---- summary -------------------------------------------------------------------

    def summary(self) -> PipelineSummary:
        with self._snapshot() as conn:
            now = self.database.clock()
            counts: dict[str, dict[str, int]] = {
                stage: dict.fromkeys(STAGE_STATES, 0) for stage in STAGES
            }
            oldest: dict[str, datetime] = {}
            for row in conn.execute(
                "SELECT stage, state, count(*) AS n,"
                " min(updated_at) FILTER (WHERE state = 'waiting') AS oldest"
                " FROM (SELECT DISTINCT ON (source_id, stage) source_id, id, stage,"
                "  state, updated_at FROM pipeline_stage_run"
                "  ORDER BY source_id, stage, attempt DESC) l"
                " JOIN (SELECT source_id, max(id) AS newest FROM pipeline_stage_run"
                "  GROUP BY source_id) n USING (source_id)"
                " WHERE l.state = 'done' OR l.id = n.newest"
                " GROUP BY stage, state"
            ).fetchall():
                counts[row["stage"]][row["state"]] = int(row["n"])
                if row["oldest"] is not None:
                    oldest[row["stage"]] = row["oldest"]
            gate = gate_status(conn)
            jobs = {"queued": 0, "running": 0, "held": 0}
            held = dict.fromkeys(("gate", "policy", "manual", "exhaust"), 0)
            for row in conn.execute(
                "SELECT state, hold_reason, count(*) AS n FROM job"
                " WHERE state IN ('queued', 'running', 'held')"
                " GROUP BY state, hold_reason"
            ).fetchall():
                jobs[row["state"]] += int(row["n"])
                if row["state"] == "held" and row["hold_reason"] in held:
                    held[row["hold_reason"]] += int(row["n"])
            failed = self._one(
                conn,
                "SELECT count(*) AS n FROM job WHERE state = 'failed'"
                " AND finished_at >= %s",
                (now - timedelta(hours=24),),
            )
            # Only a running job has a heartbeat (finishing clears it); the
            # job_running index holds exactly those rows.
            seen = conn.execute(
                "SELECT max(heartbeat_at) AS at FROM job WHERE state = 'running'"
            ).fetchone()
            running = worker_lock_held(conn)
            threads_total = self._one(conn, "SELECT count(*) AS n FROM fabric_thread")
            bookmark = self._bookmark(conn)
            recent = conn.execute(
                "SELECT seq, payload FROM fabric_thread ORDER BY seq DESC LIMIT %s",
                (RECENT_THREADS,),
            ).fetchall()
            reviews_open = self._one(
                conn,
                "SELECT count(*) AS n FROM (SELECT DISTINCT ON (id) id, revision"
                "  FROM summary_package ORDER BY id, revision DESC) latest"
                " JOIN summary_package p"
                "  ON p.id = latest.id AND p.revision = latest.revision"
                " WHERE NOT EXISTS (SELECT 1 FROM summary_review r"
                "  WHERE r.id = p.id AND r.revision = p.revision)"
                " AND NOT EXISTS (SELECT 1 FROM summary_superseded_source s"
                "  WHERE s.source_id = weaver_json_field(p.package, 'source_id'))",
            )
            places = dict.fromkeys(get_args(VerdictState), 0)
            for row in conn.execute(
                f"SELECT place, count(*) AS n FROM ({_VERDICTS}) v"
                " WHERE weaver_json_field(v.verdict, 'action') = ANY(%s)"
                " GROUP BY place",
                (list(VERDICT_ACTION_LABELS),),
            ).fetchall():
                places[row["place"]] = int(row["n"])
        return PipelineSummary(
            generated_at=now.astimezone(self.zone),
            threads_total=threads_total,
            gate=GateStatus(
                state=gate.state,
                reason_code=None
                if gate.reason is None
                else short_code(gate.reason, default="unavailable"),
                resume_at=self._at(gate.resume_at),
                updated_at=gate.updated_at.astimezone(self.zone),
            ),
            worker=WorkerStatus(
                state="running" if running else "stopped",
                last_seen_at=self._at(seen["at"] if seen else None),
                running_jobs=jobs["running"],
            ),
            stages=[
                StageSummary(
                    **info.model_dump(),
                    counts=StageCounts(**counts[info.key]),
                    oldest_waiting_at=self._at(oldest.get(info.key)),
                )
                for info in STAGE_TABLE
            ],
            flows=PipelineFlows(
                reviews_open=reviews_open, verdicts=VerdictCounts(**places)
            ),
            jobs=JobsSummary(
                queued=jobs["queued"],
                running=jobs["running"],
                held=jobs["held"],
                failed_24h=failed,
                held_by_reason=HoldCounts(**held),
            ),
            recent_threads=[
                ref
                for row in recent
                if (ref := self._thread_ref(row["seq"], row["payload"], bookmark))
            ],
        )

    # ---- sources ---------------------------------------------------------------------

    def sources(
        self,
        *,
        stage: Stage | None = None,
        states: Sequence[StageState] = (),
        cursor: str | None = None,
        limit: int = PAGE_LIMIT_DEFAULT,
    ) -> SourcePage:
        after = decode_cursor("s", cursor)
        params: dict[str, Any] = {
            "stage": stage,
            "states": list(states),
            "after": after,
            "limit": limit + 1,
        }
        filters: list[str] = []
        narrow: list[str] = []
        if stage is not None:
            filters.append("c.stage = %(stage)s")
            narrow.append("stage = %(stage)s")
        if states:
            filters.append("c.state = ANY(%(states)s)")
            narrow.append("state = ANY(%(states)s)")
        if narrow:
            # A current attempt in that stage and state is such a row: only
            # Sources that have one are looked at (pipeline_stage_run_stage).
            filters.append(
                "a.source_id IN (SELECT source_id FROM pipeline_stage_run WHERE "
                + " AND ".join(narrow)
                + ")"
            )
        current = (
            " LEFT JOIN LATERAL (SELECT p.stage, p.state, p.updated_at, p.attempt,"
            "  p.error_code FROM pipeline_stage_run p"
            "  WHERE p.source_id = a.source_id"
            "  ORDER BY p.id DESC LIMIT 1) c ON true"
        )
        where = " WHERE " + " AND ".join(filters) if filters else ""
        with self._snapshot() as conn:
            if filters:
                total = self._one(
                    conn,
                    f"SELECT count(*) AS n FROM archive_source a{current}{where}",
                    params,
                )
            else:
                total = self._one(conn, "SELECT count(*) AS n FROM archive_source")
            page_filter = filters + (["a.row_id < %(after)s"] if after else [])
            rows = conn.execute(
                "SELECT a.row_id, a.source_id, a.channel, a.source_json,"
                " c.stage, c.state, c.updated_at, c.attempt, c.error_code"
                f" FROM archive_source a{current}"
                + (" WHERE " + " AND ".join(page_filter) if page_filter else "")
                + " ORDER BY a.row_id DESC LIMIT %(limit)s",
                params,
            ).fetchall()
            more = len(rows) > limit
            rows = rows[:limit]
            ids = [str(row["source_id"]) for row in rows]
            latest = self._latest_states(conn, ids)
            calls = {
                str(row["source_id"]): int(row["n"])
                for row in conn.execute(
                    "SELECT source_id, count(*) AS n FROM llm_call"
                    f" WHERE source_id = ANY(%s) AND {REAL_CALL} GROUP BY source_id",
                    (ids,),
                ).fetchall()
            }
            threads = {
                str(row["src"]): int(row["n"])
                for row in conn.execute(
                    "SELECT weaver_json_field(payload, 'source_id') AS src,"
                    " count(*) AS n FROM fabric_thread"
                    " WHERE weaver_json_field(payload, 'source_id') = ANY(%s)"
                    " GROUP BY 1",
                    (ids,),
                ).fetchall()
            }
            packages = self._first_packages(conn, ids)
        result = []
        for row in rows:
            sid = str(row["source_id"])
            package = packages.get(sid)
            state = row["state"]
            result.append(
                SourceRow(
                    source_id=sid,
                    channel=self._channel(row["channel"]),
                    captured_at=self._at(
                        _time(_json(row["source_json"]).get("captured_at"))
                    ),
                    title=package.title if package else None,
                    current=None
                    if row["stage"] is None
                    else CurrentStage(
                        stage=row["stage"],
                        state=state,
                        since=row["updated_at"].astimezone(self.zone),
                    ),
                    stages=StageStates(
                        **{s: latest.get(sid, {}).get(s) for s in STAGES}
                    ),
                    attempts=int(row["attempt"] or 0),
                    error_code=_error_code(row["error_code"])
                    if state in ("failed", "held")
                    else None,
                    package_id=package.package_id if package else None,
                    thread_count=threads.get(sid, 0),
                    llm_calls=calls.get(sid, 0),
                    batched=bool(package and package.batched_by not in (None, sid)),
                )
            )
        last = rows[-1]["row_id"] if rows else None
        return SourcePage(
            items=result,
            next_cursor=encode_cursor("s", int(last)) if more and last else None,
            total=total,
        )

    def source(self, source_id: str) -> SourceTrace | None:
        with self._snapshot() as conn:
            archived = conn.execute(
                "SELECT channel, source_json FROM archive_source WHERE source_id = %s",
                (source_id,),
            ).fetchone()
            runs = StageHistory(conn).for_source(source_id)
            packages = self._first_packages(conn, [source_id])
            package = packages.get(source_id)
            if archived is None and not runs and package is None:
                return None
            jobs = conn.execute(
                "SELECT id, kind, state, hold_reason, attempts, last_error, lane,"
                " max_attempts, run_after, created_at, finished_at FROM job"
                " WHERE source_id = %s ORDER BY id DESC LIMIT %s",
                (source_id, TRACE_JOBS),
            ).fetchall()
            batch = self._batch(conn, package)
            calls = conn.execute(
                f"SELECT {_CALL_COLUMNS} FROM llm_call"
                f" WHERE (source_id = %s OR id = %s) AND {REAL_CALL}"
                " ORDER BY id DESC LIMIT %s",
                (
                    source_id,
                    batch.llm_call_id if batch else None,
                    TRACE_CALLS,
                ),
            ).fetchall()
            review = self._review_trace(conn, package, runs)
            bookmark = self._bookmark(conn)
            threads = conn.execute(
                "SELECT seq, payload FROM fabric_thread"
                " WHERE weaver_json_field(payload, 'source_id') = %s"
                " ORDER BY seq LIMIT %s",
                (source_id, TRACE_THREADS),
            ).fetchall()
            item = self._items(conn, [source_id]).get(source_id)
        source_json = _json(archived["source_json"]) if archived else {}
        imported = (
            bool(runs)
            and all(run.job_id is None and run.started_at is None for run in runs)
            and not jobs
            and not calls
        )
        return SourceTrace(
            source=SourceInfo(
                source_id=source_id,
                channel=self._channel(archived["channel"] if archived else None),
                captured_at=self._at(_time(source_json.get("captured_at"))),
                title=package.title if package else None,
                imported=imported,
            ),
            stages=[
                StageTrace(
                    key=info.key,
                    group=info.group,
                    label=info.label,
                    state=attempts[-1].state if attempts else None,
                    attempts=attempts,
                )
                for info in STAGE_TABLE
                for attempts in [
                    [
                        StageAttempt(
                            attempt=run.attempt,
                            state=run.state,
                            started_at=self._at(run.started_at),
                            finished_at=self._at(run.finished_at),
                            duration_ms=int(
                                (run.finished_at - run.started_at).total_seconds()
                                * 1000
                            )
                            if run.started_at and run.finished_at
                            else None,
                            error_code=_error_code(run.error_code),
                            job_id=run.job_id,
                        )
                        for run in runs
                        if run.stage == info.key
                    ]
                ]
            ],
            jobs=[self._job_row(row) for row in reversed(jobs)],
            llm_calls=[
                self._call(row)
                for row in sorted(calls, key=lambda r: (r["started_at"], r["id"]))
            ],
            batch=batch,
            review=review,
            threads=[
                ref
                for row in threads
                if (ref := self._thread_ref(row["seq"], row["payload"], bookmark))
            ],
            pages=self._pages(item),
        )

    def content(self, source_id: str) -> SourceContent | None:
        """The bodies of one Source (the only view that carries them)."""
        with self._snapshot() as conn:
            archived = conn.execute(
                "SELECT 1 FROM archive_source WHERE source_id = %s", (source_id,)
            ).fetchone()
            package = self._first_packages(conn, [source_id]).get(source_id)
            if archived is None and package is None:
                return None
            revisions = (
                conn.execute(
                    "SELECT revision, package, script FROM summary_package"
                    " WHERE id = %s ORDER BY revision",
                    (package.package_id,),
                ).fetchall()
                if package
                else []
            )
            reviews = (
                {
                    int(row["revision"]): row
                    for row in conn.execute(
                        "SELECT revision, verdict, prepared, stage FROM summary_review"
                        " WHERE id = %s",
                        (package.package_id,),
                    ).fetchall()
                }
                if package
                else {}
            )
            spun = conn.execute(
                "SELECT thread FROM spinner_result WHERE source_id = %s"
                ' AND thread IS NOT NULL ORDER BY version COLLATE "C" DESC LIMIT 1',
                (source_id,),
            ).fetchone()
        drafts = [_json(row["package"]) for row in revisions]
        script = str(revisions[0]["script"]) if revisions else None
        if script is None and spun is not None:
            text = _json(spun["thread"]).get("text")
            script = text if isinstance(text, str) else None
        first = drafts[0] if drafts else {}
        source_text = first.get("source_text")
        approved: str | None = None
        content_revisions = []
        for row, draft in zip(revisions, drafts, strict=True):
            revision = int(row["revision"])
            review = reviews.get(revision)
            verdict = _json(review["verdict"]) if review else {}
            action = verdict.get("action")
            if (
                review
                and review["stage"] == "APPLIED"
                and action in ("approve", "edit")
            ):
                body = (_json(review["prepared"]).get("summary") or {}).get("body")
                approved = body if isinstance(body, str) else approved
            content_revisions.append(
                ContentRevision(
                    revision=revision,
                    draft_body=str(draft.get("draft_body") or ""),
                    verdict=None
                    if action not in VERDICT_ACTION_LABELS
                    else ContentVerdict(
                        action=action,
                        edited_body=verdict.get("edited_body"),
                        answers=[str(a) for a in verdict.get("answers") or []],
                        feedback=verdict.get("feedback"),
                    ),
                )
            )
        return SourceContent(
            source_id=source_id,
            source_text=source_text
            if isinstance(source_text, str) and source_text
            else None,
            script=script,
            revisions=content_revisions,
            approved_body=approved,
        )

    # ---- prompts ---------------------------------------------------------------------

    def prompts(self) -> PromptList:
        with self._snapshot() as conn:
            rows = self._prompt_rows(conn)
        return PromptList(items=rows)

    def prompt(self, prompt_id: str) -> PromptDetail | None:
        spec = next((s for s in REGISTRY if s.prompt_id == prompt_id), None)
        if spec is None:
            return None
        with self._snapshot() as conn:
            [row] = self._prompt_rows(conn, only=prompt_id)
            recent = conn.execute(
                f"SELECT {_CALL_COLUMNS} FROM llm_call"
                f" WHERE prompt_id = %s AND {REAL_CALL} ORDER BY id DESC LIMIT %s",
                (prompt_id, PROMPT_RECENT_CALLS),
            ).fetchall()
        return PromptDetail(
            **row.model_dump(),
            template=render_template(prompt_id, spec.template()),
            slots=list(PROMPT_SLOTS.get(prompt_id, ())),
            recent_calls=[self._call(r) for r in recent],
        )

    def _prompt_rows(self, conn: Conn, *, only: str | None = None) -> list[PromptRow]:
        now = self.database.clock()
        versions: dict[str, list[tuple[str, datetime]]] = {}
        for row in conn.execute(
            "SELECT prompt_id, version, first_seen_at FROM prompt_version"
            " WHERE %(only)s::text IS NULL OR prompt_id = %(only)s"
            " ORDER BY first_seen_at DESC, version",
            {"only": only},
        ).fetchall():
            versions.setdefault(row["prompt_id"], []).append(
                (row["version"], row["first_seen_at"])
            )
        uses = {
            (row["prompt_id"], row["prompt_version"]): int(row["n"])
            for row in conn.execute(
                "SELECT prompt_id, prompt_version, count(*) AS n FROM llm_call"
                f" WHERE prompt_id IS NOT NULL AND {REAL_CALL}"
                " AND (%(only)s::text IS NULL OR prompt_id = %(only)s)"
                " GROUP BY prompt_id, prompt_version",
                {"only": only},
            ).fetchall()
        }
        stats = {
            row["prompt_id"]: row
            for row in conn.execute(
                "SELECT prompt_id, count(*) AS calls,"
                " count(*) FILTER (WHERE outcome NOT IN ('succeeded', 'pending'))"
                " AS failures, avg(duration_ms) AS duration,"
                " COALESCE(sum(input_tokens), 0) AS input_tokens,"
                " COALESCE(sum(output_tokens), 0) AS output_tokens,"
                " max(started_at) AS last_called_at FROM llm_call"
                f" WHERE started_at >= %(since)s AND {REAL_CALL}"
                " AND prompt_id IS NOT NULL"
                " AND (%(only)s::text IS NULL OR prompt_id = %(only)s)"
                " GROUP BY prompt_id",
                {"since": now - timedelta(days=PROMPT_WINDOW_DAYS), "only": only},
            ).fetchall()
        }
        stage_of = _prompt_stage()
        current = current_versions()
        order = {prompt: i for i, prompt in enumerate(stage_of)}
        rows = []
        for spec in sorted(REGISTRY, key=lambda s: order.get(s.prompt_id, len(order))):
            if only is not None and spec.prompt_id != only:
                continue
            pid = spec.prompt_id
            stat = stats.get(pid)
            rows.append(
                PromptRow(
                    prompt_id=pid,
                    purpose=spec.purpose,
                    stage=stage_of[pid],
                    path=spec.path,
                    symbol=spec.symbol,
                    inputs=list(spec.inputs),
                    current_version=current[pid],
                    versions=[
                        PromptVersionRow(
                            version=version,
                            first_seen_at=seen.astimezone(self.zone),
                            current=version == current[pid],
                            calls=uses.get((pid, version), 0),
                        )
                        for version, seen in versions.get(pid, [])
                    ],
                    stats=PromptStats(
                        window_days=PROMPT_WINDOW_DAYS,
                        calls=int(stat["calls"]) if stat else 0,
                        failures=int(stat["failures"]) if stat else 0,
                        avg_duration_ms=round(stat["duration"])
                        if stat and stat["duration"] is not None
                        else None,
                        input_tokens=int(stat["input_tokens"]) if stat else 0,
                        output_tokens=int(stat["output_tokens"]) if stat else 0,
                        last_called_at=self._at(
                            stat["last_called_at"] if stat else None
                        ),
                    ),
                )
            )
        return rows

    # ---- verdicts --------------------------------------------------------------------

    def verdicts(
        self,
        *,
        states: Sequence[VerdictState] = (),
        cursor: str | None = None,
        limit: int = PAGE_LIMIT_DEFAULT,
    ) -> VerdictPage:
        after = decode_cursor("v", cursor)
        params: dict[str, Any] = {
            "states": list(states),
            "after": after,
            "limit": limit + 1,
            "actions": list(VERDICT_ACTION_LABELS),
        }
        # A verdict whose action cannot be read is never listed, nor counted.
        where = "WHERE weaver_json_field(v.verdict, 'action') = ANY(%(actions)s)"
        if states:
            where += " AND v.place = ANY(%(states)s)"
        with self._snapshot() as conn:
            total = self._one(
                conn, f"SELECT count(*) AS n FROM ({_VERDICTS}) v {where}", params
            )
            page = [where]
            if after:
                page.append("AND v.row_id < %(after)s")
            rows = conn.execute(
                "SELECT v.*, weaver_json_field(p.package, 'source_id') AS source_id,"
                " weaver_json_field(f.package, 'title') AS title,"
                " weaver_json_field(f.package, 'draft_body') AS draft,"
                " o.operation_id, o.created_at AS operation_at"
                f" FROM ({_VERDICTS}) v"
                " LEFT JOIN summary_package p"
                "  ON p.id = v.id AND p.revision = v.revision"
                " LEFT JOIN summary_package f ON f.id = v.id AND f.revision = 1"
                " LEFT JOIN mobile_operation o ON o.kind = 'verdict'"
                "  AND o.key = v.id || ':' || v.revision "
                + " ".join(page)
                + " ORDER BY v.row_id DESC LIMIT %(limit)s",
                params,
            ).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        items = []
        for row in rows:
            verdict = _json(row["verdict"])
            action = verdict.get("action")
            if action not in VERDICT_ACTION_LABELS:
                continue
            prepared = _json(row["prepared"])
            ref = self._verdict_ref(row, verdict, prepared)
            items.append(
                VerdictRow(
                    package_id=str(row["id"]),
                    revision=int(row["revision"]),
                    source_id=str(row["source_id"] or ""),
                    title=_llm_title(row["title"], row["draft"]),
                    action=action,
                    state=row["place"],
                    hold_reason=row["job_hold_reason"]
                    if row["place"] == "held"
                    else None,
                    received_at=ref.received_at,
                    applied_at=ref.applied_at,
                    operation_id=row["operation_id"],
                    job=self._job_ref(row) if action != "reject" else None,
                    thread_count=len(prepared.get("threads") or [])
                    if row["stage"] == "APPLIED"
                    else 0,
                )
            )
        last = rows[-1]["row_id"] if rows else None
        return VerdictPage(
            items=items,
            next_cursor=encode_cursor("v", int(last)) if more and last else None,
            total=total,
        )

    # ---- one Thread ------------------------------------------------------------------

    def thread(self, thread_id: str) -> ThreadDetail | None:
        with self._snapshot() as conn:
            row = conn.execute(
                "SELECT seq, payload FROM fabric_thread WHERE thread_id = %s",
                (thread_id,),
            ).fetchone()
            if row is None:
                return None
            target = _parse_thread(row["seq"], row["payload"])
            if target is None:
                return None
            # Every Thread naming this one: corrections, retractions, amends.
            mentions = [
                t
                for t in _naming(conn, [thread_id])
                if t.thread_id != thread_id and thread_id in _references_of(t)
            ]
            corrections = [
                t.thread_id
                for t in mentions
                if t.correction is not None and t.correction.target == thread_id
            ]
            undoing = [
                t for t in _naming(conn, corrections) if t.retracts in corrections
            ]
            subset = {t.thread_id: t for t in [target, *mentions, *undoing]}
            ordered = sorted(
                subset.values(), key=lambda t: (t.occurred_at, t.recorded_at, t.seq)
            )
            tags = effective_tags(ordered)[thread_id]
            lineage = _LineageBuilder(self, conn, target, mentions).build()
        record = target.model_copy(
            update={
                "tags": tags,
                "occurred_at": target.occurred_at.astimezone(self.zone),
                "recorded_at": target.recorded_at.astimezone(self.zone),
            }
        )
        [record] = canonical_threads(self.database, [record])
        origin, confidence, nodes, edges = lineage
        return ThreadDetail(
            thread=record,
            origin=origin,
            lineage=Lineage(nodes=nodes, edges=edges),
            confidence=confidence,
        )

    # ---- shared readers --------------------------------------------------------------

    @staticmethod
    def _one(conn: Conn, query: str, params: Any = None) -> int:
        row = conn.execute(query, params).fetchone()
        return 0 if row is None else int(row["n"])

    @staticmethod
    def _bookmark(conn: Conn) -> int | None:
        row = conn.execute(
            "SELECT seq FROM wiki_compiler_bookmark WHERE scope = %s", (WIKI_SCOPE,)
        ).fetchone()
        return None if row is None else int(row["seq"])

    def _thread_ref(
        self, seq: int, payload: str, bookmark: int | None
    ) -> ThreadRef | None:
        data = _json(payload)
        recorded = _time(data.get("recorded_at"))
        thread_id, source_id = data.get("thread_id"), data.get("source_id")
        if (
            data.get("kind") not in _THREAD_KINDS
            or recorded is None
            or not isinstance(thread_id, str)
            or not isinstance(source_id, str)
        ):
            return None
        return ThreadRef(
            thread_id=thread_id,
            seq=int(seq),
            kind=data["kind"],
            source_id=source_id,
            recorded_at=recorded.astimezone(self.zone),
            wiki_compiled=None if bookmark is None else bookmark >= int(seq),
        )

    @staticmethod
    def _latest_states(conn: Conn, ids: list[str]) -> dict[str, dict[str, StageState]]:
        latest: dict[str, dict[str, StageState]] = {}
        for row in conn.execute(
            "SELECT DISTINCT ON (source_id, stage) source_id, stage, state"
            " FROM pipeline_stage_run WHERE source_id = ANY(%s)"
            " ORDER BY source_id, stage, attempt DESC",
            (ids,),
        ).fetchall():
            latest.setdefault(row["source_id"], {})[row["stage"]] = row["state"]
        return latest

    @staticmethod
    def _items(conn: Conn, ids: list[str]) -> dict[str, dict[str, Any]]:
        """The phone's progress items (title, pages) of ``ids``."""
        return {
            str(row["source_id"]): _json(row["payload"])
            for row in conn.execute(
                "SELECT source_id, payload FROM pipeline_item WHERE source_id = ANY(%s)",
                (ids,),
            ).fetchall()
        }

    @staticmethod
    def _first_packages(conn: Conn, ids: list[str]) -> dict[str, "_Package"]:
        """Each Source's first package (revision 1 saved first) and its call."""
        found: dict[str, _Package] = {}
        rows = conn.execute(
            "SELECT DISTINCT ON (src) weaver_json_field(p.package, 'source_id') AS src,"
            " p.id, p.created_at, p.llm_call_id,"
            " weaver_json_field(p.package, 'title') AS title,"
            " weaver_json_field(p.package, 'draft_body') AS draft,"
            " c.source_id AS call_source"
            " FROM summary_package p LEFT JOIN llm_call c ON c.id = p.llm_call_id"
            " WHERE weaver_json_field(p.package, 'source_id') = ANY(%s)"
            " AND p.revision = 1 ORDER BY src, p.row_id",
            (ids,),
        ).fetchall()
        for row in rows:
            found[str(row["src"])] = _Package(
                package_id=str(row["id"]),
                title=_llm_title(row["title"], row["draft"]),
                llm_call_id=row["llm_call_id"],
                batched_by=row["call_source"],
            )
        return found

    def _batch(self, conn: Conn, package: "_Package | None") -> BatchRef | None:
        if package is None or package.llm_call_id is None:
            return None
        members = [
            str(row["src"])
            for row in conn.execute(
                "SELECT weaver_json_field(package, 'source_id') AS src"
                " FROM summary_package WHERE llm_call_id = %s AND revision = 1"
                " ORDER BY row_id",
                (package.llm_call_id,),
            ).fetchall()
            if row["src"]
        ]
        lead = package.batched_by
        if lead is None or (len(members) < 2 and lead in members):
            return None
        return BatchRef(
            lead_source_id=lead,
            member_source_ids=members,
            llm_call_id=package.llm_call_id,
        )

    def _review_trace(
        self, conn: Conn, package: "_Package | None", runs: Iterable[Any]
    ) -> ReviewTrace | None:
        if package is None:
            return None
        revisions = conn.execute(
            "SELECT revision, created_at FROM summary_package WHERE id = %s"
            " ORDER BY revision",
            (package.package_id,),
        ).fetchall()
        reviews = self._reviews(conn, package.package_id)
        summarized = [
            run
            for run in runs
            if run.stage == "summarize" and run.state == "done" and run.job_id
        ]
        result = []
        previous: dict[str, Any] | None = None
        for row in revisions:
            revision = int(row["revision"])
            review = reviews.get(revision)
            created = row["created_at"]
            if created is None and revision == 1 and summarized:
                created = summarized[-1].finished_at
            elif created is None and previous is not None:
                created = (
                    previous["job_finished_at"]
                    if previous["job_state"] == "succeeded"
                    else None
                )
            verdict = _json(review["verdict"]) if review is not None else {}
            result.append(
                ReviewRevision(
                    revision=revision,
                    created_at=self._at(created),
                    # A verdict whose action cannot be read is left out, as
                    # the verdict list and the lineage leave it out.
                    verdict=None
                    if review is None
                    or verdict.get("action") not in VERDICT_ACTION_LABELS
                    else self._verdict_ref(review, verdict, _json(review["prepared"])),
                )
            )
            previous = review
        superseded = conn.execute(
            "SELECT 1 FROM summary_superseded_source s JOIN summary_package p"
            " ON s.source_id = weaver_json_field(p.package, 'source_id')"
            " WHERE p.id = %s LIMIT 1",
            (package.package_id,),
        ).fetchone()
        return ReviewTrace(
            package_id=package.package_id,
            open=bool(revisions)
            and int(revisions[-1]["revision"]) not in reviews
            and superseded is None,
            revisions=result,
        )

    @staticmethod
    def _reviews(conn: Conn, package_id: str) -> dict[int, dict[str, Any]]:
        return {
            int(row["revision"]): dict(row)
            for row in conn.execute(
                "SELECT v.*, o.operation_id, o.created_at AS operation_at"
                f" FROM ({_VERDICTS}) v LEFT JOIN mobile_operation o"
                " ON o.kind = 'verdict' AND o.key = v.id || ':' || v.revision"
                " WHERE v.id = %s",
                (package_id,),
            ).fetchall()
        }

    def _verdict_ref(
        self, row: Any, verdict: dict[str, Any], prepared: dict[str, Any]
    ) -> VerdictRef:
        action = verdict.get("action")
        assert action in VERDICT_ACTION_LABELS
        received = _time(prepared.get("received_at")) or row["operation_at"]
        applied: datetime | None = None
        if row["stage"] == "APPLIED":
            if action == "reject":
                applied = received or _time(prepared.get("applied_at"))
            elif row["job_state"] == "succeeded":
                applied = row["job_finished_at"]
            else:
                applied = _time(prepared.get("applied_at"))
        return VerdictRef(
            action=action,
            state=row["place"],
            received_at=self._at(received),
            applied_at=self._at(applied),
            operation_id=row["operation_id"],
            edited=action == "edit",
            has_feedback=bool(verdict.get("feedback")),
            answer_count=len(verdict.get("answers") or []),
        )

    @staticmethod
    def _job_ref(row: Any) -> JobRef | None:
        if row["job_id"] is None:
            return None
        return JobRef(
            id=int(row["job_id"]),
            kind=str(row["job_kind"]),
            state=row["job_state"],
            hold_reason=row["job_hold_reason"],
            attempts=int(row["job_attempts"]),
            error_type=error_type(row["job_last_error"]),
        )

    def _job_row(self, row: Any) -> JobRow:
        state: JobState = row["state"]
        hold: JobHoldReason | None = row["hold_reason"]
        return JobRow(
            id=int(row["id"]),
            kind=str(row["kind"]),
            state=state,
            hold_reason=hold,
            attempts=int(row["attempts"]),
            error_type=error_type(row["last_error"]),
            lane=str(row["lane"]),
            max_attempts=int(row["max_attempts"]),
            run_after=row["run_after"].astimezone(self.zone),
            created_at=row["created_at"].astimezone(self.zone),
            finished_at=self._at(row["finished_at"]),
        )

    def _call(self, row: Any) -> LlmCallRow:
        prompt_id = row["prompt_id"]
        version = row["prompt_version"]
        current = current_versions().get(prompt_id) if prompt_id else None
        return LlmCallRow(
            id=int(row["id"]),
            job_id=row["job_id"],
            source_id=row["source_id"],
            stage=_stage(row["stage"]),
            purpose=str(row["purpose"]),
            backend=str(row["backend"]),
            model=row["model"],
            prompt_id=prompt_id,
            prompt_version=version,
            prompt_current=None
            if current is None or version is None
            else version == current,
            input_tokens=row["input_tokens"],
            output_tokens=row["output_tokens"],
            duration_ms=row["duration_ms"],
            outcome=short_code(row["outcome"], default="failed"),
            started_at=row["started_at"].astimezone(self.zone),
        )

    @staticmethod
    def _channel(value: object) -> Channel | None:
        if isinstance(value, str) and value in _CHANNELS:
            return cast(Channel, value)
        return None

    def _pages(self, item: dict[str, Any] | None) -> list[WikiPageRef]:
        return [
            WikiPageRef(path=path, title=PurePosixPath(path).stem)
            for page in (item or {}).get("pages") or []
            if isinstance(page, dict) and isinstance(path := page.get("path"), str)
        ]


@dataclass(frozen=True)
class _Package:
    package_id: str
    title: str | None
    llm_call_id: int | None
    #: The Source of the summary call (another Source's: a batch member).
    batched_by: str | None


def _parse_thread(seq: int, payload: str) -> Thread | None:
    try:
        return Thread.model_validate({**json.loads(payload), "seq": seq})
    except (ValueError, ValidationError):
        return None


def _references_of(t: Thread) -> tuple[str | None, ...]:
    """The Threads ``t`` retracts, amends or corrects (``weaver_thread_refs``)."""
    return (t.retracts, t.amends, t.correction.target if t.correction else None)


def _naming(conn: Conn, thread_ids: list[str]) -> list[Thread]:
    """Threads that retract, amend or correct any of ``thread_ids``, found
    through the ``fabric_thread_refs`` index (migration 0012)."""
    if not thread_ids:
        return []
    return [
        t
        for r in conn.execute(
            "SELECT seq, payload FROM fabric_thread"
            " WHERE weaver_thread_refs(payload) && %s::text[] ORDER BY seq",
            (thread_ids,),
        ).fetchall()
        if (t := _parse_thread(r["seq"], r["payload"])) is not None
    ]


def _llm_title(value: object, draft: object) -> str | None:
    """A package's title when the LLM made it. When the LLM gives none the
    summary stores its draft's first line instead (``weaver.loom.summary``:
    ``_topic`` of the body, or ``_UNTITLED``, then the Webex part and
    correction suffix): such a title is a body line and is ``None`` here.
    An LLM title that is word for word the draft's first line is left out
    too; the stored package cannot tell the two apart."""
    if not isinstance(value, str) or not (title := value.strip()):
        return None
    bare = _TITLE_SUFFIX.sub("", title)
    if bare == _UNTITLED or (isinstance(draft, str) and bare == topic_of(draft)):
        return None
    return title


# --- lineage --------------------------------------------------------------------------


@dataclass
class _LineageBuilder:
    """One Thread's lineage (module docstring), read on the view's snapshot."""

    view: Dashboard
    conn: Conn
    target: Thread
    mentions: list[Thread]
    nodes: dict[str, LineageNode] = field(default_factory=dict)
    edges: dict[tuple[str, str, str], LineageEdge] = field(default_factory=dict)

    def build(
        self,
    ) -> tuple[ThreadOrigin, LineageConfidence, list[LineageNode], list[LineageEdge]]:
        t = self.target
        review, reviews = self._review_of(t)
        origin: ThreadOrigin
        confidence = LineageConfidence(review=None, llm_call=None)
        if t.kind == "실행":
            origin = "execution"
            self._execution(t)
        elif review is not None:
            origin = "rejection" if t.kind == "거절" else "approval"
            call = self._review_chain(review)
            confidence = LineageConfidence(
                review="exact", llm_call="exact" if call else "none"
            )
        elif t.kind == "거절":
            origin = "rejection"
            confidence = self._by_source(reviews)
        elif t.thread_id.startswith(_WIKI_EDIT_PREFIXES):
            origin = "wiki_edit"
        elif t.actor == "ai_approved":
            origin = "reextract"
            confidence = self._by_source(reviews)
        elif t.actor == "human":
            origin = "human_edit"
        else:
            origin = "system"
        thread_node = self._thread(t)
        if origin in ("reextract", "system") or (
            origin == "rejection" and review is None
        ):
            source = self._source(t.source_id)
            if source is not None:
                self._edge(source, thread_node, "recorded")
        self._references(t)
        return origin, confidence, list(self.nodes.values()), list(self.edges.values())

    def _by_source(self, reviews: list[dict[str, Any]]) -> LineageConfidence:
        review: ReviewConfidence | None = "by_source" if reviews else None
        call: LlmCallConfidence | None = "none" if reviews else None
        return LineageConfidence(review=review, llm_call=call)

    # ---- the review that wrote the Thread ----------------------------------------------

    def _review_of(
        self, t: Thread
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        reviews = [
            dict(row)
            for row in self.conn.execute(
                "SELECT v.*, o.operation_id, o.created_at AS operation_at"
                f" FROM ({_VERDICTS}) v LEFT JOIN mobile_operation o"
                " ON o.kind = 'verdict' AND o.key = v.id || ':' || v.revision"
                " WHERE v.id IN (SELECT id FROM summary_package"
                "  WHERE weaver_json_field(package, 'source_id') = %s)"
                " ORDER BY v.row_id",
                (t.source_id,),
            ).fetchall()
        ]
        for review in reviews:
            threads = _json(review["prepared"]).get("threads") or []
            if any(
                isinstance(d, dict) and d.get("thread_id") == t.thread_id
                for d in threads
            ):
                return review, reviews
        return None, reviews

    def _review_chain(self, final: dict[str, Any]) -> int | None:
        """Source → Script → summary call → revisions and verdicts → the
        extraction call → the review's Threads → Wiki pages and Actions.
        Returns the final extraction call's id, if known."""
        pid, last = str(final["id"]), int(final["revision"])
        sid = self.target.source_id
        source = self._source(sid)
        upstream = source
        script = self._script(sid)
        if script is not None:
            if source is not None:
                self._edge(source, script, "interpreted")
            upstream = script
        reviews = self.view._reviews(self.conn, pid)
        revisions = self.conn.execute(
            "SELECT revision, created_at, llm_call_id FROM summary_package"
            " WHERE id = %s AND revision <= %s ORDER BY revision",
            (pid, last),
        ).fetchall()
        runs = StageHistory(self.conn).for_source(sid)
        summarized = [
            r for r in runs if r.stage == "summarize" and r.state == "done" and r.job_id
        ]
        before: str | None = None  # the node a revision comes from
        previous: dict[str, Any] | None = None
        call_id: int | None = None
        for row in revisions:
            revision = int(row["revision"])
            created = row["created_at"]
            if created is None and revision == 1 and summarized:
                created = summarized[-1].finished_at
            elif created is None and previous is not None:
                created = (
                    previous["job_finished_at"]
                    if previous["job_state"] == "succeeded"
                    else None
                )
            node = self._node(
                "package_revision",
                f"{pid}:{revision}",
                ref=pid,
                label=f"revision {revision}",
                at=created,
                source_id=sid,
                revision=revision,
            )
            if revision == 1:
                summary = self._call(row["llm_call_id"])
                if summary is not None:
                    if upstream is not None:
                        self._edge(upstream, summary, "summarized")
                    self._edge(summary, node, "summarized")
                elif upstream is not None:
                    self._edge(upstream, node, "summarized")
            elif before is not None:
                self._edge(before, node, "revised")
            review = reviews.get(revision)
            if review is None:
                break
            verdict = _json(review["verdict"])
            action = verdict.get("action")
            if action not in VERDICT_ACTION_LABELS:
                break
            ref = self.view._verdict_ref(review, verdict, _json(review["prepared"]))
            decided = self._node(
                "verdict",
                f"{pid}:{revision}",
                ref=pid,
                label=VERDICT_ACTION_LABELS[action],
                at=ref.received_at,
                source_id=sid,
                revision=revision,
                action=action,
                state=ref.state,
            )
            self._edge(node, decided, "decided")
            before = decided
            call_id = self._apply_call(review) if action != "reject" else None
            extraction = self._call(call_id)
            if extraction is not None:
                self._edge(decided, extraction, "extracted")
                before = extraction
            previous = review
        recorder = before
        siblings = [
            str(d["thread_id"])
            for d in _json(final["prepared"]).get("threads") or []
            if isinstance(d, dict) and isinstance(d.get("thread_id"), str)
        ]
        threads = self._fabric(siblings)
        for thread in threads:
            node = self._thread(thread)
            if recorder is not None:
                self._edge(recorder, node, "recorded")
        self._pages(sid, [t for t in threads if t.kind not in _NOT_COMPILED])
        self._actions(threads)
        return call_id

    def _apply_call(self, review: dict[str, Any]) -> int | None:
        if review["apply_llm_call_id"] is not None:
            return int(review["apply_llm_call_id"])
        job = review["apply_job_id"] or review["job_id"]
        if job is None:
            return None
        row = self.conn.execute(
            "SELECT max(id) AS id FROM llm_call WHERE job_id = %s"
            " AND stage = 'approve' AND outcome = 'succeeded'",
            (job,),
        ).fetchone()
        return None if row is None or row["id"] is None else int(row["id"])

    # ---- nodes -------------------------------------------------------------------------

    def _source(self, source_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT source_json FROM archive_source WHERE source_id = %s",
            (source_id,),
        ).fetchone()
        if row is None:
            return None
        package = self.view._first_packages(self.conn, [source_id]).get(source_id)
        return self._node(
            "source",
            source_id,
            ref=source_id,
            label=(package.title if package else None) or "",
            at=_time(_json(row["source_json"]).get("captured_at")),
        )

    def _script(self, source_id: str) -> str | None:
        spun = self.conn.execute(
            "SELECT 1 FROM spinner_result WHERE source_id = %s"
            " AND thread IS NOT NULL LIMIT 1",
            (source_id,),
        ).fetchone()
        if spun is None:
            return None
        done = [
            run
            for run in StageHistory(self.conn).for_source(source_id)
            if run.stage == "interpret" and run.state == "done"
        ]
        return self._node(
            "script",
            source_id,
            ref=source_id,
            label=str(LINEAGE_LABELS["script"]),
            at=done[-1].finished_at if done else None,
        )

    def _call(self, call_id: int | None) -> str | None:
        if call_id is None:
            return None
        row = self.conn.execute(
            "SELECT id, purpose, prompt_id, outcome, started_at FROM llm_call"
            " WHERE id = %s",
            (call_id,),
        ).fetchone()
        if row is None:
            return None
        return self._node(
            "llm_call",
            str(row["id"]),
            ref=str(row["id"]),
            label=str(row["prompt_id"] or row["purpose"]),
            at=row["started_at"],
            prompt_id=row["prompt_id"],
            outcome=short_code(row["outcome"], default="failed"),
        )

    def _thread(self, t: Thread) -> str:
        return self._node(
            "thread",
            t.thread_id,
            ref=t.thread_id,
            label=t.kind,
            at=t.recorded_at,
            thread_kind=t.kind,
            seq=t.seq,
        )

    def _fabric(self, ids: list[str]) -> list[Thread]:
        if not ids:
            return []
        rows = self.conn.execute(
            "SELECT seq, payload FROM fabric_thread WHERE thread_id = ANY(%s)"
            " ORDER BY seq",
            (ids,),
        ).fetchall()
        return [
            t for r in rows if (t := _parse_thread(r["seq"], r["payload"])) is not None
        ]

    def _pages(self, source_id: str, threads: list[Thread]) -> None:
        """``compiled`` edges (module docstring): only Threads the Wiki
        documents compiler has read, to each page of their Source."""
        bookmark = self.view._bookmark(self.conn)
        threads = [t for t in threads if bookmark is not None and t.seq <= bookmark]
        if not threads:
            return
        item = self.view._items(self.conn, [source_id]).get(source_id)
        for page in (item or {}).get("pages") or []:
            path = page.get("path") if isinstance(page, dict) else None
            if not isinstance(path, str):
                continue
            node = self._node(
                "wiki_page",
                path,
                ref=path,
                label=PurePosixPath(path).stem,
                at=_time(page.get("updated_at")),
            )
            for thread in threads:
                self._edge(f"thread:{thread.thread_id}", node, "compiled")

    def _actions(self, threads: list[Thread]) -> None:
        ids = [t.thread_id for t in threads]
        if not ids:
            return
        actions = self.conn.execute(
            "SELECT action_id, kind, thread_id FROM action_outbox"
            " WHERE thread_id = ANY(%s) ORDER BY row_id",
            (ids,),
        ).fetchall()
        results = {
            t.thread_id: t
            for t in self._fabric(
                [execution_thread_id(str(a["action_id"])) for a in actions]
            )
        }
        for action in actions:
            node = self._node(
                "action",
                str(action["action_id"]),
                ref=str(action["action_id"]),
                label=str(action["kind"]),
                at=None,
            )
            self._edge(f"thread:{action['thread_id']}", node, "dispatched")
            result = results.get(execution_thread_id(str(action["action_id"])))
            if result is not None:
                self._edge(node, self._thread(result), "executed")

    def _execution(self, t: Thread) -> None:
        value = t.value if isinstance(t.value, dict) else {}
        action_id = value.get("action_id")
        executed = self._fabric([t.executes] if t.executes else [])
        row = (
            self.conn.execute(
                "SELECT action_id, kind FROM action_outbox WHERE action_id = %s",
                (action_id,),
            ).fetchone()
            if isinstance(action_id, str)
            else None
        )
        action: str | None = None
        if isinstance(action_id, str):
            kind = row["kind"] if row else value.get("action")
            action = self._node(
                "action",
                action_id,
                ref=action_id,
                label=str(kind or ""),
                at=None,
            )
        for thread in executed:
            node = self._thread(thread)
            if action is not None:
                self._edge(node, action, "dispatched")
        if action is not None:
            self._edge(action, self._thread(t), "executed")

    def _references(self, t: Thread) -> None:
        """``retracts`` edges between this Thread and the ones it retracts,
        amends or corrects, or that retract, amend or correct it."""
        named = [
            ref
            for ref in (
                t.retracts,
                t.amends,
                t.correction.target if t.correction else None,
            )
            if ref
        ]
        here = self._thread(t)
        for other in self._fabric(named):
            self._edge(here, self._thread(other), "retracts")
        for other in self.mentions:
            if t.thread_id in (
                other.retracts,
                other.amends,
                other.correction.target if other.correction else None,
            ):
                self._edge(self._thread(other), here, "retracts")

    # ---- graph -------------------------------------------------------------------------

    def _node(
        self,
        kind: str,
        key: str,
        *,
        ref: str,
        label: str,
        at: datetime | None,
        **fields: Any,
    ) -> str:
        node_id = f"{kind}:{key}"
        if node_id not in self.nodes:
            self.nodes[node_id] = LineageNode.model_validate(
                {
                    "id": node_id,
                    "kind": kind,
                    "ref": ref,
                    "label": label,
                    "at": self.view._at(at),
                    **fields,
                }
            )
        return node_id

    def _edge(self, source: str, target: str, kind: EdgeKind) -> None:
        self.edges.setdefault(
            (source, target, kind),
            LineageEdge(from_id=source, to_id=target, kind=kind),
        )
