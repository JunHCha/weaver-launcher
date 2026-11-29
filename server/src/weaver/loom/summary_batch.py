"""One scoped summary call with independently validated Source lineage.

Scheduling, persistence, and fallback are the runtime's responsibility.
"""

import json
from collections import Counter
from dataclasses import asdict, dataclass

from pydantic import BaseModel

from weaver.context import ContextDictionary
from weaver.llm.policy import ScopedClient
from weaver.llm.types import LlmClient
from weaver.loom.summary import CALL_SUMMARY_PROMPT, CallDraftResponse
from weaver.schema import Script
from weaver.spinner.reviser import apply_edits, revisable_segments


@dataclass(frozen=True)
class BatchSource:
    source_id: str
    text: str
    contact_name: str | None = None
    call: Script | None = None


class BatchItem(CallDraftResponse):
    source_id: str


class BatchResponse(BaseModel):
    items: list[BatchItem]


@dataclass(frozen=True)
class BatchResult:
    accepted: dict[str, BatchItem]
    failed: frozenset[str]
    whole_failure: bool


def generate_batch(
    llm: LlmClient, context: ContextDictionary, sources: list[BatchSource]
) -> BatchResult:
    """Generate once and reject any output that cannot be traced to its Source."""
    ids = [source.source_id for source in sources]
    if len(ids) < 2 or len(ids) != len(set(ids)):
        raise ValueError("batch requires distinct sources")
    payload: list[dict[str, object]] = []
    shared = False
    for source in sources:
        if not source.text.strip() or (
            source.call
            and (
                source.call.text != source.text
                or source.call.source_id != source.source_id
            )
        ):
            raise ValueError("invalid source text")
        candidates = context.candidates(source.text, source.contact_name)
        shared |= any(entry.source != "contact" for entry in candidates)
        source_payload: dict[str, object] = {
            "source_id": source.source_id,
            "script": source.text,
            "source_text": source.text,
            "contact_name": source.contact_name,
            "context": [asdict(entry) for entry in candidates],
            "segments": [],
        }
        if source.call is not None:
            source_payload["segments"] = [
                {"segment_id": s.segment_id, "speaker": s.speaker, "text": s.text}
                for s in revisable_segments(source.call)
            ]
        payload.append(source_payload)
    response = ScopedClient(llm, ids, shared=shared).generate_json(
        "loom.summary_batch",
        CALL_SUMMARY_PROMPT
        + " 각 source_id의 맥락과 원문을 분리하고 items에 source_id별 결과를 반환한다.",
        json.dumps({"sources": payload}, ensure_ascii=False),
        BatchResponse,
    )
    counts = Counter(item.source_id for item in response.items)
    # Unexpected IDs cannot be attributed safely to an input.
    if any(source_id not in ids for source_id in counts):
        return BatchResult({}, frozenset(ids), True)
    by_id = {item.source_id: item for item in response.items}
    accepted: dict[str, BatchItem] = {}
    for source in sources:
        item = by_id.get(source.source_id)
        if item is None or counts[source.source_id] != 1 or not item.script.strip():
            continue
        if any(
            not q.source_excerpt.strip() or q.source_excerpt not in source.text
            for q in item.questions
        ):
            continue
        edits = {segment.segment_id: segment.text for segment in item.segments}
        if len(edits) != len(item.segments):
            continue
        if edits:
            if source.call is None:
                continue
            try:
                apply_edits(source.call, edits)
            except ValueError:
                continue
        accepted[source.source_id] = item
    failed = frozenset(ids) - accepted.keys()
    whole_failure = len(failed) > len(ids) / 2
    return BatchResult(
        {} if whole_failure else accepted,
        frozenset(ids) if whole_failure else failed,
        whole_failure,
    )
