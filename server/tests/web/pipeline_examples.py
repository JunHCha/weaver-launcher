"""Synthetic dashboard responses built from ``weaver.web.pipeline_models``.

One small invented world: a dozen sources at different stages, one review
that went through an edit with feedback (two revisions) before approval, a
summary batch, a source imported from the old SQLite state, and Threads that
did not come from an approval. Every name, title and text is neutral
placeholder content. Counts in the summary are derived from the same sources
so the examples agree with each other.
"""

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from weaver.events import topics
from weaver.jobs.queue import JobHoldReason, JobState
from weaver.llm.prompts import REGISTRY, SLOT
from weaver.schema import Thread
from weaver.tracking.stages import STAGES, Stage, StageState
from weaver.web.pipeline_models import (
    PROMPT_SLOTS,
    STAGE_TABLE,
    BatchRef,
    Channel,
    ContentRevision,
    ContentVerdict,
    CurrentStage,
    GateStatus,
    HoldCounts,
    JobRef,
    JobRow,
    JobsSummary,
    Lineage,
    LineageConfidence,
    LineageEdge,
    LineageNode,
    LlmCallRow,
    PipelineFlows,
    PipelineSummary,
    PromptDetail,
    PromptList,
    PromptRow,
    PromptStats,
    PromptVersionRow,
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

ZONE = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 12, 1, 15, 0, tzinfo=ZONE)


def at(day: int, hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, second, tzinfo=ZONE)


def sid(n: int) -> str:
    return f"src_01JF{n:022d}"


def tid(n: int) -> str:
    return f"thr_{n:064x}"


def pkg(n: int) -> str:
    return f"pkg_{n:032x}"


def op(n: int) -> str:
    return f"op_{n:032x}"


def act(n: int) -> str:
    return f"act_{n:032x}"


def version(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


# --- sources ----------------------------------------------------------------------


@dataclass
class Source:
    n: int
    channel: Channel
    captured_at: datetime
    title: str | None
    #: stage -> attempts (oldest first)
    stages: dict[Stage, list[StageAttempt]]
    package_id: str | None = None
    threads: int = 0
    llm_calls: int = 0
    batched: bool = False
    imported: bool = False
    jobs: list[JobRow] = field(default_factory=list)

    @property
    def source_id(self) -> str:
        return sid(self.n)


def attempt(
    state: StageState,
    started: datetime | None,
    finished: datetime | None = None,
    *,
    n: int = 1,
    job: int | None = None,
    code: str | None = None,
) -> StageAttempt:
    duration = (
        int((finished - started).total_seconds() * 1000)
        if started is not None and finished is not None
        else None
    )
    return StageAttempt(
        attempt=n,
        state=state,
        started_at=started,
        finished_at=finished,
        duration_ms=duration,
        error_code=code,
        job_id=job,
    )


def collected(t: datetime) -> list[StageAttempt]:
    return [attempt("done", t, t + timedelta(seconds=1))]


def job(
    id: int,
    kind: str,
    state: JobState,
    created: datetime,
    *,
    finished: datetime | None = None,
    hold: JobHoldReason | None = None,
    attempts: int = 1,
    error: str | None = None,
) -> JobRow:
    return JobRow(
        id=id,
        kind=kind,
        state=state,
        hold_reason=hold,
        attempts=attempts,
        error_type=error,
        lane="llm" if kind.startswith(("source.", "review.")) else "wiki",
        max_attempts=5,
        run_after=created,
        created_at=created,
        finished_at=finished,
    )


S1 = 1  # the reviewed-twice, approved source

SOURCES: list[Source] = [
    Source(
        1,
        "call",
        at(28, 9),
        "분기 예산 검토 회의",
        {
            "collect": collected(at(28, 9)),
            "interpret": [attempt("done", at(28, 9, 0, 5), at(28, 9, 1, 35), job=101)],
            "summarize": [attempt("done", at(28, 9, 1, 40), at(28, 9, 2, 50), job=102)],
            "review": [
                attempt("done", at(28, 9, 2, 50), at(28, 10, 15)),
                attempt("done", at(28, 10, 16, 30), at(28, 11, 5), n=2),
            ],
            "approve": [
                attempt("done", at(28, 10, 15, 1), at(28, 10, 16, 30), job=103),
                attempt("done", at(28, 11, 5, 1), at(28, 11, 6, 10), n=2, job=104),
            ],
            "fabric": [attempt("done", at(28, 11, 6, 10), at(28, 11, 6, 10), job=104)],
            "wiki": [attempt("done", at(28, 11, 7), at(28, 11, 8, 20), job=105)],
        },
        package_id=pkg(1),
        threads=3,
        llm_calls=4,
        jobs=[
            job(
                101,
                "source.interpret",
                "succeeded",
                at(28, 9),
                finished=at(28, 9, 1, 35),
            ),
            job(
                102,
                "source.summarize",
                "succeeded",
                at(28, 9, 1, 35),
                finished=at(28, 9, 2, 50),
            ),
            job(
                103,
                "review.apply",
                "succeeded",
                at(28, 10, 15),
                finished=at(28, 10, 16, 30),
            ),
            job(
                104,
                "review.apply",
                "succeeded",
                at(28, 11, 5),
                finished=at(28, 11, 6, 10),
            ),
            job(
                105,
                "wiki.compile",
                "succeeded",
                at(28, 11, 6, 10),
                finished=at(28, 11, 8, 20),
            ),
        ],
    ),
    Source(
        2,
        "voice_memo",
        at(30, 14, 40),
        "자재 납품 일정 확인",
        {
            "collect": collected(at(30, 14, 40)),
            "interpret": [attempt("running", at(30, 14, 41), job=121)],
        },
    ),
    Source(
        3,
        "share_text",
        at(30, 14, 50),
        None,
        {
            "collect": collected(at(30, 14, 50)),
            "interpret": [attempt("waiting", None)],
        },
    ),
    Source(
        4,
        "webex",
        at(30, 11, 20),
        "주간 운영 점검",
        {
            "collect": collected(at(30, 11, 20)),
            "interpret": [attempt("done", at(30, 11, 21), at(30, 11, 22), job=131)],
            "summarize": [
                attempt(
                    "failed",
                    at(30, 11, 22, 5),
                    at(30, 11, 32, 5),
                    job=132,
                    code="timeout",
                ),
                attempt("waiting", None, n=2, job=132),
            ],
        },
        llm_calls=2,
        jobs=[
            job(
                131,
                "source.interpret",
                "succeeded",
                at(30, 11, 20),
                finished=at(30, 11, 22),
            ),
            job(
                132,
                "source.summarize",
                "queued",
                at(30, 11, 22),
                attempts=1,
                error="LlmTimeout",
            ),
        ],
    ),
    Source(
        5,
        "kakao",
        at(29, 16, 5),
        "신규 협력사 견적 비교",
        {
            "collect": collected(at(29, 16, 5)),
            "interpret": [attempt("done", at(29, 16, 6), at(29, 16, 6, 40), job=141)],
            "summarize": [
                attempt(
                    "failed",
                    at(29, 16, 7),
                    at(29, 16, 8),
                    job=142,
                    code="schema_mismatch",
                ),
                attempt(
                    "failed",
                    at(29, 16, 13),
                    at(29, 16, 14),
                    n=2,
                    job=142,
                    code="schema_mismatch",
                ),
            ],
        },
        llm_calls=3,
        jobs=[
            job(
                141,
                "source.interpret",
                "succeeded",
                at(29, 16, 5),
                finished=at(29, 16, 6, 40),
            ),
            job(
                142,
                "source.summarize",
                "failed",
                at(29, 16, 6, 40),
                finished=at(29, 16, 14),
                attempts=2,
                error="SchemaMismatch",
            ),
        ],
    ),
    Source(
        6,
        "call",
        at(30, 10, 0),
        "사내 교육 일정 공유",
        {
            "collect": collected(at(30, 10)),
            "interpret": [attempt("done", at(30, 10, 0, 5), at(30, 10, 1), job=151)],
            "summarize": [attempt("done", at(30, 10, 1, 5), at(30, 10, 2), job=152)],
            "review": [attempt("waiting", None)],
        },
        package_id=pkg(6),
        llm_calls=2,
    ),
    Source(
        7,
        "webex",
        at(30, 8, 30),
        "장비 점검 결과 공유",
        {
            "collect": collected(at(30, 8, 30)),
            "interpret": [attempt("done", at(30, 8, 31), at(30, 8, 31, 30), job=161)],
            "summarize": [attempt("done", at(30, 8, 33), at(30, 8, 35))],
            "review": [attempt("done", at(30, 8, 35), at(30, 9, 40))],
            "approve": [attempt("running", at(30, 9, 40, 2), job=165)],
        },
        package_id=pkg(7),
        llm_calls=1,
        batched=True,
    ),
    Source(
        8,
        "webex",
        at(30, 8, 32),
        "보안 교육 안내",
        {
            "collect": collected(at(30, 8, 32)),
            "interpret": [
                attempt("done", at(30, 8, 32, 5), at(30, 8, 32, 50), job=162)
            ],
            "summarize": [attempt("done", at(30, 8, 33), at(30, 8, 35), job=163)],
            "review": [attempt("done", at(30, 8, 35), at(30, 9, 45))],
            "approve": [
                attempt("held", at(30, 9, 45, 2), job=166, code="policy_blocked")
            ],
        },
        package_id=pkg(8),
        llm_calls=2,
    ),
    Source(
        9,
        "call",
        at(12, 15, 0),
        "지난달 운영 회의",
        {
            "summarize": [attempt("done", None, at(12, 15, 20))],
            "review": [attempt("done", None, at(12, 18, 0))],
            "approve": [attempt("done", None, at(12, 18, 0))],
            "fabric": [attempt("done", None, at(12, 18, 0))],
        },
        package_id=pkg(9),
        threads=2,
        imported=True,
    ),
    Source(
        10,
        "voice_memo",
        at(30, 13, 10),
        None,
        {
            "collect": collected(at(30, 13, 10)),
            "interpret": [
                attempt("held", at(30, 13, 10, 5), job=171, code="policy_blocked")
            ],
        },
    ),
    Source(
        11,
        "share_text",
        at(29, 11, 0),
        "협력사 계약 갱신",
        {
            "collect": collected(at(29, 11)),
            "interpret": [attempt("done", at(29, 11, 0, 5), at(29, 11, 1), job=181)],
            "summarize": [attempt("done", at(29, 11, 1, 5), at(29, 11, 2), job=182)],
            "review": [attempt("done", at(29, 11, 2), at(29, 13, 0))],
            "approve": [
                attempt(
                    "failed",
                    at(29, 13, 0, 2),
                    at(29, 13, 30),
                    job=185,
                    code="apply_stopped",
                )
            ],
        },
        package_id=pkg(11),
        llm_calls=4,
    ),
    Source(
        12,
        "kakao",
        at(30, 12, 0),
        "월말 정산 확인",
        {
            "collect": collected(at(30, 12)),
            "interpret": [attempt("done", at(30, 12, 0, 5), at(30, 12, 1), job=191)],
            "summarize": [attempt("done", at(30, 12, 1, 5), at(30, 12, 2), job=192)],
            "review": [attempt("done", at(30, 12, 2), at(30, 14, 55))],
            "approve": [attempt("waiting", None, job=195)],
        },
        package_id=pkg(12),
        llm_calls=2,
    ),
    Source(
        13,
        "share_text",
        at(29, 10, 30),
        "외부 행사 참가 문의",
        {
            "collect": collected(at(29, 10, 30)),
            "interpret": [attempt("done", at(29, 10, 30, 5), at(29, 10, 31), job=301)],
            "summarize": [attempt("done", at(29, 10, 31, 5), at(29, 11, 1), job=302)],
            "review": [attempt("done", at(29, 11, 1), at(29, 12, 10))],
        },
        package_id=pkg(13),
        threads=1,
        llm_calls=2,
    ),
]
BY_N = {s.n: s for s in SOURCES}


def _moment(a: StageAttempt, source: Source) -> datetime:
    return a.finished_at or a.started_at or source.captured_at


def current(source: Source) -> CurrentStage | None:
    for stage in reversed(STAGES):
        attempts = source.stages.get(stage)
        if attempts:
            last = attempts[-1]
            since = _moment(last, source)
            if last.state == "waiting":
                # Waiting since the last thing that happened to the source.
                since = max(
                    _moment(a, source)
                    for runs in source.stages.values()
                    for a in runs
                    if a.state != "waiting"
                )
            return CurrentStage(stage=stage, state=last.state, since=since)
    return None


def stage_states(source: Source) -> StageStates:
    return StageStates(
        **{
            stage: (source.stages[stage][-1].state if stage in source.stages else None)
            for stage in STAGES
        }
    )


def row(source: Source) -> SourceRow:
    now = current(source)
    attempts = source.stages[now.stage] if now else []
    last = attempts[-1] if attempts else None
    return SourceRow(
        source_id=source.source_id,
        channel=source.channel,
        captured_at=source.captured_at,
        title=source.title,
        current=now,
        stages=stage_states(source),
        attempts=len(attempts),
        error_code=last.error_code
        if last and last.state in ("failed", "held")
        else None,
        package_id=source.package_id,
        thread_count=source.threads,
        llm_calls=source.llm_calls,
        batched=source.batched,
    )


def newest_first() -> list[Source]:
    """The list order: collected order (``archive_source.row_id``) reversed."""
    return sorted(SOURCES, key=lambda s: s.captured_at, reverse=True)


def sources_page() -> SourcePage:
    ordered = newest_first()
    return SourcePage(
        items=[row(s) for s in ordered[:10]],
        next_cursor="cur_0001",
        total=len(ordered),
    )


def sources_last_page() -> SourcePage:
    ordered = newest_first()
    return SourcePage(
        items=[row(s) for s in ordered[10:]], next_cursor=None, total=len(ordered)
    )


def sources_blocked() -> SourcePage:
    """``?state=failed&state=held``: stopped sources in any stage."""
    matching = [
        s
        for s in newest_first()
        if (now := current(s)) is not None and now.state in ("failed", "held")
    ]
    return SourcePage(
        items=[row(s) for s in matching], next_cursor=None, total=len(matching)
    )


# --- threads ------------------------------------------------------------------------

TAGS = ["운영", "예산"]


def thread(n: int, seq: int, kind: str, source: int, **fields: Any) -> Thread:
    base: dict[str, Any] = {
        "thread_id": tid(n),
        "seq": seq,
        "kind": kind,
        "content": None,
        "occurred_at": at(28, 9, 30),
        "recorded_at": at(28, 11, 6, 10),
        "tags": TAGS,
        "field": None,
        "value": None,
        "source_id": sid(source),
        "actor": "ai_approved",
        "direction": None,
        "resolves": None,
        "retracts": None,
        "correction": None,
    }
    base.update(fields)
    return Thread.model_validate(base)


T_REQUEST = thread(
    1,
    41,
    "요청",
    S1,
    content="분기 예산안 초안을 금요일까지 정리해 공유한다.",
    direction="받음",
    field="deadline",
    value="2026-12-04",
)
T_DECISION = thread(2, 42, "결정", S1, content="교육비 항목은 다음 분기로 넘긴다.")
T_SCHEDULE = thread(
    3,
    43,
    "일정",
    S1,
    content="예산 검토 후속 회의",
    field="schedule",
    value={
        "start": "2026-12-08T14:00:00+09:00",
        "end": "2026-12-08T15:00:00+09:00",
        "timezone": "Asia/Seoul",
        "title": "예산 검토 후속 회의",
    },
)
T_EXECUTION = thread(
    4,
    44,
    "실행",
    S1,
    content="캘린더에 등록함",
    tags=[],
    actor="system",
    recorded_at=at(28, 11, 9),
    value={
        "action_id": act(1),
        "action": "calendar.register",
        "outcome": "completed",
        "external_id": "evt_0001",
        "error": None,
    },
    executes=act(1),
)
T_IMPORTED = thread(
    5,
    12,
    "결정",
    9,
    content="점검 주기를 월 1회로 정한다.",
    occurred_at=at(12, 15, 10),
    recorded_at=at(12, 18, 0),
)
T_HUMAN = thread(
    6,
    45,
    "결정",
    S1,
    content="예산안 마감일을 하루 늦춘다.",
    actor="human",
    field="deadline",
    value="2026-12-05",
    amends=tid(1),
    recorded_at=at(29, 9, 0),
)
T_REJECTED = thread(
    7,
    46,
    "거절",
    13,
    tags=["협력사"],
    actor="human",
    occurred_at=at(29, 11, 0),
    recorded_at=at(29, 12, 10),
)


#: The Wiki compiler's bookmark: Threads up to this seq are compiled.
WIKI_BOOKMARK = 44
#: Every Fabric Thread of this world (the summary's rail count).
THREADS_TOTAL = 46


def ref(t: Thread) -> ThreadRef:
    return ThreadRef(
        thread_id=t.thread_id,
        seq=t.seq,
        kind=t.kind,
        source_id=t.source_id,
        recorded_at=t.recorded_at,
        wiki_compiled=t.seq <= WIKI_BOOKMARK,
    )


# --- summary ------------------------------------------------------------------------


def stage_summaries() -> list[StageSummary]:
    result = []
    for info in STAGE_TABLE:
        counts = dict.fromkeys(("waiting", "running", "done", "failed", "held"), 0)
        waiting: list[datetime] = []
        for source in SOURCES:
            attempts = source.stages.get(info.key)
            if not attempts:
                continue
            counts[attempts[-1].state] += 1
            if attempts[-1].state == "waiting":
                now = current(source)
                assert now is not None
                waiting.append(now.since)
        result.append(
            StageSummary(
                **info.model_dump(),
                counts=StageCounts(**counts),
                oldest_waiting_at=min(waiting, default=None),
            )
        )
    return result


def summary(*, gate_closed: bool = False) -> PipelineSummary:
    counts = dict.fromkeys(("received", "applying", "held", "stopped", "applied"), 0)
    for verdict in all_verdicts():
        counts[verdict.state] += 1
    gate = (
        GateStatus(
            state="closed",
            reason_code="rate_limited",
            resume_at=NOW + timedelta(minutes=5),
            updated_at=NOW - timedelta(minutes=1),
        )
        if gate_closed
        else GateStatus(
            state="open", reason_code=None, resume_at=None, updated_at=at(30, 11, 40)
        )
    )
    # Gate closed: the queued LLM jobs were claimed and held for the gate.
    held = HoldCounts(gate=2 if gate_closed else 0, policy=2, manual=0, exhaust=0)
    return PipelineSummary(
        generated_at=NOW,
        threads_total=THREADS_TOTAL,
        gate=gate,
        worker=WorkerStatus(
            state="running",
            last_seen_at=NOW - timedelta(seconds=4),
            running_jobs=2,
        ),
        stages=stage_summaries(),
        flows=PipelineFlows(reviews_open=1, verdicts=VerdictCounts(**counts)),
        jobs=JobsSummary(
            queued=0 if gate_closed else 2,
            running=2,
            held=held.gate + held.policy + held.manual + held.exhaust,
            failed_24h=1,
            held_by_reason=held,
        ),
        recent_threads=[
            ref(t) for t in (T_REJECTED, T_HUMAN, T_EXECUTION, T_SCHEDULE, T_DECISION)
        ],
    )


# --- traces ----------------------------------------------------------------------


def info(source: Source) -> SourceInfo:
    return SourceInfo(
        source_id=source.source_id,
        channel=source.channel,
        captured_at=source.captured_at,
        title=source.title,
        imported=source.imported,
    )


def stage_traces(source: Source) -> list[StageTrace]:
    return [
        StageTrace(
            key=s.key,
            group=s.group,
            label=s.label,
            state=source.stages[s.key][-1].state if s.key in source.stages else None,
            attempts=source.stages.get(s.key, []),
        )
        for s in STAGE_TABLE
    ]


def call(
    id: int,
    stage: Stage,
    prompt_id: str,
    started: datetime,
    *,
    source: int,
    job: int | None,
    current: bool = True,
    outcome: str = "succeeded",
    seconds: int = 60,
    tokens: tuple[int, int] = (3200, 640),
    backend: str = "codex_cli",
) -> LlmCallRow:
    spec = next(p for p in REGISTRY if p.prompt_id == prompt_id)
    return LlmCallRow(
        id=id,
        job_id=job,
        source_id=sid(source),
        stage=stage,
        purpose=spec.purpose,
        backend=backend,
        model="gpt-5-codex" if backend == "codex_cli" else "claude-sonnet",
        prompt_id=prompt_id,
        prompt_version=version(prompt_id + (" v2" if current else " v1")),
        prompt_current=current,
        input_tokens=tokens[0] if outcome == "succeeded" else None,
        output_tokens=tokens[1] if outcome == "succeeded" else None,
        duration_ms=seconds * 1000,
        outcome=outcome,
        started_at=started,
    )


def verdict_ref(
    action: str,
    state: VerdictState,
    received: datetime,
    applied: datetime | None,
    operation: int,
    *,
    edited: bool = False,
    feedback: bool = False,
    answers: int = 0,
) -> VerdictRef:
    return VerdictRef.model_validate(
        {
            "action": action,
            "state": state,
            "received_at": received,
            "applied_at": applied,
            "operation_id": op(operation),
            "edited": edited,
            "has_feedback": feedback,
            "answer_count": answers,
        }
    )


S1_CALLS = [
    call(
        201,
        "interpret",
        "spinner.revise",
        at(28, 9, 0, 6),
        source=S1,
        job=101,
        seconds=88,
    ),
    call(
        202,
        "summarize",
        "loom.summary.call",
        at(28, 9, 1, 41),
        source=S1,
        job=102,
        current=False,
        seconds=68,
    ),
    call(
        203,
        "approve",
        "loom.approve.edit",
        at(28, 10, 15, 2),
        source=S1,
        job=103,
        seconds=86,
        backend="claude_cli",
    ),
    call(
        204,
        "approve",
        "loom.approve",
        at(28, 11, 5, 2),
        source=S1,
        job=104,
        seconds=66,
        backend="claude_cli",
    ),
]
WIKI_PAGE = WikiPageRef(path="Areas/운영/예산.md", title="예산")


def trace_reviewed() -> SourceTrace:
    source = BY_N[S1]
    return SourceTrace(
        source=info(source),
        stages=stage_traces(source),
        jobs=source.jobs,
        llm_calls=S1_CALLS,
        batch=None,
        review=ReviewTrace(
            package_id=pkg(1),
            open=False,
            revisions=[
                ReviewRevision(
                    revision=1,
                    created_at=at(28, 9, 2, 50),
                    verdict=verdict_ref(
                        "edit",
                        "applied",
                        at(28, 10, 15),
                        at(28, 10, 16, 30),
                        1,
                        edited=True,
                        feedback=True,
                        answers=1,
                    ),
                ),
                ReviewRevision(
                    revision=2,
                    created_at=at(28, 10, 16, 30),
                    verdict=verdict_ref(
                        "approve", "applied", at(28, 11, 5), at(28, 11, 6, 10), 2
                    ),
                ),
            ],
        ),
        threads=[ref(t) for t in (T_REQUEST, T_DECISION, T_SCHEDULE)],
        pages=[WIKI_PAGE],
    )


def trace_retrying() -> SourceTrace:
    source = BY_N[4]
    return SourceTrace(
        source=info(source),
        stages=stage_traces(source),
        jobs=source.jobs,
        llm_calls=[
            call(211, "interpret", "spinner.revise", at(30, 11, 21), source=4, job=131),
            call(
                212,
                "summarize",
                "loom.summary",
                at(30, 11, 22, 5),
                source=4,
                job=132,
                outcome="timeout",
                seconds=600,
            ),
        ],
        batch=None,
        review=None,
        threads=[],
        pages=[],
    )


def trace_batched() -> SourceTrace:
    source = BY_N[7]
    return SourceTrace(
        source=info(source),
        stages=stage_traces(source),
        jobs=[
            job(
                161,
                "source.interpret",
                "succeeded",
                at(30, 8, 30),
                finished=at(30, 8, 31, 30),
            ),
            job(165, "review.apply", "running", at(30, 9, 40)),
        ],
        llm_calls=[
            call(221, "interpret", "spinner.revise", at(30, 8, 31), source=7, job=161),
        ],
        batch=BatchRef(
            lead_source_id=sid(8), member_source_ids=[sid(7), sid(8)], llm_call_id=223
        ),
        review=ReviewTrace(
            package_id=pkg(7),
            open=False,
            revisions=[
                ReviewRevision(
                    revision=1,
                    created_at=at(30, 8, 35),
                    verdict=verdict_ref("approve", "applying", at(30, 9, 40), None, 7),
                )
            ],
        ),
        threads=[],
        pages=[],
    )


def trace_imported() -> SourceTrace:
    source = BY_N[9]
    return SourceTrace(
        source=info(source),
        stages=stage_traces(source),
        jobs=[],
        llm_calls=[],
        batch=None,
        review=ReviewTrace(
            package_id=pkg(9),
            open=False,
            revisions=[
                ReviewRevision(
                    revision=1,
                    # Imported: no job, no phone operation, so no times.
                    created_at=None,
                    verdict=VerdictRef(
                        action="approve",
                        state="applied",
                        received_at=None,
                        applied_at=None,
                        operation_id=None,
                        edited=False,
                        has_feedback=False,
                        answer_count=0,
                    ),
                )
            ],
        ),
        threads=[ref(T_IMPORTED)],
        pages=[WikiPageRef(path="Areas/운영/점검.md", title="점검")],
    )


def content_reviewed() -> SourceContent:
    return SourceContent(
        source_id=sid(S1),
        source_text=(
            "화자 1: 이번 분기 예산안을 금요일까지 정리해 주세요.\n"
            "화자 2: 네, 교육비 항목은 다음 분기로 넘기겠습니다.\n"
            "화자 1: 후속 회의는 다음 주 화요일 오후 2시에 하죠."
        ),
        script=(
            "[00:00] 화자 1: 분기 예산안 정리 요청(금요일까지)\n"
            "[00:20] 화자 2: 교육비 항목 이월\n"
            "[00:45] 화자 1: 후속 회의 12월 8일 14시"
        ),
        revisions=[
            ContentRevision(
                revision=1,
                draft_body="- 예산안 정리 요청(금요일)\n- 교육비 이월\n- 후속 회의 일정 미정",
                verdict=ContentVerdict(
                    action="edit",
                    edited_body="- 예산안 정리 요청(금요일)\n- 교육비 이월\n- 후속 회의 12월 8일 14시",
                    answers=["다음 주 화요일"],
                    feedback="후속 회의 시각을 함께 적어 주세요.",
                ),
            ),
            ContentRevision(
                revision=2,
                draft_body="- 예산안 정리 요청(금요일)\n- 교육비 이월\n- 후속 회의 12월 8일 14시~15시",
                verdict=ContentVerdict(
                    action="approve", edited_body=None, answers=[], feedback=None
                ),
            ),
        ],
        approved_body="- 예산안 정리 요청(금요일)\n- 교육비 이월\n- 후속 회의 12월 8일 14시~15시",
    )


# --- prompts --------------------------------------------------------------------------

STAGE_OF = {p: s.key for s in STAGE_TABLE for p in s.prompts}


def prompt_row(prompt_id: str) -> PromptRow:
    spec = next(p for p in REGISTRY if p.prompt_id == prompt_id)
    history = prompt_id in ("loom.summary", "loom.summary.call", "loom.approve")
    current = version(prompt_id + (" v2" if history else " v1"))
    versions = [
        PromptVersionRow(
            version=current, first_seen_at=at(20, 9), current=True, calls=12
        )
    ]
    if history:
        versions.append(
            PromptVersionRow(
                version=version(prompt_id + " v1"),
                first_seen_at=at(2, 9),
                current=False,
                calls=57,
            )
        )
    used = STAGE_OF[prompt_id] in (
        "interpret",
        "summarize",
        "approve",
    ) and not prompt_id.startswith("loom.summary_batch")
    return PromptRow(
        prompt_id=prompt_id,
        purpose=spec.purpose,
        stage=STAGE_OF[prompt_id],
        path=spec.path,
        symbol=spec.symbol,
        inputs=list(spec.inputs),
        current_version=current,
        versions=versions,
        stats=PromptStats(
            window_days=7,
            calls=12 if used else 0,
            failures=1 if prompt_id == "loom.summary" else 0,
            avg_duration_ms=71000 if used else None,
            input_tokens=38400 if used else 0,
            output_tokens=7680 if used else 0,
            last_called_at=at(30, 12, 1, 5) if used else None,
        ),
    )


def prompts() -> PromptList:
    return PromptList(items=[prompt_row(p.prompt_id) for p in REGISTRY])


def prompt_detail() -> PromptDetail:
    """A synthetic stand-in for ``loom.approve``'s template, one slot in it."""
    code_template = (
        "승인된 요약에서 Thread를 추출합니다.\n"
        f"사전 규칙:\n{SLOT}\n"
        '출력 예: {{"threads": []}}\n'
        "할 일, 결정, 일정을 나눠 적습니다."
    )
    return PromptDetail(
        **prompt_row("loom.approve").model_dump(),
        template=render_template("loom.approve", code_template),
        slots=list(PROMPT_SLOTS["loom.approve"]),
        recent_calls=[S1_CALLS[3]],
    )


# --- lineage ------------------------------------------------------------------------


def node(
    kind: str, ref: str, label: str, at: datetime | None, **extra: Any
) -> LineageNode:
    suffix = ""
    if kind in ("package_revision", "verdict"):
        suffix = f":{extra['revision']}"
        # pkg(n) is the package of sid(n).
        extra.setdefault("source_id", sid(int(ref.removeprefix("pkg_"), 16)))
    return LineageNode.model_validate(
        {
            "id": f"{kind}:{ref}{suffix}",
            "kind": kind,
            "ref": ref,
            "label": label,
            "at": at,
            **extra,
        }
    )


def edge(a: LineageNode, b: LineageNode, kind: str) -> LineageEdge:
    return LineageEdge.model_validate({"from_id": a.id, "to_id": b.id, "kind": kind})


def thread_node(t: Thread) -> LineageNode:
    return node(
        "thread", t.thread_id, t.kind, t.recorded_at, thread_kind=t.kind, seq=t.seq
    )


def call_node(c: LlmCallRow) -> LineageNode:
    assert c.prompt_id is not None
    return node(
        "llm_call",
        str(c.id),
        c.prompt_id,
        c.started_at,
        prompt_id=c.prompt_id,
        outcome=c.outcome,
    )


def lineage_reviewed() -> ThreadDetail:
    source = node("source", sid(S1), "분기 예산 검토 회의", at(28, 9))
    script = node("script", sid(S1), "Script", at(28, 9, 1, 35))
    summary_call = call_node(S1_CALLS[1])
    rev1 = node("package_revision", pkg(1), "revision 1", at(28, 9, 2, 50), revision=1)
    verdict1 = node(
        "verdict",
        pkg(1),
        "편집",
        at(28, 10, 15),
        revision=1,
        action="edit",
        state="applied",
    )
    edit_call = call_node(S1_CALLS[2])
    rev2 = node(
        "package_revision", pkg(1), "revision 2", at(28, 10, 16, 30), revision=2
    )
    verdict2 = node(
        "verdict",
        pkg(1),
        "승인",
        at(28, 11, 5),
        revision=2,
        action="approve",
        state="applied",
    )
    extract = call_node(S1_CALLS[3])
    siblings = [thread_node(t) for t in (T_REQUEST, T_DECISION, T_SCHEDULE)]
    page = node("wiki_page", WIKI_PAGE.path, WIKI_PAGE.title, at(28, 11, 8, 20))
    action = node("action", act(1), "calendar.register", at(28, 11, 6, 10))
    execution = thread_node(T_EXECUTION)
    edges = [
        edge(source, script, "interpreted"),
        edge(script, summary_call, "summarized"),
        edge(summary_call, rev1, "summarized"),
        edge(rev1, verdict1, "decided"),
        edge(verdict1, edit_call, "extracted"),
        edge(edit_call, rev2, "revised"),
        edge(rev2, verdict2, "decided"),
        edge(verdict2, extract, "extracted"),
        *(edge(extract, t, "recorded") for t in siblings),
        *(edge(t, page, "compiled") for t in siblings),
        edge(siblings[2], action, "dispatched"),
        edge(action, execution, "executed"),
    ]
    return ThreadDetail(
        thread=T_SCHEDULE,
        origin="approval",
        lineage=Lineage(
            nodes=[
                source,
                script,
                summary_call,
                rev1,
                verdict1,
                edit_call,
                rev2,
                verdict2,
                extract,
                *siblings,
                page,
                action,
                execution,
            ],
            edges=edges,
        ),
        confidence=LineageConfidence(review="exact", llm_call="exact"),
    )


def lineage_imported() -> ThreadDetail:
    source = node("source", sid(9), "지난달 운영 회의", at(12, 15))
    rev = node("package_revision", pkg(9), "revision 1", None, revision=1)
    verdict = node(
        "verdict",
        pkg(9),
        "승인",
        None,
        revision=1,
        action="approve",
        state="applied",
    )
    subject = thread_node(T_IMPORTED)
    page = node("wiki_page", "Areas/운영/점검.md", "점검", None)
    return ThreadDetail(
        thread=T_IMPORTED,
        origin="approval",
        lineage=Lineage(
            nodes=[source, rev, verdict, subject, page],
            edges=[
                edge(source, rev, "summarized"),
                edge(rev, verdict, "decided"),
                edge(verdict, subject, "recorded"),
                edge(subject, page, "compiled"),
            ],
        ),
        confidence=LineageConfidence(review="exact", llm_call="none"),
    )


def lineage_human_edit() -> ThreadDetail:
    subject = thread_node(T_HUMAN)
    amended = thread_node(T_REQUEST)
    return ThreadDetail(
        thread=T_HUMAN,
        origin="human_edit",
        lineage=Lineage(
            nodes=[amended, subject],
            edges=[edge(subject, amended, "retracts")],
        ),
        confidence=LineageConfidence(review=None, llm_call=None),
    )


def lineage_execution() -> ThreadDetail:
    origin = thread_node(T_SCHEDULE)
    action = node("action", act(1), "calendar.register", at(28, 11, 6, 10))
    subject = thread_node(T_EXECUTION)
    return ThreadDetail(
        thread=T_EXECUTION,
        origin="execution",
        lineage=Lineage(
            nodes=[origin, action, subject],
            edges=[
                edge(origin, action, "dispatched"),
                edge(action, subject, "executed"),
            ],
        ),
        confidence=LineageConfidence(review=None, llm_call=None),
    )


def lineage_rejection() -> ThreadDetail:
    source = node("source", sid(13), "외부 행사 참가 문의", at(29, 10, 30))
    rev = node("package_revision", pkg(13), "revision 1", at(29, 11, 1), revision=1)
    verdict = node(
        "verdict",
        pkg(13),
        "거절",
        None,  # rejected on the web: no mobile_operation row
        revision=1,
        action="reject",
        state="applied",
    )
    subject = thread_node(T_REJECTED)
    return ThreadDetail(
        thread=T_REJECTED,
        origin="rejection",
        lineage=Lineage(
            nodes=[source, rev, verdict, subject],
            edges=[
                edge(source, rev, "summarized"),
                edge(rev, verdict, "decided"),
                edge(verdict, subject, "recorded"),
            ],
        ),
        confidence=LineageConfidence(review="exact", llm_call="none"),
    )


# --- verdicts ---------------------------------------------------------------------


def verdict_row(
    n: int,
    package: int,
    revision: int,
    action: str,
    state: VerdictState,
    received: datetime | None,
    *,
    applied: datetime | None = None,
    job_ref: JobRef | None = None,
    hold: JobHoldReason | None = None,
    threads: int = 0,
    operation: int | None = None,
    web: bool = False,
) -> VerdictRow:
    return VerdictRow.model_validate(
        {
            "package_id": pkg(package),
            "revision": revision,
            "source_id": sid(n),
            "title": BY_N[n].title,
            "action": action,
            "state": state,
            "hold_reason": hold,
            "received_at": received,
            "applied_at": applied,
            "operation_id": None
            if web
            else op(operation if operation is not None else n),
            "job": job_ref,
            "thread_count": threads,
        }
    )


def jref(
    id: int,
    state: JobState,
    *,
    attempts: int = 1,
    hold: JobHoldReason | None = None,
    error: str | None = None,
) -> JobRef:
    return JobRef(
        id=id,
        kind="review.apply",
        state=state,
        hold_reason=hold,
        attempts=attempts,
        error_type=error,
    )


def all_verdicts() -> list[VerdictRow]:
    """Every verdict, newest first; the first page shows all but the last."""
    return [
        verdict_row(
            12,
            12,
            1,
            "approve",
            "received",
            at(30, 14, 55),
            job_ref=jref(195, "queued"),
        ),
        verdict_row(
            8,
            8,
            1,
            "edit",
            "held",
            at(30, 9, 45),
            job_ref=jref(166, "held", hold="policy", error="PolicyBlocked"),
            hold="policy",
        ),
        verdict_row(
            7,
            7,
            1,
            "approve",
            "applying",
            at(30, 9, 40),
            job_ref=jref(165, "running"),
        ),
        verdict_row(
            11,
            11,
            1,
            "approve",
            "stopped",
            at(29, 13, 0),
            job_ref=jref(185, "failed", attempts=5, error="SchemaMismatch"),
        ),
        # Rejected on the web: no mobile_operation, so no times.
        verdict_row(13, 13, 1, "reject", "applied", None, threads=1, web=True),
        verdict_row(
            1,
            1,
            2,
            "approve",
            "applied",
            at(28, 11, 5),
            applied=at(28, 11, 6, 10),
            job_ref=jref(104, "succeeded"),
            threads=3,
            operation=2,
        ),
        verdict_row(
            1,
            1,
            1,
            "edit",
            "applied",
            at(28, 10, 15),
            applied=at(28, 10, 16, 30),
            job_ref=jref(103, "succeeded"),
            operation=1,
        ),
        # Imported from the old state: no job, no phone operation.
        verdict_row(9, 9, 1, "approve", "applied", None, threads=1, web=True),
    ]


def verdicts() -> VerdictPage:
    rows = all_verdicts()
    return VerdictPage(items=rows[:-1], next_cursor="cur_0002", total=len(rows))


# --- event topics -----------------------------------------------------------------


class TopicCatalog(BaseModel):
    """``topics.json``: the topic names the web UI must listen for."""

    topics: list[str]
    #: Named but not published by any server code yet.
    not_yet_published: list[str]


def topic_catalog() -> TopicCatalog:
    return TopicCatalog(
        topics=list(topics.TOPICS),
        not_yet_published=[t for t in topics.TOPICS if t in topics.NOT_YET_PUBLISHED],
    )


# --- documents --------------------------------------------------------------------


def documents() -> dict[str, BaseModel]:
    """Fixture file stem -> response model."""
    return {
        "summary": summary(),
        "summary_gate_closed": summary(gate_closed=True),
        "sources": sources_page(),
        "sources_last_page": sources_last_page(),
        "sources_blocked": sources_blocked(),
        "source_trace": trace_reviewed(),
        "source_trace_retrying": trace_retrying(),
        "source_trace_batched": trace_batched(),
        "source_trace_imported": trace_imported(),
        "source_content": content_reviewed(),
        "prompts": prompts(),
        "prompt_detail": prompt_detail(),
        "thread_lineage": lineage_reviewed(),
        "thread_lineage_imported": lineage_imported(),
        "thread_lineage_human_edit": lineage_human_edit(),
        "thread_lineage_execution": lineage_execution(),
        "thread_lineage_rejection": lineage_rejection(),
        "verdicts": verdicts(),
        "topics": topic_catalog(),
    }
