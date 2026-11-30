"""An approval interrupted at any commit boundary converges on the next apply.

An approval writes, in order and each in its own transaction: the review
decision (PREPARED), the summary archive file, new dictionary entries, the
Fabric Threads, learned corrections, and the APPLIED stage. A process that
dies after any of them leaves a PREPARED review; applying the same Verdict
again finishes it without another model call, appends each fact exactly once
and ends in the same state as an uninterrupted approval.
"""

from pathlib import Path

import pytest

from weaver.context import ContextDictionary
from weaver.fabric import FabricStore, ThreadQuery
from weaver.loom.summary_review import SummaryReview
from weaver.loom.summary_state import SummaryJournal
from weaver.schema import Verdict

from .test_summary_review import NOW, FakeLlm, package


class Crash(BaseException):
    """The process dies here (not an error any caller handles)."""


class CountingLlm(FakeLlm):
    calls = 0

    def generate_json(self, task, system, user, schema):
        type(self).calls += 1
        return super().generate_json(task, system, user, schema)


VERDICT = Verdict(
    schema_version=2,
    package_id="pkg",
    revision=1,
    action="approve",
    answers=["홍길동"],
    edited_body=None,
    feedback=None,
)


def approve(database, root: Path) -> None:
    SummaryReview(
        CountingLlm(),
        ContextDictionary(database, archive=None),
        FabricStore(database),
        root / "archive",
        database=database,
        state_root=root / "state",
    ).approve(package(), "홍길돈 원문", VERDICT, now=NOW)


def outcome(database, root: Path) -> dict[str, object]:
    threads = FabricStore(database).entries(ThreadQuery(include_executions=True))
    entry = ContextDictionary(database, archive=None).resolve("홍길동")
    review = SummaryJournal(database).review("pkg", 1)
    return {
        "threads": [(t.seq, t.thread_id, t.content) for t in threads],
        "entry": None if entry is None else (entry.name, entry.misrecognitions),
        "stage": None if review is None else review.stage,
        "archive": sorted(p.name for p in (root / "archive").rglob("*.json")),
    }


def crash_after(monkeypatch, owner: type, name: str) -> None:
    original = getattr(owner, name)

    def committed_then_died(self, *args, **kwargs):
        original(self, *args, **kwargs)
        monkeypatch.setattr(owner, name, original)
        raise Crash

    monkeypatch.setattr(owner, name, committed_then_died)


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (SummaryJournal, "prepare_review"),
        (ContextDictionary, "add_entry"),
        (FabricStore, "append"),
        (ContextDictionary, "learn"),
        (SummaryJournal, "finish_review"),
    ],
    ids=["prepared", "dictionary", "fabric", "corrections", "applied"],
)
def test_an_interrupted_approval_finishes_once_on_the_next_apply(
    databases, tmp_path, monkeypatch, owner, name
):
    expected_db = databases(tmp_path / "uninterrupted")
    approve(expected_db, tmp_path / "uninterrupted")
    expected = outcome(expected_db, tmp_path / "uninterrupted")

    CountingLlm.calls = 0
    root = tmp_path / "interrupted"
    database = databases(root)
    crash_after(monkeypatch, owner, name)
    with pytest.raises(Crash):
        approve(database, root)
    approve(database, root)
    assert CountingLlm.calls == 1
    assert outcome(database, root) == expected
    assert expected["stage"] == "APPLIED" and len(expected["threads"]) == 1


def test_a_replay_after_the_applied_stage_changes_nothing(databases, tmp_path):
    database = databases(tmp_path)
    approve(database, tmp_path)
    before = outcome(database, tmp_path)
    CountingLlm.calls = 0
    approve(database, tmp_path)
    assert CountingLlm.calls == 0
    assert outcome(database, tmp_path) == before
