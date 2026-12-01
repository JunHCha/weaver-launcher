"""Response contract of the pipeline dashboard (``GET /api/pipeline/*``).

These models fix the JSON the loopback UI reads; the router that fills them
lives elsewhere. Every endpoint is a GET on the web app only (never the phone
app). Timestamps are ISO 8601 with an offset, in the server's configured zone,
like the other ``/api`` views. A time the database does not hold is ``None``,
never made up (see ``ReviewRevision.created_at``, ``VerdictRef.received_at``).

| Endpoint | Query | Response |
|---|---|---|
| ``/api/pipeline/summary`` | | ``PipelineSummary`` |
| ``/api/pipeline/sources`` | ``stage``, ``state``*, ``cursor``, ``limit`` | ``SourcePage`` |
| ``/api/pipeline/sources/{source_id}`` | | ``SourceTrace`` |
| ``/api/pipeline/sources/{source_id}/content`` | | ``SourceContent`` |
| ``/api/pipeline/prompts`` | | ``PromptList`` |
| ``/api/pipeline/prompts/{prompt_id}`` | | ``PromptDetail`` |
| ``/api/pipeline/threads/{thread_id}`` | | ``ThreadDetail`` |
| ``/api/pipeline/verdicts`` | ``state``*, ``cursor``, ``limit`` | ``VerdictPage`` |

``*`` may repeat (``?state=failed&state=held``): a row matches any of them.

Rules every model here keeps:

- **Bodies only in ``SourceContent`` and the Thread detail.** Lists, traces,
  lineage, prompts and the summary carry identifiers, states, times and the
  short LLM-made ``title``; never the source text, the Script, a summary
  draft, a verdict's edited body, answers or feedback, nor a Thread's
  ``content``, ``counterpart`` or ``value``. ``SourceContent`` is served with
  ``Cache-Control: no-store`` and requires the session token
  (``x-weaver-token``). The one other exception is ``ThreadDetail.thread``:
  the Fabric record of the opened Thread (its ``content``, ``counterpart`` and
  ``value`` included), the detail the user asked the Thread view to show
  (decision (나): summaries and bodies appear in detail views only). It is the
  record ``/api/threads`` already serves at the same access level; no other
  response reaches the ``Thread`` model.
- **Fixed lineage labels.** ``LineageNode.label`` is chosen by kind from
  fields that are not bodies (see ``LineageNode``); a Thread's ``content`` or
  ``counterpart`` never becomes a label.
- **Failures as codes.** A failure is an ``error_code`` (stage attempts, a
  short code such as ``timeout``) or an ``error_type`` (jobs, the error's
  class as in ``weaver.events.sse.public_payload``); message texts never leave
  the server. The gate exposes ``reason_code``, not the provider's message.
- **Cursor pages.** Each list has one fixed order and its ``cursor`` (opaque)
  encodes the position in that order: ``/sources`` is newest collected first,
  by ``archive_source.row_id`` descending; ``/verdicts`` newest verdict
  first, by ``summary_review.row_id`` descending. ``next_cursor`` is ``None``
  on the last page; ``total`` counts every row matching the filter on all
  pages. ``limit`` defaults to 50 and must be 1..200; a ``limit`` outside it,
  an unknown ``stage``/``state`` value or an unreadable ``cursor`` is a 422.
- **Source filters are on ``current``.** ``stage`` and ``state`` match the
  source's ``current`` attempt (its newest attempt of any stage); a source
  without any attempt (``current`` is ``None``) matches no ``stage`` or
  ``state`` filter. Without filters every source is listed.
- **Titles are the LLM's.** A ``title`` is the summary package's LLM-made
  title, ``None`` before a package exists or when the LLM gave none; never a
  draft's first line or a placeholder.
"""

from datetime import datetime
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict

from weaver.jobs.queue import JobHoldReason, JobState
from weaver.llm.prompts import SLOT
from weaver.schema import Thread
from weaver.tracking.llm import GateState
from weaver.tracking.stages import Stage, StageState

StageGroup = Literal["spinner", "loom", "fabric", "wiki"]
Channel = Literal["call", "voice_memo", "kakao", "share_text", "webex"]
ThreadKind = Literal["요청", "결정", "일정", "기록", "태그정정", "거절", "실행"]
VerdictAction = Literal["approve", "edit", "reject"]
#: Where a verdict is: ``received`` (RECEIVED, apply job queued), ``applying``
#: (job running), ``held`` (job held: gate or policy), ``stopped`` (job failed
#: for good, the old ``apply_stopped``), ``applied`` (APPLIED; a reject is
#: applied inside its request and has no job).
VerdictState = Literal["received", "applying", "held", "stopped", "applied"]
#: How a Thread came to be. ``approval``: extracted from an approved or edited
#: summary review; ``rejection``: the rejection Thread of a review;
#: ``human_edit``: written by a person (web edit, phone decision);
#: ``execution``: an Action's result (``executes``); ``wiki_edit``: from a
#: person's Wiki edit; ``reextract``: a re-extraction; ``system``: any other
#: system fact (a retraction or tag correction made by the server).
ThreadOrigin = Literal[
    "approval",
    "rejection",
    "human_edit",
    "execution",
    "wiki_edit",
    "reextract",
    "system",
]
NodeKind = Literal[
    "source",
    "script",
    "package_revision",
    "verdict",
    "llm_call",
    "thread",
    "wiki_page",
    "action",
]
#: Edges point downstream:
#: ``interpreted`` source→script; ``summarized`` script→summary llm_call and
#: summary llm_call (or script, or source when no call is known)→revision 1;
#: ``decided`` package_revision→verdict; ``extracted`` verdict→its apply
#: llm_call; ``revised`` that llm_call (or the verdict)→the next
#: package_revision (an edit or feedback); ``recorded`` extraction llm_call (or
#: verdict when no call is known)→thread, and source/wiki_page→thread for
#: Threads not born from a review; ``compiled`` thread→wiki_page: the Thread
#: is at or below the Wiki documents compiler's bookmark and the page is one
#: of its Source's pages (which page took which Thread is not recorded);
#: ``dispatched`` thread→action; ``executed`` action→thread; ``retracts``
#: thread→the thread it retracts, amends or corrects.
EdgeKind = Literal[
    "interpreted",
    "summarized",
    "decided",
    "revised",
    "extracted",
    "recorded",
    "compiled",
    "dispatched",
    "executed",
    "retracts",
]
#: ``exact``: the review revision is named by the review's prepared Threads;
#: ``by_source``: only matched through the Thread's ``source_id``.
ReviewConfidence = Literal["exact", "by_source"]
#: ``exact``: the call row is linked by id or job; ``none``: no call row is
#: known (imported history, or work done before the lineage columns existed).
LlmCallConfidence = Literal["exact", "none"]


class PipelineModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- the stage table ------------------------------------------------------------


class StageInfo(PipelineModel):
    """A stage's fixed place in the pipeline: what runs it and with which prompts."""

    key: Stage
    group: StageGroup
    label: str
    job_kinds: list[str]
    prompts: list[str]


#: Stage ↔ group ↔ job kinds ↔ ``prompt_id``s, in pipeline order. Every
#: ``weaver.llm.prompts.REGISTRY`` prompt belongs to exactly one stage. Kept in
#: code, not derived from ``llm_call.stage`` (imported rows have no stage).
STAGE_TABLE: tuple[StageInfo, ...] = (
    StageInfo(key="collect", group="spinner", label="수집", job_kinds=[], prompts=[]),
    StageInfo(
        key="interpret",
        group="spinner",
        label="해석",
        job_kinds=["source.interpret"],
        prompts=["spinner.revise"],
    ),
    StageInfo(
        key="summarize",
        group="loom",
        label="요약",
        job_kinds=["source.summarize"],
        prompts=[
            "loom.polish",
            "loom.summary",
            "loom.summary.call",
            "loom.summary_batch",
            "loom.summary_batch.call",
        ],
    ),
    StageInfo(key="review", group="loom", label="검토", job_kinds=[], prompts=[]),
    StageInfo(
        key="approve",
        group="loom",
        label="승인",
        job_kinds=["review.apply"],
        prompts=["loom.approve", "loom.approve.edit"],
    ),
    StageInfo(
        key="fabric",
        group="fabric",
        label="Fabric 기록",
        job_kinds=["review.apply"],
        prompts=["loom.reextract_bootstrap"],
    ),
    StageInfo(
        key="wiki",
        group="wiki",
        label="Wiki 반영",
        job_kinds=["wiki.compile"],
        prompts=[
            "wiki.compile",
            "wiki.compile_batch",
            "wiki.compile_documents",
            "wiki.feedback",
            "wiki.human_edit",
            "wiki.human_edit.tree",
        ],
    ),
)


# --- shared rows ------------------------------------------------------------------


class StageCounts(PipelineModel):
    """Sources whose newest attempt of the stage is in each state. ``done``
    counts every such Source; the other states count a Source only while that
    attempt is its ``current`` one, so a failure a retry has moved past is not
    counted and each count is what the stage's filter lists."""

    waiting: int
    running: int
    done: int
    failed: int
    held: int


class StageStates(PipelineModel):
    """The newest attempt's state per stage; ``None``: the stage never ran."""

    collect: StageState | None
    interpret: StageState | None
    summarize: StageState | None
    review: StageState | None
    approve: StageState | None
    fabric: StageState | None
    wiki: StageState | None


class CurrentStage(PipelineModel):
    """The source's newest attempt of any stage (the highest
    ``pipeline_stage_run.id``), and since when: a retry's new ``interpret``
    attempt, not the stage that failed before it."""

    stage: Stage
    state: StageState
    since: datetime


class ThreadRef(PipelineModel):
    """A Thread by identity only (no ``content``, ``counterpart`` or ``value``)."""

    thread_id: str
    seq: int
    kind: ThreadKind
    source_id: str
    recorded_at: datetime
    #: Whether the Wiki compiler has taken this Thread in: ``True`` once the
    #: compiler's bookmark (a Thread ``seq``) has reached ``seq``, ``False``
    #: before; ``None`` when unknown (no bookmark kept for its scope).
    wiki_compiled: bool | None


class JobRef(PipelineModel):
    id: int
    kind: str
    state: JobState
    hold_reason: JobHoldReason | None
    attempts: int
    error_type: str | None


class LlmCallRow(PipelineModel):
    """One real LLM call (``REAL_CALL`` rows only); tokens without content."""

    id: int
    job_id: int | None
    source_id: str | None
    stage: Stage | None
    purpose: str
    backend: str
    model: str | None
    prompt_id: str | None
    prompt_version: str | None
    #: Whether ``prompt_version`` is the prompt's current code version.
    prompt_current: bool | None
    input_tokens: int | None
    output_tokens: int | None
    duration_ms: int | None
    #: ``succeeded``, ``failed``, ``timeout``, ``rate_limited``,
    #: ``usage_limited``, ``pending``, ``abandoned``, ... (``llm_call.outcome``).
    outcome: str
    started_at: datetime


# --- GET /api/pipeline/summary --------------------------------------------------


class GateStatus(PipelineModel):
    state: GateState
    #: A short code (``authentication``, ``rate_limited``, ``usage_limited``,
    #: ``credit``, ``unconfigured``, ...); ``None`` while open.
    reason_code: str | None
    resume_at: datetime | None
    updated_at: datetime


class WorkerStatus(PipelineModel):
    #: ``running`` while a worker holds the worker lock.
    state: Literal["running", "stopped"]
    #: The newest heartbeat of a running job; ``None`` while no job runs (a
    #: finished job's heartbeat is cleared), even when the worker is running.
    last_seen_at: datetime | None
    running_jobs: int


class StageSummary(StageInfo):
    counts: StageCounts
    #: Oldest ``updated_at`` among the stage's waiting attempts.
    oldest_waiting_at: datetime | None


class VerdictCounts(PipelineModel):
    """Verdicts per ``VerdictState`` (``applied``: all time)."""

    received: int
    applying: int
    held: int
    stopped: int
    applied: int


class PipelineFlows(PipelineModel):
    #: Packages whose newest revision waits for a verdict.
    reviews_open: int
    verdicts: VerdictCounts


class HoldCounts(PipelineModel):
    """Held jobs per ``job.hold_reason``."""

    gate: int
    policy: int
    manual: int
    exhaust: int


class JobsSummary(PipelineModel):
    queued: int
    running: int
    held: int
    #: Jobs failed for good in the last 24 hours.
    failed_24h: int
    held_by_reason: HoldCounts


class PipelineSummary(PipelineModel):
    generated_at: datetime
    #: Every Fabric Thread, executions included (the rail count; the same
    #: rows ``/api/threads?include_executions=true`` lists).
    threads_total: int
    gate: GateStatus
    worker: WorkerStatus
    #: All seven stages in pipeline order.
    stages: list[StageSummary]
    flows: PipelineFlows
    jobs: JobsSummary
    #: The newest Threads (at most 10), newest first.
    recent_threads: list[ThreadRef]


# --- GET /api/pipeline/sources ----------------------------------------------------


class SourceRow(PipelineModel):
    source_id: str
    #: ``archive_source.channel``; ``None`` for an unreadable imported row.
    channel: Channel | None
    #: From ``source_json``; ``None`` when it cannot be read.
    captured_at: datetime | None
    #: The package's LLM-made short title; ``None`` before one exists or when
    #: the LLM gave none (see "Titles are the LLM's").
    title: str | None
    current: CurrentStage | None
    stages: StageStates
    #: Attempts of the current stage.
    attempts: int
    #: The current stage's error code while it is failed or held.
    error_code: str | None
    package_id: str | None
    thread_count: int
    llm_calls: int
    #: Summarized by another source's batch call.
    batched: bool


class SourcePage(PipelineModel):
    """Newest collected first (``archive_source.row_id`` descending)."""

    items: list[SourceRow]
    next_cursor: str | None
    #: Sources matching the filter, on all pages.
    total: int


# --- GET /api/pipeline/sources/{source_id} --------------------------------------


class SourceInfo(PipelineModel):
    source_id: str
    channel: Channel | None
    captured_at: datetime | None
    title: str | None
    #: Carried over by ``weaver db import-sqlite``: stage rows without jobs,
    #: start times or LLM call links.
    imported: bool


class StageAttempt(PipelineModel):
    attempt: int
    state: StageState
    started_at: datetime | None
    finished_at: datetime | None
    duration_ms: int | None
    error_code: str | None
    job_id: int | None


class StageTrace(PipelineModel):
    key: Stage
    group: StageGroup
    label: str
    state: StageState | None
    attempts: list[StageAttempt]


class JobRow(JobRef):
    lane: str
    max_attempts: int
    run_after: datetime
    created_at: datetime
    finished_at: datetime | None


class BatchRef(PipelineModel):
    """A summary batch: one call made by the lead source's job for all members."""

    lead_source_id: str
    member_source_ids: list[str]
    llm_call_id: int | None


class VerdictRef(PipelineModel):
    action: VerdictAction
    state: VerdictState
    #: When the server took the verdict in: the reception time the review row
    #: keeps (``summary_review.prepared``'s ``received_at``), else the phone's
    #: ``mobile_operation(kind='verdict')`` time; ``None`` when neither is
    #: kept (imported rows).
    received_at: datetime | None
    #: The ``review.apply`` job's ``finished_at`` once applied; for a reject
    #: (applied inside its request, no job) ``received_at``; otherwise the
    #: application time the review row keeps; ``None`` when none is known.
    applied_at: datetime | None
    #: The phone's ``mobile_operation`` id; ``None`` for a web verdict.
    operation_id: str | None
    edited: bool
    has_feedback: bool
    answer_count: int


class ReviewRevision(PipelineModel):
    revision: int
    #: ``summary_package.created_at`` (migration 0012); for a row stored
    #: before it, the finish of the job that wrote the revision when it is
    #: linked (the ``summarize`` attempt for revision 1, the previous
    #: revision's ``review.apply`` job for later ones), else ``None``
    #: (imported rows).
    created_at: datetime | None
    verdict: VerdictRef | None


class ReviewTrace(PipelineModel):
    package_id: str
    #: The newest revision waits for a verdict.
    open: bool
    revisions: list[ReviewRevision]


class WikiPageRef(PipelineModel):
    path: str
    title: str


class SourceTrace(PipelineModel):
    source: SourceInfo
    #: All seven stages in pipeline order, each with its attempts.
    stages: list[StageTrace]
    jobs: list[JobRow]
    llm_calls: list[LlmCallRow]
    batch: BatchRef | None
    review: ReviewTrace | None
    threads: list[ThreadRef]
    pages: list[WikiPageRef]


# --- GET /api/pipeline/sources/{source_id}/content ------------------------------


class ContentVerdict(PipelineModel):
    action: VerdictAction
    edited_body: str | None
    answers: list[str]
    feedback: str | None


class ContentRevision(PipelineModel):
    revision: int
    draft_body: str
    verdict: ContentVerdict | None


class SourceContent(PipelineModel):
    """The only response with bodies: source text, Script, drafts, verdicts."""

    source_id: str
    source_text: str | None
    script: str | None
    revisions: list[ContentRevision]
    approved_body: str | None


# --- GET /api/pipeline/prompts[/{prompt_id}] ------------------------------------


class PromptVersionRow(PipelineModel):
    #: SHA-256 of the code template; only the current one's text is known.
    version: str
    first_seen_at: datetime
    current: bool
    calls: int


class PromptStats(PipelineModel):
    """Real calls of the last ``window_days`` days, all versions."""

    window_days: int
    calls: int
    failures: int
    avg_duration_ms: int | None
    input_tokens: int
    output_tokens: int
    last_called_at: datetime | None


class PromptRow(PipelineModel):
    prompt_id: str
    purpose: str
    stage: Stage
    path: str
    symbol: str
    inputs: list[str]
    current_version: str
    #: Newest first.
    versions: list[PromptVersionRow]
    stats: PromptStats


class PromptList(PipelineModel):
    items: list[PromptRow]


class PromptDetail(PromptRow):
    #: The current code template with each ``weaver.llm.prompts.SLOT`` replaced
    #: by ``{{name}}`` (``render_template``); never contains ``\x00``.
    template: str
    #: The slot names in the order they appear in ``template``
    #: (``PROMPT_SLOTS``); only these ``{{...}}`` are slots.
    slots: list[str]
    #: Newest first, at most 20.
    recent_calls: list[LlmCallRow]


# --- GET /api/pipeline/threads/{thread_id} --------------------------------------


class LineageNode(PipelineModel):
    """``id`` is unique within one lineage (``<kind>:<ref>``); ``ref`` is the
    entity to open (source_id, package_id, llm_call id, thread_id, Wiki page
    path, action_id). Kind-specific fields are ``None`` on other kinds.

    ``label`` is fixed by kind (``LINEAGE_LABELS``), never a body:
    source: its ``title``, or ``""`` before one exists; script: ``"Script"``;
    package_revision: ``"revision <n>"``; verdict: the action's screen name
    (``승인``, ``편집``, ``거절``); llm_call: its ``prompt_id``, or its
    ``purpose`` when unmatched; thread: its ``thread_kind``; wiki_page: the
    page ``title``; action: the Action's kind (``calendar.register``).

    ``at``: source: captured; script: interpreted; package_revision: as
    ``ReviewRevision.created_at``; verdict: as ``VerdictRef.received_at``;
    llm_call: started; thread: recorded; wiki_page, action: last change.
    ``None`` when the database holds no such time."""

    id: str
    kind: NodeKind
    ref: str
    label: str
    at: datetime | None
    #: package_revision, verdict: the reviewed source (the trace to open).
    source_id: str | None = None
    #: package_revision, verdict
    revision: int | None = None
    #: verdict
    action: VerdictAction | None = None
    state: VerdictState | None = None
    #: llm_call
    prompt_id: str | None = None
    outcome: str | None = None
    #: thread
    thread_kind: ThreadKind | None = None
    seq: int | None = None


class LineageEdge(PipelineModel):
    from_id: str
    to_id: str
    kind: EdgeKind


class Lineage(PipelineModel):
    nodes: list[LineageNode]
    edges: list[LineageEdge]


class LineageConfidence(PipelineModel):
    """``None`` where the link does not apply (a Thread without a review)."""

    review: ReviewConfidence | None
    llm_call: LlmCallConfidence | None


class ThreadDetail(PipelineModel):
    #: The Fabric record as ``/api/threads`` serves it, body fields included:
    #: the only response besides ``SourceContent`` that carries them.
    thread: Thread
    origin: ThreadOrigin
    lineage: Lineage
    confidence: LineageConfidence


# --- GET /api/pipeline/verdicts -------------------------------------------------


class VerdictRow(PipelineModel):
    package_id: str
    revision: int
    source_id: str
    title: str | None
    action: VerdictAction
    state: VerdictState
    #: Set while ``state`` is ``held``.
    hold_reason: JobHoldReason | None
    #: As ``VerdictRef.received_at``.
    received_at: datetime | None
    applied_at: datetime | None
    operation_id: str | None
    #: The ``review.apply`` job; ``None`` for a reject.
    job: JobRef | None
    thread_count: int


class VerdictPage(PipelineModel):
    """Newest verdict first (``summary_review.row_id`` descending)."""

    items: list[VerdictRow]
    next_cursor: str | None
    #: Verdicts matching the filter, on all pages.
    total: int


# --- page limits, labels and prompt slots ---------------------------------------

PAGE_LIMIT_DEFAULT = 50
PAGE_LIMIT_MAX = 200

#: ``LineageNode.label`` per kind, as documented on ``LineageNode``. ``None``:
#: the label is the named non-body field of the entity, not a fixed text.
LINEAGE_LABELS: dict[NodeKind, str | None] = {
    "source": None,  # the source's title, or ""
    "script": "Script",
    "package_revision": None,  # "revision <n>"
    "verdict": None,  # VERDICT_ACTION_LABELS[action]
    "llm_call": None,  # prompt_id, or purpose
    "thread": None,  # thread_kind
    "wiki_page": None,  # the page title
    "action": None,  # the Action's kind
}
VERDICT_ACTION_LABELS: dict[VerdictAction, str] = {
    "approve": "승인",
    "edit": "편집",
    "reject": "거절",
}

#: The names of each prompt's ``weaver.llm.prompts.SLOT``s, in template order.
#: A prompt not listed has no slot. A test checks every registered template
#: has exactly this many slots.
PROMPT_SLOTS: dict[str, tuple[str, ...]] = {
    "loom.approve": ("dictionary_tag_rules",),
    "loom.approve.edit": ("dictionary_tag_rules",),
}


def render_template(prompt_id: str, template: str) -> str:
    """``PromptDetail.template``: each slot replaced by ``{{name}}`` in order.

    Raises ``ValueError`` when the template's slot count is not the declared
    one, so a new slot cannot reach the screen as a raw control character.
    """
    names = PROMPT_SLOTS.get(prompt_id, ())
    parts = template.split(SLOT)
    if len(parts) != len(names) + 1:
        raise ValueError(
            f"{prompt_id}: {len(parts) - 1} slots in the template, "
            f"{len(names)} named in PROMPT_SLOTS"
        )
    rendered = parts[0]
    for name, part in zip(names, parts[1:], strict=True):
        rendered += "{{" + name + "}}" + part
    return rendered


# Literal value lists for consumers that enumerate them (filters, tests).
STAGE_GROUPS: tuple[StageGroup, ...] = get_args(StageGroup)
VERDICT_STATES: tuple[VerdictState, ...] = get_args(VerdictState)

#: Each dashboard route and the model of its 200 response.
RESPONSES: dict[str, type[PipelineModel]] = {
    "/api/pipeline/summary": PipelineSummary,
    "/api/pipeline/sources": SourcePage,
    "/api/pipeline/sources/{source_id}": SourceTrace,
    "/api/pipeline/sources/{source_id}/content": SourceContent,
    "/api/pipeline/prompts": PromptList,
    "/api/pipeline/prompts/{prompt_id}": PromptDetail,
    "/api/pipeline/threads/{thread_id}": ThreadDetail,
    "/api/pipeline/verdicts": VerdictPage,
}
