"""Materialize approved event summaries and their extracted Threads."""

import hashlib
import json
import logging
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal, NotRequired, Protocol, TypedDict
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field

from weaver.context import ContextDictionary, DictionarySnapshot, Kind, _key
from weaver.context.proposals import (
    LocationProposals,
    ProposalDraft,
    nearest_parent,
)
from weaver.context.tree import UNCLASSIFIED, root_of
from weaver.db.database import Database, UnitOfWork
from weaver.fabric import FabricStore, ThreadQuery
from weaver.fsio import write_json_atomic
from weaver.llm.policy import ScopedClient
from weaver.llm.types import LlmClient
from weaver.loom.schedules import schedule_title, valid_title
from weaver.loom.summary_state import SpinnerSources, SummaryJournal, SummaryState
from weaver.loom.tagging import (
    FACT_RULES,
    MAX_NEW_ENTRIES,
    NewEntry,
    business_tags,
    counterpart_name,
    proposals,
    tag_context,
    tag_rules,
    tag_snapshot,
)
from weaver.loom.tagging import TAG_CONTEXT_TOKEN_BUDGET as TAG_CONTEXT_TOKEN_BUDGET
from weaver.schema import (
    EventSummary,
    ReviewPackage,
    ScheduleValue,
    Thread,
    ThreadDraft,
    ThreadSink,
    Verdict,
)
from weaver.schema.models import NonEmpty, Timestamp
from weaver.tracking.llm import call_context

logger = logging.getLogger(__name__)


class Correction(BaseModel):
    """One correction explicitly chosen by the reviewer."""

    observed: str
    canonical: str
    kind: Kind


class ExtractedSchedule(TypedDict):
    """Raw local times; SummaryReview supplies the configured timezone."""

    start: str
    end: NotRequired[str | None]
    timezone: NotRequired[str | None]
    title: NotRequired[str | None]
    description: NotRequired[str | None]


class AssigneeChange(TypedDict):
    """ADR-033 set operation, never a replacement list."""

    add: list[str]
    remove: list[str]


def _hint_title(thread: Thread) -> str:
    """Title shown for an existing schedule; other 일정 Threads keep their text."""
    if thread.field == "schedule":
        try:
            return schedule_title(thread, ScheduleValue.model_validate(thread.value))
        except ValueError:
            pass
    return thread.content or ""


def _literal_enums(schema: dict[str, Any]) -> None:
    # Anthropic 0.125 drops const into a description, but preserves enum.
    # Keep single-value kind/field literals enforceable after transformation.
    for property_schema in schema["properties"].values():
        if "const" in property_schema:
            property_schema["enum"] = [property_schema.pop("const")]


class _ExtractedThread[K, D, R, B, F, V](BaseModel):
    """Flat response contract specialized by both kind and field.

    Plain unions deliberately emit anyOf, which survives Anthropic's schema
    transform; discriminator/if/then constraints are not needed.
    """

    model_config = ConfigDict(extra="forbid", json_schema_extra=_literal_enums)

    kind: K
    content: NonEmpty
    occurred_at: Timestamp
    tags: list[NonEmpty]
    counterpart: NonEmpty | None = None
    field: F
    value: V
    direction: D
    resolves: R
    retracts: NonEmpty | None
    blocked_by_index: B | None = None
    updates: NonEmpty | None = None
    from_feedback: bool = False


type _FieldThread[K, D, R, B] = (
    _ExtractedThread[K, D, R, B, None, None]
    | _ExtractedThread[K, D, R, B, Literal["deadline", "status"], str | None]
    | _ExtractedThread[K, D, R, B, Literal["schedule"], ExtractedSchedule | None]
    | _ExtractedThread[K, D, R, B, Literal["assignees"], AssigneeChange | None]
)
type ExtractedThread = (
    _FieldThread[Literal["요청"], Literal["받음", "보냄"], None, None]
    | _FieldThread[Literal["결정"], None, NonEmpty | None, None]
    | _FieldThread[Literal["일정"], None, None, Annotated[int, Field(ge=0)] | None]
    | _FieldThread[Literal["기록"], None, None, None]
)


class ApprovedResponse(BaseModel):
    """Final answer-applied text, reviewer corrections, and extracted facts."""

    body: str
    new_entries: list[NewEntry] = Field(
        default_factory=list, max_length=MAX_NEW_ENTRIES
    )
    corrections: list[Correction]
    threads: list[ExtractedThread]


class Prepared(BaseModel):
    """What applying a Verdict wrote (``received_at`` alone while received)."""

    summary: EventSummary | None = None
    #: When the Verdict was received: the person's approval time.
    received_at: datetime | None = None
    package: ReviewPackage | None = None
    diff: str = ""
    applied_at: datetime | None = None
    threads: list[ThreadDraft] = []
    corrections: list[Correction] = []
    new_entries: list[NewEntry] = []
    location_proposals: list[ProposalDraft] = []


class DictionaryReader(Protocol):
    def snapshot(self) -> DictionarySnapshot: ...


class MissingApprovalTime(ValueError):
    """A feedback task cannot be replayed without its original approval clock."""

    def __init__(self) -> None:
        super().__init__(
            "원래 승인 시각을 복원할 수 없어 피드백 할 일을 재추출할 수 없습니다"
        )


def approve_prompt(action: str, dictionary_rules: str) -> str:
    """The ``loom.approve`` system prompt; only ``dictionary_rules`` varies per call."""
    return (
        "사람이 작성한 본문에 검토 답과 추가 피드백을 반영하고 사실만 추출한다."
        if action == "edit"
        else "검토 답과 추가 피드백을 문서에 반영하고 승인된 사실과 명시된 이름 교정만 추출한다."
    ) + (
        "\n"
        + FACT_RULES
        + "\n"
        + dictionary_rules
        + "\n검토 질문과 답은 Thread가 아니지만, feedback의 검토자 본인에게 향한 확인·등록·처리 등 할 일 지시는 예외로 요청 Thread 하나로 만든다."
        " direction=받음(내가 할 일), from_feedback=true로 쓴다."
        " content는 출처의 어떤 일을 해야 하는지 알 수 있는 개조식 한 줄이고 태그와 영역은 대상 출처를 따른다."
        " answers와 일반 의견·감상·사실 교정만인 feedback은 독립 Thread로 만들지 않는다."
        " 그 외 출처 업무 Thread는 from_feedback=false이다."
        " 피드백 요청의 occurred_at은 approved_at이다."
        " 피드백의 오늘·내일 등 상대 날짜는 today가 아닌 approval_today와 timezone을 기준으로 푼다."
        " approved_at/approval_today가 null이면 승인 날짜를 추측하지 않는다."
        + "\n기록 주인(화자 본인)은 태그하지 않는다. contact_name은 통화 상대다."
        + " counterpart는 업무를 주고받은 상대 한 명/조직의 표준 이름 또는 null이다."
        " 통화 상대(contact_name), 받음 요청의 요청자, 보냄 요청의 수신자를 쓴다."
        " 목록으로 쓰지 말고 불명확하면 null이다."
        + (
            " 오인식은 corrections(observed → canonical)로만 제안한다."
            " observed는 원문에 실제로 있는 표기이고 canonical은 검토 답 하나와 정확히 일치해야 한다."
            if action == "approve"
            else " edit에서는 corrections를 비운다."
        )
        + (
            " 일정은 field=schedule, value={start,end,timezone}으로 추출한다."
            " 시각은 ISO 8601로 쓰고 종료나 시간대가 없으면 null로 둔다."
            " 일정 value에는 title(날짜·시각 없는 짧은 명사구, 30자 이하,"
            " 예: ACME 서버 정기점검 방문)과 description(세부 맥락·근거를"
            " 개조식 줄 '- '로)을 쓴다. title에는 날짜·시각을 넣지 않는다."
            " 날짜·시각은 start/end에만 쓴다. 모르면 null로 둔다."
            " 문서에 요청 완료가 일정의 선행 조건으로 명시된 경우에만"
            " blocked_by_index에 같은 응답 threads 배열의 요청 인덱스(0부터)를 쓴다."
            " 의존 관계를 추측하지 말고 없거나 불확실하면 null로 둔다."
            " 요청에만 direction을 받음/보냄으로 쓰고 나머지는 null로 둔다."
            " open_requests는 활성 미해결 요청이다. 문서가 해당 요청의 완료·응답·취소를"
            " 명시한 결정에만 resolves로 그 id를 쓴다. 유사성만으로 연결하지 않는다."
            " 그 외 resolves는 null로 둔다."
            " field가 없으면 value도 null이다. deadline/status 값은 문자열,"
            " assignees 값은 {add: [이름], remove: [이름]} 집합 연산이다."
            " content, tags 항목, resolves/retracts ID는 공백뿐이면 안 된다."
            " source_occurred_at은 출처의 발생 시각(없으면 수집·검토 시각의 추정치)이다."
            " 출처 업무의 occurred_at은 그 사실이 일어난 시각을 시간대 포함 RFC 3339로 쓰며,"
            " 근거가 없으면 source_occurred_at을 쓰되 서버 현재 시각을 넘지 않는다."
            " 출처 업무의 오늘·내일·다음 주·18일 등 상대 날짜는 본문의 명시적 날짜와 날짜 머리글을"
            " source_occurred_at보다 우선하여 해석하고, 그러한 근거가 없으면"
            " source_occurred_at과 timezone을 기준으로 해석한다. 재처리 날짜를 쓰지 않는다."
            " source_time_is_fallback=true이면 수집 이전의 과거 이력일 수 있으므로"
            " 발생·마감·일정을 출처 추정치에 맞춰 옮기지 않는다."
            " 일정의 예정 시각은 occurred_at이 아니라 schedule 값에 쓴다."
            " deadline은 ISO 8601 날짜 또는 시각이다."
            " 일정 start는 유효한 ISO 8601 시각이며 end는 start보다 늦어야 한다."
            " timezone은 유효한 IANA 이름이나 null이고 null은 설정 시간대를 쓴다."
            " 해당 시간대에 존재하지 않는 현지 시각을 만들지 않는다."
            " blocked_by_index는 반드시 이 배열 범위 안의 요청을 가리킨다."
            " existing_schedules는 이미 승인된 일정이다. 문서가 그중 하나의 변경"
            "(시각 이동 등)이라고 명시한 일정에만 updates에 그 id를 쓴다."
            " 제목이나 태그가 비슷하다는 이유로 연결하지 말고, 새 일정이거나"
            " 불확실하면 null로 둔다. 일정이 아닌 Thread의 updates는 항상 null이다."
            " 태그정정/거절 Thread는 추출하지 않는다. correction은 서버가 null로 둔다."
        )
    )


class ApprovalExtractor:
    """Prepare the current approval extraction without any persistent writes."""

    def __init__(
        self,
        llm: LlmClient,
        context: DictionaryReader,
        sink: ThreadSink,
        *,
        timezone: str = "Asia/Seoul",
        contact_name: str | None = None,
        source_occurred_at: datetime | None = None,
        source_time_is_fallback: bool = False,
        approved_at: datetime | None = None,
        allow_current_approval_time: bool = True,
        default_sphere: str = "회사",
    ) -> None:
        self.default_sphere = default_sphere
        self.approved_at = approved_at
        self.allow_current_approval_time = allow_current_approval_time
        self.source_time_is_fallback = source_time_is_fallback
        self.source_occurred_at = source_occurred_at
        self.contact_name = contact_name
        self.llm, self.context, self.sink = llm, context, sink
        self.timezone = ZoneInfo(timezone).key

    def prepare(
        self,
        package: ReviewPackage,
        script: str,
        verdict: Verdict,
        *,
        now: datetime,
    ) -> Prepared:
        if verdict.action not in ("approve", "edit"):
            raise ValueError("only approved reviews can be extracted")
        return self._prepare(package, script, verdict, now, None)

    def _schedules(self) -> tuple[set[str], list[Thread]]:
        """Schedule Threads already in Fabric: every valid link target, and the
        ones still standing (shown to the model). A sink that cannot be read
        has none, so no link can be made.
        """
        entries = getattr(self.sink, "entries", None)
        if not callable(entries):
            return set(), []
        threads: list[Thread] = entries(ThreadQuery())
        retracted = {t.retracts for t in threads if t.retracts}
        schedules = [t for t in threads if t.kind == "일정" and t.value is not None]
        active = [t for t in schedules if t.thread_id not in retracted]
        active.sort(key=lambda t: t.seq)
        return {t.thread_id for t in schedules}, active[-50:]

    def _prepare(
        self,
        package: ReviewPackage,
        script: str,
        verdict: Verdict,
        now: datetime | None,
        replaces: str | None,
    ) -> "Prepared":
        timestamp = now or datetime.now(UTC)
        approval = self.approved_at
        if approval is None and self.allow_current_approval_time:
            approval = timestamp
        if approval is not None:
            approval = approval.astimezone(ZoneInfo(self.timezone))
        reference = self.source_occurred_at
        is_fallback = self.source_time_is_fallback
        if reference is None:
            if not package.stage_times:
                raise ValueError("missing source reference time")
            reference = min(package.stage_times.values())
            is_fallback = True
            logger.warning("using estimated source time from review stages")
        reference = reference.astimezone(ZoneInfo(self.timezone))
        if is_fallback:
            logger.warning(
                "estimated source time; preserving historical extracted dates"
            )
        known, existing_active = self._schedules()
        full_dictionary = self.context.snapshot()
        dictionary = tag_snapshot(full_dictionary)
        entries = getattr(self.sink, "entries", None)
        all_threads: list[Thread] = entries(ThreadQuery()) if callable(entries) else []
        hints = tag_context(full_dictionary, script, all_threads)
        retracted = {t.retracts for t in all_threads if t.retracts}
        active = [
            t
            for t in all_threads
            if t.thread_id not in retracted and t.retracts is None
        ]
        resolved = {t.resolves for t in active if t.resolves}
        requests = [
            t for t in active if t.kind == "요청" and t.thread_id not in resolved
        ]
        request_ids = {t.thread_id for t in requests}
        related = {
            e.name
            for e in dictionary.entries
            if any(
                _key(label) in _key(script + package.draft_body)
                for label in (e.name, *e.aliases)
            )
        }
        requests.sort(key=lambda t: (-len(set(t.tags) & related), -t.seq, t.thread_id))
        open_requests: list[dict[str, Any]] = []
        cost = 2
        for request in requests:
            hint = {
                "id": request.thread_id,
                "content": request.content,
                "tags": request.tags,
                "direction": request.direction,
                "occurred_at": request.occurred_at.isoformat(),
            }
            size = len(json.dumps(hint, ensure_ascii=False).encode()) + 2
            if len(open_requests) < 50 and cost + size <= 8000:
                open_requests.append(hint)
                cost += size
        llm = ScopedClient(
            self.llm,
            [package.source_id, *(t.source_id for t in all_threads)],
            shared=True,
            requester=package.source_id,
        )
        with call_context(source_id=package.source_id, stage="approve"):
            response = llm.generate_json(
                "loom.approve",
                approve_prompt(verdict.action, tag_rules(full_dictionary)),
                json.dumps(
                    {
                        **hints,
                        "contact_name": self.contact_name,
                        "timezone": self.timezone,
                        "approved_at": approval.isoformat() if approval else None,
                        "approval_today": approval.date().isoformat()
                        if approval
                        else None,
                        "source_occurred_at": reference.isoformat(),
                        "source_time_is_fallback": is_fallback,
                        "today": reference.date().isoformat(),
                        "open_requests": open_requests,
                        "existing_schedules": [
                            {
                                "id": t.thread_id,
                                "title": _hint_title(t),
                                "value": t.value,
                                "tags": t.tags,
                            }
                            for t in existing_active
                        ],
                        "body": verdict.edited_body
                        if verdict.action == "edit"
                        else package.draft_body,
                        "questions": [q.model_dump() for q in package.questions],
                        "answers": verdict.answers,
                        "feedback": verdict.feedback,
                    },
                    ensure_ascii=False,
                ),
                ApprovedResponse,
            )
        fields = {
            "schema_version": 2,
            "source_id": package.source_id,
            "script": script,
            "body": verdict.edited_body
            if verdict.action == "edit" and verdict.feedback is None
            else response.body,
            "replaces": replaces,
            "created_at": timestamp.isoformat(),
        }
        digest = hashlib.sha256(
            json.dumps(
                fields, sort_keys=True, ensure_ascii=False, separators=(",", ":")
            ).encode()
        ).hexdigest()
        summary = EventSummary.model_validate({"summary_id": digest, **fields})
        ids = [
            "thr_" + hashlib.sha256(f"{digest}:{index}".encode()).hexdigest()
            for index in range(len(response.threads))
        ]
        # Validate proposals without mutating the real dictionary until the
        # approval commits. First declaration owns a spelling; existing names win.
        new_entries, proposed_names = proposals(full_dictionary, response.new_entries)
        feedback_origins: list[bool] = []
        seen_feedback = False
        for thread in response.threads:
            flag = thread.from_feedback
            if flag and (thread.kind != "요청" or verdict.feedback is None):
                flag = False
                logger.warning("downgraded invalid feedback origin")
            elif flag and seen_feedback:
                flag = False
                logger.warning("downgraded extra feedback request")
            seen_feedback = seen_feedback or flag
            feedback_origins.append(flag)
        if seen_feedback and approval is None:
            raise MissingApprovalTime()
        decisions = [
            business_tags(
                dictionary,
                new_entries,
                proposed_names,
                thread.tags,
                default_sphere=self.default_sphere,
            )
            for thread in response.threads
        ]
        validated_tags = [decision.tags for decision in decisions]
        # Only drafted here; SummaryReview.commit writes them after the Fabric append.
        drafted: dict[str, ProposalDraft] = {}
        for position, decision in enumerate(decisions):
            for unknown in decision.unknown_paths:
                root = root_of(unknown)
                item = drafted.setdefault(
                    unknown,
                    ProposalDraft(
                        kind="location",
                        reason="unknown_path",
                        sphere=root,
                        path=unknown,
                        parent=nearest_parent(full_dictionary, unknown),
                        fallback=decision.fallback or f"{root}/{UNCLASSIFIED}",
                        thread_ids=[],
                        source_ids=[package.source_id],
                    ),
                )
                if ids[position] not in item.thread_ids:
                    item.thread_ids.append(ids[position])
        added_areas = {entry.name for entry in new_entries if entry.kind == "area"}

        def first_subject(tags: list[str]) -> str | None:
            # Tree mode always leads with its subject paths; legacy has one area.
            if dictionary.has_tree:
                return tags[0] if tags else None
            return next(
                (t for t in tags if dictionary.area_of(t) or t in added_areas), None
            )

        source_area = next(
            (
                subject
                for tags, from_feedback in zip(
                    validated_tags, feedback_origins, strict=True
                )
                if not from_feedback and (subject := first_subject(tags))
            ),
            None,
        )
        drafts: list[ThreadDraft] = []
        for thread, feedback_request, tags in zip(
            response.threads, feedback_origins, validated_tags, strict=True
        ):
            data = thread.model_dump(
                exclude={"blocked_by_index", "updates", "from_feedback"}, warnings=False
            )
            thread_reference = approval if feedback_request and approval else reference
            thread_fallback = is_fallback and not feedback_request
            if feedback_request:
                assert approval is not None
                if thread.direction != "받음":
                    logger.warning("corrected feedback request direction")
                data["direction"] = "받음"
                data["occurred_at"] = min(approval, timestamp)
                if source_area is not None and source_area not in tags:
                    first = first_subject(tags)
                    tags = [source_area if tag == first else tag for tag in tags]
                    logger.warning("corrected feedback request area")
            # Long calls may contain facts later than their start. Capture-only
            # references cannot bound historical facts in imported transcripts.
            if not feedback_request and thread.occurred_at > timestamp:
                data["occurred_at"] = min(reference, timestamp)
                logger.warning("corrected future occurrence time")
            elif (
                not feedback_request
                and not is_fallback
                and (
                    thread.occurred_at > reference + timedelta(days=1)
                    or thread.occurred_at < reference - timedelta(days=366)
                )
            ):
                data["occurred_at"] = min(reference, timestamp)
                logger.warning("corrected out-of-range occurrence time")
            if thread.field == "deadline" and thread.value is not None:
                valid = False
                if isinstance(thread.value, str):
                    try:
                        if len(thread.value) == 10:
                            past = (
                                date.fromisoformat(thread.value)
                                < thread_reference.date()
                            )
                        else:
                            deadline = datetime.fromisoformat(thread.value)
                            if deadline.tzinfo is None:
                                deadline = deadline.replace(
                                    tzinfo=ZoneInfo(self.timezone)
                                )
                            past = deadline < thread_reference
                        valid = thread_fallback or not past
                    except ValueError:
                        pass
                if not valid:
                    data["field"] = data["value"] = None
                    logger.warning("dropped invalid or past deadline")
            data["tags"] = tags
            data["counterpart"] = counterpart_name(
                dictionary, new_entries, proposed_names, thread.counterpart
            )
            if (
                data["counterpart"] is not None
                and data["counterpart"] not in data["tags"]
            ):
                data["tags"].append(data["counterpart"])
            if thread.resolves is not None and thread.resolves not in request_ids:
                logger.warning("dropped invalid request resolution")
                data["resolves"] = None
            updates = thread.updates
            if updates is not None and (
                thread.kind != "일정" or thread.value is None or updates not in known
            ):
                # An unfounded link is dropped; the schedule stays a new event.
                logger.warning("dropped unfounded schedule update link")
                updates = None
            if (
                thread.field == "schedule"
                and thread.value is not None
                and not isinstance(thread.value, dict)
            ):
                data["field"] = data["value"] = None
                updates = None
                logger.warning("dropped invalid schedule value")
            if data["field"] == "schedule" and isinstance(thread.value, dict):
                value = dict(thread.value)
                zone_name = value.get("timezone")
                if zone_name is None:
                    zone_name = self.timezone
                if not isinstance(zone_name, str):
                    raise ValueError("schedule timezone must be a string")
                try:
                    zone = ZoneInfo(zone_name)
                except (ZoneInfoNotFoundError, ValueError):
                    raise ValueError("unknown timezone") from None
                value["timezone"] = zone.key
                raw_title = value.pop("title", None)
                if raw_title is not None:
                    title = (
                        valid_title(raw_title) if isinstance(raw_title, str) else None
                    )
                    if title is None:
                        logger.warning("dropped invalid schedule title")
                    else:
                        value["title"] = title
                raw_description = value.pop("description", None)
                if isinstance(raw_description, str):
                    if raw_description.strip():
                        value["description"] = raw_description.strip()[:1000]
                elif raw_description is not None:
                    logger.warning("dropped invalid schedule description")
                for key in ("start", "end"):
                    raw = value.get(key)
                    if raw is not None:
                        if not isinstance(raw, str):
                            raise ValueError("schedule time must be a string")
                        try:
                            dt = datetime.fromisoformat(raw)
                        except ValueError:
                            raise ValueError("invalid schedule time") from None
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=zone)
                            if dt.astimezone(UTC).astimezone(zone).replace(
                                tzinfo=None
                            ) != dt.replace(tzinfo=None):
                                raise ValueError("nonexistent local schedule time")
                        value[key] = dt.isoformat()
                data["value"] = {
                    key: item
                    for key, item in ScheduleValue.model_validate(value)
                    .model_dump(mode="json")
                    .items()
                    if item is not None or key not in ("title", "description")
                }
            if (
                not thread_fallback
                and data["field"] == "schedule"
                and data["value"] is not None
            ):
                if datetime.fromisoformat(data["value"]["start"]) < thread_reference:
                    data["field"] = data["value"] = None
                    updates = None
                    logger.warning("dropped schedule before source reference time")
            index = thread.blocked_by_index
            if index is not None and (
                thread.kind != "일정"
                or index < 0
                or index >= len(response.threads)
                or response.threads[index].kind != "요청"
            ):
                raise ValueError(
                    "blocked_by_index must reference a request in this batch"
                )
            drafts.append(
                ThreadDraft(
                    thread_id=ids[len(drafts)],
                    **data,
                    blocked_by=ids[index] if index is not None else None,
                    updates=updates,
                    recorded_at=timestamp,
                    source_id=package.source_id,
                    actor="human" if verdict.action == "edit" else "ai_approved",
                    correction=None,
                )
            )
        proposed = response.corrections if verdict.action == "approve" else []
        # Corrections only teach the context dictionary. An unverifiable one is
        # dropped instead of failing the approval; the dictionary stays protected.
        corrections = [
            c
            for c in proposed
            if c.canonical in verdict.answers and c.observed in script
        ]
        if len(corrections) < len(proposed):
            logger.warning(
                "dropped unverified corrections: %d of %d",
                len(proposed) - len(corrections),
                len(proposed),
            )
        used = {tag for draft in drafts for tag in draft.tags}
        hinted_names = {hint["name"] for hint in hints["dictionary"]}
        body_key = _key(summary.body)
        missing = sum(
            entry.kind in ("person", "organization")
            and _key(entry.name) in body_key
            and entry.name not in used
            for entry in dictionary.entries
            if entry.name in hinted_names
        )
        if missing:
            logger.warning("approved body has untagged dictionary names: %d", missing)
        new_entries = [entry for entry in new_entries if entry.name in used]
        return Prepared(
            summary=summary,
            threads=drafts,
            corrections=corrections,
            new_entries=new_entries,
            location_proposals=list(drafted.values()),
        )


#: Store locks of a Unit of Work that applies an approval (name order).
REVIEW_LOCKS = ("context", "fabric", "proposals", "summary")


def check_verdict(package: ReviewPackage, verdict: Verdict) -> None:
    """A Verdict that can never apply to this package (``ValueError``)."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", package.package_id):
        raise ValueError("invalid package id")
    if (package.package_id, package.revision) != (
        verdict.package_id,
        verdict.revision,
    ):
        raise ValueError("verdict does not match this revision")
    if verdict.action == "approve" and len(verdict.answers) != len(package.questions):
        raise ValueError("answers must include one nonblank answer for each question")
    if len(verdict.answers) > len(package.questions):
        raise ValueError("too many answers")


def rejection(package: ReviewPackage, now: datetime) -> Prepared:
    """What a rejection writes: one ``거절`` Thread with a deterministic ID."""
    key = hashlib.sha256(
        f"{package.package_id}:{package.revision}:reject".encode()
    ).hexdigest()
    return Prepared(
        applied_at=now,
        threads=[
            ThreadDraft(
                thread_id=f"thr_{key}",
                kind="거절",
                content=None,
                occurred_at=now,
                recorded_at=now,
                tags=[],
                field=None,
                value=None,
                source_id=package.source_id,
                actor="human",
                direction=None,
                resolves=None,
                retracts=None,
                correction=None,
            )
        ],
    )


def summary_file(archive: Path, summary: EventSummary) -> Path:
    return archive / summary.summary_id[:2] / f"{summary.summary_id}.json"


def write_summary(archive: Path, summary: EventSummary) -> bool:
    """Write the approved summary's content-addressed file once; True if written.

    Called only after the review is committed APPLIED, so no file exists for
    a summary that was never approved (``SummaryLookup`` reads these files).
    """
    target = summary_file(archive, summary)
    if target.exists():
        if EventSummary.model_validate_json(target.read_bytes()) != summary:
            raise ValueError("summary archive conflict")
        return False
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_json_atomic(target, summary)
    return True


def restore_summaries(journal: SummaryJournal, archive: Path) -> int:
    """Write the file of every applied summary that has none (a process that
    died between the commit and the file write); how many were written.

    A review whose file cannot be written (a conflicting or damaged file, an
    unreadable row) is logged and skipped; the others are still written.
    """
    written = failed = 0
    for review in journal.applied_reviews():
        try:
            prepared = Prepared.model_validate_json(review.prepared)
            if prepared.summary is not None and write_summary(
                archive, prepared.summary
            ):
                written += 1
        except Exception as error:
            failed += 1
            logger.error(
                "summary file not restored: %s %s",
                review.package_id,
                type(error).__name__,
            )
    if written:
        logger.warning("restored approved summary files: %d", written)
    if failed:
        logger.error("approved summary files left unrestored: %d", failed)
    return written


class SummaryReview(ApprovalExtractor):
    """Approve one package using the model and a ThreadSink boundary.

    Applying a Verdict is two steps:

    - ``prepare_review`` (no transaction, no writes): the approval extraction
      by the model, or the rejection Thread;
    - ``commit(uow, ...)``: in the caller's Unit of Work, which holds the
      ``REVIEW_LOCKS`` (and whatever else it writes): the new dictionary
      entries, the Fabric Threads, the learned corrections, the location
      proposals (a savepoint: their failure is logged, never fatal) and the
      review row ``APPLIED``. The summary file is written after the commit.

    ``apply`` runs both for callers without a job (evaluations, tests). A
    Verdict that was not committed leaves nothing: running it again calls the
    model again.
    """

    def __init__(
        self,
        llm: LlmClient,
        context: ContextDictionary,
        sink: ThreadSink,
        archive: Path,
        *,
        database: Database | UnitOfWork,
        state_root: Path | None = None,
        timezone: str = "Asia/Seoul",
        default_sphere: str = "회사",
        location_proposals: LocationProposals | None = None,
        spinner: SpinnerSources | None = None,
    ) -> None:
        super().__init__(
            llm, context, sink, timezone=timezone, default_sphere=default_sphere
        )
        self.location_proposals = location_proposals
        self.context: ContextDictionary = context
        self.archive = archive
        self.database = database
        self.state = SummaryState(database, state_root, spinner=spinner)

    def approve(
        self,
        package: ReviewPackage,
        script: str,
        verdict: Verdict,
        *,
        now: datetime | None = None,
        replaces: str | None = None,
    ) -> EventSummary:
        """Apply an approval and return its archived summary."""
        if verdict.action != "approve":
            raise ValueError("verdict does not approve this revision")
        result = self.apply(package, script, verdict, now=now, replaces=replaces)
        assert isinstance(result, EventSummary)
        return result

    def apply(
        self,
        package: ReviewPackage,
        script: str,
        verdict: Verdict,
        *,
        now: datetime | None = None,
        replaces: str | None = None,
    ) -> EventSummary | ReviewPackage | None:
        """Prepare and commit one Verdict; an applied revision returns its result."""
        check_verdict(package, verdict)
        self.state.save_package(package, script)  # a conflicting snapshot raises
        record = self.state.review(package.package_id, package.revision)
        if record is not None:
            if json.loads(record.verdict) != verdict.model_dump(mode="json"):
                raise ValueError("conflicting verdict")
            if record.stage == "APPLIED":
                done = Prepared.model_validate_json(record.prepared)
                return done.summary or done.package
        timestamp = now or datetime.now(UTC)
        prepared = self.prepare_review(
            package, script, verdict, now=timestamp, replaces=replaces
        )
        if isinstance(self.database, UnitOfWork):
            self.database.lock_stores(*REVIEW_LOCKS)
            return self.commit(self.database, package, script, verdict, prepared)
        with self.database.uow() as uow:
            uow.lock_stores(*REVIEW_LOCKS)
            return self.commit(uow, package, script, verdict, prepared)

    def prepare_review(
        self,
        package: ReviewPackage,
        script: str,
        verdict: Verdict,
        *,
        now: datetime,
        approved_at: datetime | None = None,
        replaces: str | None = None,
    ) -> Prepared:
        """What applying ``verdict`` writes (the model call for approvals).

        ``approved_at`` is when the person decided (the reception of the
        Verdict); without it the approval clock is ``now``.
        """
        check_verdict(package, verdict)
        if verdict.action == "reject":
            return rejection(package, now)
        self.contact_name = self.state.contact_name(
            package.package_id, package.source_id
        )
        reference = self.state.source_reference(package)
        self.source_occurred_at = reference.occurred_at
        self.source_time_is_fallback = reference.is_fallback
        self.approved_at = approved_at
        prepared = self._prepare(package, script, verdict, now, replaces)
        prepared.applied_at = now
        return prepared

    def commit(
        self,
        uow: UnitOfWork,
        package: ReviewPackage,
        script: str,
        verdict: Verdict,
        prepared: Prepared,
    ) -> EventSummary | ReviewPackage | None:
        """Write ``prepared`` in ``uow`` (which holds ``REVIEW_LOCKS``).

        The review must be unrecorded or ``RECEIVED`` with the same Verdict; an
        applied one returns its result and writes nothing. ``ValueError`` on a
        conflicting Verdict. The summary file follows the commit.
        """
        journal = SummaryJournal(uow)
        raw = verdict.model_dump_json()
        record = journal.review(package.package_id, package.revision)
        if record is not None:
            if json.loads(record.verdict) != verdict.model_dump(mode="json"):
                raise ValueError("conflicting verdict")
            if record.stage == "APPLIED":
                done = Prepared.model_validate_json(record.prepared)
                return done.summary or done.package
            received = Prepared.model_validate_json(record.prepared).received_at
            if prepared.received_at is None:
                prepared = prepared.model_copy(update={"received_at": received})
            raw = record.verdict
        context = self.context.bound(uow)
        for entry in prepared.new_entries:
            # Idempotent; an entry added meanwhile is kept and only gains the
            # Source, a racing alias is dropped instead of failing the approval.
            context.add_entry(
                entry.name,
                entry.kind,
                tuple(entry.aliases),
                human_edited=False,
                drop_conflicting_aliases=True,
                source_ids=(package.source_id,),
            )
        if prepared.threads:
            self._sink(uow).append(prepared.threads)
        for correction in prepared.corrections:
            context.learn(
                correction.observed,
                correction.canonical,
                correction.kind,
                source_ids=(package.source_id,),
            )
        if self.location_proposals is not None and prepared.location_proposals:
            proposals = LocationProposals(uow)
            # Proposals are advisory: a failure must not undo dictionary
            # learning or leave the review unapplied.
            try:
                with uow.savepoint():
                    for draft in prepared.location_proposals:
                        proposals.propose(
                            **draft.model_dump(),
                            now=prepared.applied_at or uow.clock(),
                        )
            except Exception:
                logger.exception("location proposal write failed; continuing")
        journal.record_applied(
            package.package_id, package.revision, raw, prepared.model_dump_json()
        )
        summary = prepared.summary
        if summary is not None:
            archive = self.archive
            uow.after_commit(lambda: write_summary(archive, summary))
        return prepared.summary or prepared.package

    def _sink(self, uow: UnitOfWork) -> ThreadSink:
        """The Fabric of ``uow`` (another sink, a test's, is used as given)."""
        if isinstance(self.sink, FabricStore):
            return FabricStore(uow)
        return self.sink
