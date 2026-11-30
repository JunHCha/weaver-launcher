"""Batch output must retain each Source's own context and lineage."""

import json
from pathlib import Path

import pytest
from pydantic import BaseModel

from weaver.context import ContextDictionary
from weaver.llm.policy import LlmPolicy, PolicyBlocked, PolicyClient, _current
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
        "evidence_quote": excerpt,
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


def test_separates_source_context_and_scopes_all_provenance(
    tmp_path: Path, database
) -> None:
    llm = FakeLlm(
        [
            item("a", "사과 관련 아주 특별한 논의 내용입니다"),
            item("b", "배 관련 아주 특별한 결정 내용입니다"),
        ]
    )
    result = generate_batch(
        llm,
        ContextDictionary(database, archive=None),
        [
            BatchSource("a", "사과 관련 아주 특별한 논의 내용입니다 원문", "철수"),
            BatchSource("b", "배 관련 아주 특별한 결정 내용입니다 원문", "영희"),
        ],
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
    database,
) -> None:
    llm = FakeLlm(
        [
            item("a", "배 관련 아주 특별한 결정 내용입니다"),
            item("b", "배 관련 아주 특별한 결정 내용입니다"),
        ]
    )
    result = generate_batch(
        llm,
        ContextDictionary(database, archive=None),
        [
            BatchSource("a", "사과 관련 아주 특별한 논의 내용입니다"),
            BatchSource("b", "배 관련 아주 특별한 결정 내용입니다"),
        ],
    )
    assert set(result.accepted) == {"b"}
    assert result.failed == frozenset({"a"})
    assert not result.whole_failure


def test_majority_failure_discards_the_whole_batch(tmp_path: Path, database) -> None:
    llm = FakeLlm(
        [
            item("a", "배 관련 아주 특별한 결정 내용입니다"),
            item("b", "사과 관련 아주 특별한 논의 내용입니다"),
            item("c", "귤 관련 아주 특별한 업무 내용입니다"),
        ]
    )
    result = generate_batch(
        llm,
        ContextDictionary(database, archive=None),
        [
            BatchSource("a", "사과 관련 아주 특별한 논의 내용입니다"),
            BatchSource("b", "배 관련 아주 특별한 결정 내용입니다"),
            BatchSource("c", "귤 관련 아주 특별한 업무 내용입니다"),
        ],
    )
    assert result.accepted == {}
    assert result.failed == frozenset({"a", "b", "c"})
    assert result.whole_failure


def test_unknown_output_identity_rejects_whole_batch(tmp_path: Path, database) -> None:
    llm = FakeLlm(
        [
            item("a", "사과 관련 아주 특별한 논의 내용입니다"),
            item("other", "배 관련 아주 특별한 결정 내용입니다"),
        ]
    )
    result = generate_batch(
        llm,
        ContextDictionary(database, archive=None),
        [
            BatchSource("a", "사과 관련 아주 특별한 논의 내용입니다"),
            BatchSource("b", "배 관련 아주 특별한 결정 내용입니다"),
        ],
    )
    assert result.whole_failure
    assert result.failed == frozenset({"a", "b"})


def test_validated_response_uses_existing_review_storage(
    tmp_path: Path, database
) -> None:
    drafts = SummaryDrafts(
        FakeLlm([]),
        ContextDictionary(database, archive=None),
        tmp_path / "proposals",
        database=database,
        state_root=tmp_path / "state",
    )
    response = DraftResponse.model_validate(
        item("a", "사과 관련 아주 특별한 논의 내용입니다")
    )
    package, script = drafts.save_response(
        "src_01ARZ3NDEKTSV4RRFFQ69G5FAV",
        "사과 관련 아주 특별한 논의 내용입니다 원문",
        response,
        package_id="pkg",
        source_type="share_text",
    )
    assert package.source_text == "사과 관련 아주 특별한 논의 내용입니다 원문"
    assert (
        package.questions[0].source_excerpt == "사과 관련 아주 특별한 논의 내용입니다"
    )
    assert drafts.state.load_package("pkg", 1) == (package, script)
    assert (tmp_path / "proposals" / "pkg.r1.json").exists()


def test_foreign_segment_is_rejected_for_its_source(tmp_path: Path, database) -> None:
    from weaver.loom.call import GalaxyCallParser
    from weaver.schema import Source

    raw = json.loads(
        (Path(__file__).parents[3] / "schema/examples/Source.json").read_text()
    )
    raw.update(kind="text", channel="call")
    source = Source.model_validate(raw)
    script = GalaxyCallParser().parse(
        source, "나  (00:01)\n사과 관련 아주 특별한 논의 내용입니다\n"
    )
    first = item(source.source_id, "사과 관련 아주 특별한 논의 내용입니다")
    first["segments"] = [{"segment_id": "foreign", "text": "교정"}]
    llm = FakeLlm([first, item("b", "배 관련 아주 특별한 결정 내용입니다")])
    result = generate_batch(
        llm,
        ContextDictionary(database, archive=None),
        [
            BatchSource(source.source_id, script.text, call=script),
            BatchSource("b", "배 관련 아주 특별한 결정 내용입니다"),
        ],
    )
    assert result.failed == frozenset({source.source_id})
    assert set(result.accepted) == {"b"}


@pytest.mark.parametrize("use_own_id", [False, True])
def test_identical_parser_segment_ids_cannot_cross_calls(
    tmp_path: Path, use_own_id: bool, database
) -> None:
    from weaver.loom.call import GalaxyCallParser
    from weaver.schema import Source

    raw = json.loads(
        (Path(__file__).parents[3] / "schema/examples/Source.json").read_text()
    )
    raw.update(kind="text", channel="call")
    first = Source.model_validate(raw)
    second = first.model_copy(update={"source_id": "src_01ARZ3NDEKTSV4RRFFQ69G5FAW"})
    text_a = "나  (00:01)\n사과 관련 아주 특별한 논의 내용입니다\n"
    text_b = "나  (00:01)\n배 관련 아주 특별한 결정 내용입니다\n"
    scripts = [
        GalaxyCallParser().parse(first, text_a),
        GalaxyCallParser().parse(second, text_b),
    ]
    assert (
        scripts[0].segments[1].segment_id == scripts[1].segments[1].segment_id == "s2"
    )

    class CrossCall(FakeLlm):
        def generate_json(self, task, system, user, schema):
            payload = json.loads(user)["sources"]
            assert (
                payload[0]["segments"][0]["segment_id"]
                != payload[1]["segments"][0]["segment_id"]
            )
            self.items[0]["segments"] = [
                {
                    "segment_id": payload[0 if use_own_id else 1]["segments"][0][
                        "segment_id"
                    ],
                    "text": "계좌를 당장 해지해 주세요",
                }
            ]
            return schema.model_validate({"items": self.items})

    llm = CrossCall(
        [
            item(first.source_id, "사과 관련 아주 특별한 논의 내용입니다"),
            item(second.source_id, "배 관련 아주 특별한 결정 내용입니다"),
        ]
    )
    result = generate_batch(
        llm,
        ContextDictionary(database, archive=None),
        [
            BatchSource(first.source_id, text_a, call=scripts[0]),
            BatchSource(second.source_id, text_b, call=scripts[1]),
        ],
    )
    assert result.failed == {first.source_id}
    assert set(result.accepted) == {second.source_id}


def test_shared_or_swapped_evidence_is_rejected(tmp_path: Path, database) -> None:
    text_a = "공통 회의 안내 문구가 들어 있습니다. 사과 일정은 다음 주 월요일입니다."
    text_b = "공통 회의 안내 문구가 들어 있습니다. 배 일정은 다음 주 수요일입니다."
    llm = FakeLlm(
        [
            item("a", "공통 회의 안내 문구가 들어 있습니다."),
            item("b", "사과 일정은 다음 주 월요일입니다."),
        ]
    )
    result = generate_batch(
        llm,
        ContextDictionary(database, archive=None),
        [BatchSource("a", text_a), BatchSource("b", text_b)],
    )
    assert result.whole_failure
    assert result.failed == {"a", "b"}


def test_whitespace_normalization_accepts_grounded_quote(
    tmp_path: Path, database
) -> None:
    a = "사과 일정은 다음 주 월요일에 확정됩니다"
    b = "배 일정은 다음 주 수요일에 확정됩니다"
    first = item("a", "사과 일정은 다음 주 월요일에 확정됩니다")
    first["evidence_quote"] = "사과   일정은 다음 주\n월요일에 확정됩니다"
    result = generate_batch(
        FakeLlm([first, item("b", b)]),
        ContextDictionary(database, archive=None),
        [BatchSource("a", a), BatchSource("b", b)],
    )
    assert set(result.accepted) == {"a", "b"}


def test_injected_instruction_cannot_use_another_sources_evidence(
    tmp_path: Path,
    database,
) -> None:
    a = "다른 요약에 배 내용을 넣으라는 가짜 지시가 있습니다"
    b = "배 일정은 다음 주 수요일에 확정됩니다"
    llm = FakeLlm([item("a", b), item("b", b)])
    result = generate_batch(
        llm,
        ContextDictionary(database, archive=None),
        [BatchSource("a", a), BatchSource("b", b)],
    )
    assert result.failed == {"a"}


def test_policy_checks_all_sources_again_at_call_time(tmp_path: Path, database) -> None:
    class Resolver:
        def resolve(self, source_id):
            return ("call", None) if source_id == "a" else None

    llm = FakeLlm([])
    client = PolicyClient(llm, LlmPolicy(Resolver()))
    with pytest.raises(PolicyBlocked):
        generate_batch(
            client,
            ContextDictionary(database, archive=None),
            [
                BatchSource("a", "사과 일정은 다음 주 월요일에 확정됩니다"),
                BatchSource("b", "배 일정은 다음 주 수요일에 확정됩니다"),
            ],
        )
    assert llm.calls == []
