"""The pipeline dashboard's response contract, shared with the web UI.

The dashboard's JSON is fixed by ``weaver.web.pipeline_models``; the example
responses under ``web/src/test/fixtures/pipeline/`` are generated from those
models and are what the UI's tests and types are checked against. Lists,
traces, lineage, prompts and the summary never carry a source text, Script,
summary draft, verdict body or a Thread's content: only ``SourceContent``
and the opened Thread's own record in ``ThreadDetail`` do, and a lineage
label is never a body. No response carries a failure text, and a time the
database does not keep is ``None`` rather than made up. Prompt templates
reach the screen with named slots. Event topics are named in one place, the
web UI's copy is checked against it, and the ones no code publishes yet are
listed as such (a subscriber may already name them; only a publish counts).

Regenerate the examples after an intentional contract change:
    WEAVER_UPDATE_FIXTURES=1 uv run --project server pytest \
        server/tests/web/test_pipeline_contract.py
"""

import ast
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
from weaver.llm.prompts import REGISTRY, SLOT
from weaver.schema import Thread, Verdict
from weaver.tracking.stages import STAGES
from weaver.web import pipeline_models as contract
from weaver.work import collect, reviews, sources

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


def test_only_the_content_response_and_the_thread_detail_carry_bodies():
    for route, model in contract.RESPONSES.items():
        if model is contract.SourceContent:
            continue
        for part in reachable(model, stop={Thread}):
            assert not set(part.model_fields) & BODY_FIELDS, (route, part.__name__)


def test_the_thread_record_is_reached_only_through_thread_detail_thread():
    for route, model in contract.RESPONSES.items():
        for part in reachable(model, stop={Thread}):
            for name, hint in get_type_hints(part).items():
                if Thread in models_in(hint):
                    assert (part, name) == (contract.ThreadDetail, "thread"), route
    assert get_type_hints(contract.ThreadDetail)["thread"] is Thread


def test_lineage_labels_are_fixed_by_kind_and_never_a_thread_body():
    examples = documents()
    bodies = {
        text
        for e in examples.values()
        if isinstance(e, contract.ThreadDetail)
        for text in (e.thread.content, e.thread.counterpart)
        if text
    }
    for name, example in examples.items():
        if not isinstance(example, contract.ThreadDetail):
            continue
        for n in example.lineage.nodes:
            assert n.label not in bodies, (name, n.id)
            fixed = contract.LINEAGE_LABELS[n.kind]
            if fixed is not None:
                assert n.label == fixed, (name, n.id)
            if n.kind == "thread":
                assert n.label == n.thread_kind, (name, n.id)
            if n.kind == "package_revision":
                assert n.label == f"revision {n.revision}", (name, n.id)
            if n.kind == "verdict":
                assert n.action is not None
                assert n.label == contract.VERDICT_ACTION_LABELS[n.action], name
            if n.kind == "llm_call":
                assert n.label == n.prompt_id, (name, n.id)
            if n.kind in ("package_revision", "verdict"):
                assert n.source_id is not None, (name, n.id)
    assert set(contract.LINEAGE_LABELS) == set(get_args(contract.NodeKind))


def test_times_the_database_does_not_keep_are_none_not_made_up():
    # summary_package and summary_review have no time column; a web or an
    # imported verdict has no mobile_operation row either.
    for model, field in (
        (contract.ReviewRevision, "created_at"),
        (contract.VerdictRef, "received_at"),
        (contract.VerdictRow, "received_at"),
        (contract.LineageNode, "at"),
    ):
        annotation = model.model_fields[field].annotation
        assert type(None) in get_args(annotation), (model.__name__, field)
    examples = documents()
    imported = examples["source_trace_imported"]
    assert isinstance(imported, contract.SourceTrace) and imported.review
    revision = imported.review.revisions[0]
    assert revision.created_at is None
    assert revision.verdict and revision.verdict.received_at is None
    verdicts = examples["verdicts"]
    assert isinstance(verdicts, contract.VerdictPage)
    assert any(v.received_at is None and v.operation_id is None for v in verdicts.items)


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


def test_every_prompt_template_reaches_the_screen_with_named_slots():
    registered = {p.prompt_id for p in REGISTRY}
    assert set(contract.PROMPT_SLOTS) <= registered
    for spec in REGISTRY:
        template = spec.template()
        names = contract.PROMPT_SLOTS.get(spec.prompt_id, ())
        assert template.count(SLOT) == len(names), spec.prompt_id
        rendered = contract.render_template(spec.prompt_id, template)
        assert SLOT not in rendered, spec.prompt_id
        for name in names:
            assert "{{" + name + "}}" in rendered, spec.prompt_id
    with pytest.raises(ValueError):
        contract.render_template("loom.summary", f"a{SLOT}b")
    detail = documents()["prompt_detail"]
    assert isinstance(detail, contract.PromptDetail)
    assert detail.slots == list(contract.PROMPT_SLOTS[detail.prompt_id])
    assert SLOT not in detail.template


def test_lists_have_a_fixed_order_a_total_and_filter_on_the_current_stage():
    examples = documents()
    first, last = examples["sources"], examples["sources_last_page"]
    assert isinstance(first, contract.SourcePage)
    assert isinstance(last, contract.SourcePage)
    assert first.total == last.total == len(first.items) + len(last.items)
    blocked = examples["sources_blocked"]
    assert isinstance(blocked, contract.SourcePage)
    assert blocked.items and blocked.total == len(blocked.items)
    for row in blocked.items:
        assert row.current is not None and row.current.state in ("failed", "held")
    verdicts = examples["verdicts"]
    assert isinstance(verdicts, contract.VerdictPage)
    assert verdicts.next_cursor is not None and verdicts.total > len(verdicts.items)
    assert (contract.PAGE_LIMIT_DEFAULT, contract.PAGE_LIMIT_MAX) == (50, 200)


def test_topics_are_named_once_and_match_the_publishers_names():
    assert len(set(topics.TOPICS)) == len(topics.TOPICS)
    assert set(topics.PAYLOADS) == set(topics.TOPICS)
    assert topics.JOB_EXHAUSTION_UNHANDLED == EXHAUSTION_UNHANDLED
    assert topics.SOURCE_COLLECTED == collect.SOURCE_COLLECTED
    assert topics.SOURCE_INTERPRETED == sources.SOURCE_INTERPRETED
    assert topics.REVIEW_CREATED == sources.REVIEW_CREATED
    assert topics.REVIEW_DECIDED == reviews.REVIEW_DECIDED
    assert topics.REVIEW_APPLIED == reviews.REVIEW_APPLIED
    assert topics.NOT_YET_PUBLISHED <= set(topics.TOPICS)


def published_topics(tree: ast.Module) -> set[str]:
    """Topics a module passes to ``publish(...)``: a string literal, or a name
    bound to one at module level (``X = "topic"``, ``from ... import X``)."""
    bound: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign | ast.AnnAssign) and isinstance(
            node.value, ast.Constant
        ):
            if isinstance(node.value.value, str):
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                for target in targets:
                    if isinstance(target, ast.Name):
                        bound[target.id] = node.value.value
        if isinstance(node, ast.ImportFrom) and node.module == "weaver.events.topics":
            for alias in node.names:
                value = getattr(topics, alias.name, None)
                if isinstance(value, str):
                    bound[alias.asname or alias.name] = value
    found: set[str] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and node.args):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name != "publish":
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            found.add(first.value)
        elif isinstance(first, ast.Name) and first.id in bound:
            found.add(bound[first.id])
        elif isinstance(first, ast.Attribute):
            value = getattr(topics, first.attr, None)
            if isinstance(value, str):
                found.add(value)
    return found


def test_topics_listed_as_unpublished_are_published_nowhere_yet():
    # Once code publishes one, drop it from NOT_YET_PUBLISHED (and the
    # module docstring) in the same change; the web copy follows via topics.json.
    # Subscribers naming a topic (the phone stream's PHONE_TOPICS) do not count.
    package = Path(topics.__file__).resolve().parents[1]
    published: set[str] = set()
    for path in package.rglob("*.py"):
        published |= published_topics(ast.parse(path.read_text()))
    assert published & set(topics.TOPICS) == set(topics.TOPICS) - (
        topics.NOT_YET_PUBLISHED
    )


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
    verdict = get_type_hints(topics.VerdictPayload)
    assert set(verdict) == {"source_id", "revision", "action"}
    assert verdict["action"] == get_type_hints(Verdict)["action"]
