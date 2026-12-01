"""The pipeline dashboard's response contract, shared with the web UI.

The dashboard's JSON is fixed by ``weaver.web.pipeline_models``; the example
responses under ``web/src/test/fixtures/pipeline/`` are generated from those
models and are what the UI's tests and types are checked against. Lists,
traces and lineage never carry a source text, Script, summary draft or verdict
body (only ``SourceContent`` does), and no response carries a failure text.
Event topics are named in one place and carry identifiers only.

Regenerate the examples after an intentional contract change:
    WEAVER_UPDATE_FIXTURES=1 uv run --project server pytest \
        server/tests/web/test_pipeline_contract.py
"""

import json
import os
import types
import typing
from pathlib import Path
from typing import Any, get_args, get_origin, get_type_hints

import pytest
from pydantic import BaseModel

from weaver.events import topics
from weaver.jobs.worker import EXHAUSTION_UNHANDLED
from weaver.llm.prompts import REGISTRY
from weaver.schema import Thread
from weaver.tracking.stages import STAGES
from weaver.web import pipeline_models as contract

from .pipeline_examples import documents

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "web" / "src" / "test" / "fixtures" / "pipeline"

#: Field names that would hold a body: user text, a draft, a verdict's inputs.
BODY_FIELDS = {
    "body",
    "content",
    "text",
    "source_text",
    "script",
    "summary",
    "draft",
    "draft_body",
    "edited_body",
    "approved_body",
    "answers",
    "feedback",
    "questions",
    "transcript",
}
#: Field names that would hold a failure text.
FAILURE_FIELDS = {"error", "message", "detail", "last_error", "error_detail", "reason"}


def dump(model: BaseModel) -> str:
    return (
        json.dumps(model.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"
    )


def models_in(annotation: Any) -> list[type[BaseModel]]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    if isinstance(annotation, typing.TypeAliasType):
        return models_in(annotation.__value__)
    found: list[type[BaseModel]] = []
    if get_origin(annotation) is not None or isinstance(annotation, types.UnionType):
        for argument in get_args(annotation):
            found.extend(models_in(argument))
    return found


def reachable(root: type[BaseModel], *, stop: set[type[BaseModel]]) -> set[type]:
    seen: set[type] = set()
    pending = [root]
    while pending:
        model = pending.pop()
        if model in seen or model in stop:
            continue
        seen.add(model)
        for hint in get_type_hints(model).values():
            pending.extend(models_in(hint))
    return seen


def test_examples_match_the_committed_fixtures():
    generated = {name: dump(model) for name, model in documents().items()}
    if os.environ.get("WEAVER_UPDATE_FIXTURES") == "1":
        FIXTURES.mkdir(parents=True, exist_ok=True)
        for stale in FIXTURES.glob("*.json"):
            if stale.stem not in generated:
                stale.unlink()
        for name, text in generated.items():
            (FIXTURES / f"{name}.json").write_text(text)
        pytest.skip("fixtures rewritten")
    assert {p.stem for p in FIXTURES.glob("*.json")} == set(generated)
    for name, text in generated.items():
        assert (FIXTURES / f"{name}.json").read_text() == text, name


def test_every_route_has_an_example_that_its_model_reads_back():
    examples = documents()
    for route, model in contract.RESPONSES.items():
        mine = [e for e in examples.values() if type(e) is model]
        assert mine, route
        for example in mine:
            assert model.model_validate_json(dump(example)) == example, route


def test_only_the_content_response_carries_bodies():
    stop = {contract.SourceContent, Thread}
    for route, model in contract.RESPONSES.items():
        if model is contract.SourceContent:
            continue
        for part in reachable(model, stop=stop):
            assert not set(part.model_fields) & BODY_FIELDS, (route, part.__name__)


def test_thread_detail_shows_the_fabric_record_served_by_api_threads():
    assert get_type_hints(contract.ThreadDetail)["thread"] is Thread


def test_the_content_response_holds_every_body():
    fields = set(contract.SourceContent.model_fields) | set(
        contract.ContentRevision.model_fields
    )
    fields |= set(contract.ContentVerdict.model_fields)
    assert {
        "source_text",
        "script",
        "draft_body",
        "edited_body",
        "answers",
        "feedback",
        "approved_body",
    } <= fields


def test_no_response_carries_a_failure_text():
    for route, model in contract.RESPONSES.items():
        for part in reachable(model, stop={Thread}):
            assert not set(part.model_fields) & FAILURE_FIELDS, (route, part.__name__)


def test_stages_are_in_pipeline_order_with_their_groups():
    assert tuple(s.key for s in contract.STAGE_TABLE) == STAGES
    assert {s.key: s.group for s in contract.STAGE_TABLE} == {
        "collect": "spinner",
        "interpret": "spinner",
        "summarize": "loom",
        "review": "loom",
        "approve": "loom",
        "fabric": "fabric",
        "wiki": "wiki",
    }


def test_every_registered_prompt_belongs_to_exactly_one_stage():
    assigned = [p for s in contract.STAGE_TABLE for p in s.prompts]
    assert sorted(assigned) == sorted(p.prompt_id for p in REGISTRY)


def test_summary_example_lists_all_stages_with_their_table_entry():
    summary = documents()["summary"]
    assert isinstance(summary, contract.PipelineSummary)
    assert [
        contract.StageInfo.model_validate(
            s.model_dump(include=set(contract.StageInfo.model_fields))
        )
        for s in summary.stages
    ] == list(contract.STAGE_TABLE)


def test_examples_cover_every_verdict_state_and_lineage_node_kind():
    examples = documents()
    verdicts = examples["verdicts"]
    assert isinstance(verdicts, contract.VerdictPage)
    assert {v.state for v in verdicts.items} == set(contract.VERDICT_STATES)
    kinds = {
        node.kind
        for example in examples.values()
        if isinstance(example, contract.ThreadDetail)
        for node in example.lineage.nodes
    }
    assert kinds == set(get_args(contract.NodeKind))
    origins = {
        e.origin for e in examples.values() if isinstance(e, contract.ThreadDetail)
    }
    assert {"approval", "rejection", "human_edit", "execution"} <= origins


def test_lineage_edges_join_nodes_of_the_same_lineage():
    for name, example in documents().items():
        if not isinstance(example, contract.ThreadDetail):
            continue
        ids = [n.id for n in example.lineage.nodes]
        assert len(ids) == len(set(ids)), name
        for edge in example.lineage.edges:
            assert {edge.from_id, edge.to_id} <= set(ids), (name, edge)
        assert f"thread:{example.thread.thread_id}" in ids, name


def test_imported_history_has_no_call_link():
    example = documents()["thread_lineage_imported"]
    assert isinstance(example, contract.ThreadDetail)
    assert example.confidence.llm_call == "none"
    assert all(n.kind != "llm_call" for n in example.lineage.nodes)
    trace = documents()["source_trace_imported"]
    assert isinstance(trace, contract.SourceTrace)
    assert trace.source.imported and not trace.llm_calls and not trace.jobs


def test_topics_are_named_once_and_match_what_is_published():
    assert len(set(topics.TOPICS)) == len(topics.TOPICS)
    assert set(topics.PAYLOADS) == set(topics.TOPICS)
    assert topics.JOB_EXHAUSTION_UNHANDLED == EXHAUSTION_UNHANDLED


def test_event_payloads_carry_identifiers_and_states_only():
    for topic, payload in topics.PAYLOADS.items():
        fields = set(get_type_hints(payload))
        assert not fields & BODY_FIELDS, topic
        if topic != topics.JOB_EXHAUSTION_UNHANDLED:  # its error becomes error_type
            assert not fields & FAILURE_FIELDS, topic
    assert set(get_type_hints(topics.StageChangedPayload)) == {
        "stage",
        "state",
        "attempt",
    }
    assert set(get_type_hints(topics.GatePayload)) == {"state"}
