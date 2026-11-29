"""Batch output must retain each Source's own context and lineage."""

import json
from pathlib import Path

from pydantic import BaseModel

from weaver.context import ContextDictionary
from weaver.llm.policy import _current
from weaver.loom.summary import DraftResponse, SummaryDrafts
from weaver.loom.summary_batch import BatchSource, generate_batch


class FakeLlm:
    def __init__(self, items: list[dict[str, object]]) -> None:
        self.items = items
        self.calls: list[tuple[str, dict[str, object], frozenset[str]]] = []

    def generate_json[T: BaseModel](
        self, task: str, system: str, user: str, schema: type[T]
    ) -> T:
        provenance = _current.get()
        assert provenance is not None
        self.calls.append((task, json.loads(user), provenance.source_ids))
        return schema.model_validate({"items": self.items})

    def generate_text(self, task: str, system: str, user: str) -> str:
        raise AssertionError("batch should use one structured call")


def item(source_id: str, excerpt: str) -> dict[str, object]:
    return {
        "source_id": source_id,
        "title": "제목",
        "script": "정리",
        "body": "요약",
        "questions": [
            {
                "source_excerpt": excerpt,
                "question": "질문",
                "rationale": "근거",
                "choices": ["가", "나", "다"],
            }
        ],
        "segments": [],
    }


def test_separates_source_context_and_scopes_all_provenance(tmp_path: Path) -> None:
    llm = FakeLlm([item("a", "사과"), item("b", "배")])
    result = generate_batch(
        llm,
        ContextDictionary(tmp_path),
        [BatchSource("a", "사과 원문", "철수"), BatchSource("b", "배 원문", "영희")],
    )
    assert set(result.accepted) == {"a", "b"}
    assert result.failed == frozenset()
    task, payload, provenance = llm.calls[0]
    assert task == "loom.summary_batch"
    assert provenance == frozenset({"a", "b"})
    assert [(s["source_id"], s["contact_name"]) for s in payload["sources"]] == [
        ("a", "철수"),
        ("b", "영희"),
    ]


def test_rejects_cross_source_excerpt_without_discarding_other_item(
    tmp_path: Path,
) -> None:
    llm = FakeLlm([item("a", "배"), item("b", "배")])
    result = generate_batch(
        llm,
        ContextDictionary(tmp_path),
        [BatchSource("a", "사과"), BatchSource("b", "배")],
    )
    assert set(result.accepted) == {"b"}
    assert result.failed == frozenset({"a"})
    assert not result.whole_failure


def test_majority_failure_discards_the_whole_batch(tmp_path: Path) -> None:
    llm = FakeLlm([item("a", "배"), item("b", "사과"), item("c", "귤")])
    result = generate_batch(
        llm,
        ContextDictionary(tmp_path),
        [BatchSource("a", "사과"), BatchSource("b", "배"), BatchSource("c", "귤")],
    )
    assert result.accepted == {}
    assert result.failed == frozenset({"a", "b", "c"})
    assert result.whole_failure


def test_unknown_output_identity_rejects_whole_batch(tmp_path: Path) -> None:
    llm = FakeLlm([item("a", "사과"), item("other", "배")])
    result = generate_batch(
        llm,
        ContextDictionary(tmp_path),
        [BatchSource("a", "사과"), BatchSource("b", "배")],
    )
    assert result.whole_failure
    assert result.failed == frozenset({"a", "b"})


def test_validated_response_uses_existing_review_storage(tmp_path: Path) -> None:
    drafts = SummaryDrafts(
        FakeLlm([]),
        ContextDictionary(tmp_path / "state"),
        tmp_path / "proposals",
        state_root=tmp_path / "state",
    )
    response = DraftResponse.model_validate(item("a", "사과"))
    package, script = drafts.save_response(
        "src_01ARZ3NDEKTSV4RRFFQ69G5FAV",
        "사과 원문",
        response,
        package_id="pkg",
        source_type="share_text",
    )
    assert package.source_text == "사과 원문"
    assert package.questions[0].source_excerpt == "사과"
    assert drafts.state.load_package("pkg", 1) == (package, script)
    assert (tmp_path / "proposals" / "pkg.r1.json").exists()


def test_foreign_segment_is_rejected_for_its_source(tmp_path: Path) -> None:
    from weaver.loom.call import GalaxyCallParser
    from weaver.schema import Source

    raw = json.loads(
        (Path(__file__).parents[3] / "schema/examples/Source.json").read_text()
    )
    raw.update(kind="text", channel="call")
    source = Source.model_validate(raw)
    script = GalaxyCallParser().parse(source, "나  (00:01)\n사과\n")
    first = item(source.source_id, "사과")
    first["segments"] = [{"segment_id": "foreign", "text": "교정"}]
    llm = FakeLlm([first, item("b", "배")])
    result = generate_batch(
        llm,
        ContextDictionary(tmp_path),
        [
            BatchSource(source.source_id, script.text, call=script),
            BatchSource("b", "배"),
        ],
    )
    assert result.failed == frozenset({source.source_id})
    assert set(result.accepted) == {"b"}
