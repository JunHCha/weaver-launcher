"""An approval interrupted at any boundary converges without a duplicate fact.

Applying an approval has three boundaries: the Verdict is recorded
(``RECEIVED``); the model's extraction is written in one transaction (new
dictionary entries, Fabric Threads, learned corrections, location proposals
and the review ``APPLIED``); then the summary's archive file is written. A
process that dies after the Verdict was recorded, or anywhere inside the one
transaction, leaves no part of the approval: applying it again asks the model
again and ends in the same state as an uninterrupted approval, every fact
appended once. One that dies after the commit, before the file, keeps the
approval and the repair writes the file; an applied approval is never applied
again.
"""

from pathlib import Path

import pytest

import weaver.loom.summary_review as summary_review
from weaver.context import ContextDictionary
from weaver.context.proposals import LocationProposals
from weaver.context.tree import expand
from weaver.fabric import FabricStore, ThreadQuery
from weaver.loom.summary_review import Prepared, SummaryReview, restore_summaries
from weaver.loom.summary_state import SummaryJournal
from weaver.schema import Verdict

from .test_summary_review import NOW, FakeLlm, package


class Crash(BaseException):
    """The process dies here (not an error any caller handles)."""


class CountingLlm(FakeLlm):
    """Tags one fact with an unknown tree path, so a location is proposed."""

    calls = 0

    def generate_json(self, task, system, user, schema):
        type(self).calls += 1
        data = super().generate_json(task, system, user, schema).model_dump()
        data["threads"][0]["tags"] = ["홍길동", "회사/infra/storage/nas"]
        return schema.model_validate(data)


VERDICT = Verdict(
    schema_version=2,
    package_id="pkg",
    revision=1,
    action="approve",
    answers=["홍길동"],
    edited_body=None,
    feedback=None,
)


def review(database, root: Path) -> SummaryReview:
    return SummaryReview(
        CountingLlm(),
        ContextDictionary(database, archive=None),
        FabricStore(database),
        root / "archive",
        database=database,
        location_proposals=LocationProposals(database),
    )


def approve(database, root: Path) -> None:
    review(database, root).approve(package(), "홍길돈 원문", VERDICT, now=NOW)


def prepare(database) -> None:
    ContextDictionary(database, archive=None).sync_tree(
        "회사", expand("회사", ["회사/infra/network/router"])
    )


def outcome(database, root: Path) -> dict[str, object]:
    threads = FabricStore(database).entries(ThreadQuery(include_executions=True))
    entry = ContextDictionary(database, archive=None).resolve("홍길동")
    review = SummaryJournal(database).review("pkg", 1)
    return {
        "threads": [(t.seq, t.thread_id, t.content, tuple(t.tags)) for t in threads],
        "entry": None if entry is None else (entry.name, entry.misrecognitions),
        "stage": None if review is None else review.stage,
        "archive": sorted(p.name for p in (root / "archive").rglob("*.json")),
        "proposals": [
            (p.path, tuple(p.thread_ids), p.status)
            for p in LocationProposals(database).list()
        ],
    }


def expected(databases, tmp_path) -> dict[str, object]:
    database = databases(tmp_path / "uninterrupted")
    prepare(database)
    approve(database, tmp_path / "uninterrupted")
    result = outcome(database, tmp_path / "uninterrupted")
    assert result["stage"] == "APPLIED" and len(result["threads"]) == 1
    assert len(result["proposals"]) == 1 and len(result["archive"]) == 1
    return result


def crash_after(monkeypatch, owner: object, name: str) -> None:
    original = getattr(owner, name)

    def written_then_died(*args, **kwargs):
        original(*args, **kwargs)
        monkeypatch.setattr(owner, name, original)
        raise Crash

    monkeypatch.setattr(owner, name, written_then_died)


def test_a_received_verdict_is_applied_once_after_a_crash(databases, tmp_path):
    reference = expected(databases, tmp_path)
    CountingLlm.calls = 0
    root = tmp_path / "interrupted"
    database = databases(root)
    prepare(database)
    journal = SummaryJournal(database)
    journal.save_package(package(), "홍길돈 원문")
    # The request recorded the Verdict; the process died before applying it.
    journal.receive_review(
        "pkg", 1, VERDICT.model_dump_json(), Prepared(received_at=NOW).model_dump_json()
    )
    assert outcome(database, root)["stage"] == "RECEIVED"
    approve(database, root)
    assert CountingLlm.calls == 1
    assert outcome(database, root) == reference


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (ContextDictionary, "add_entry"),
        (FabricStore, "append"),
        (ContextDictionary, "learn"),
        (LocationProposals, "propose"),
        (SummaryJournal, "record_applied"),
    ],
    ids=["dictionary", "fabric", "corrections", "proposals", "applied"],
)
def test_a_crash_inside_the_approval_leaves_nothing_and_the_retry_converges(
    databases, tmp_path, monkeypatch, owner, name
):
    reference = expected(databases, tmp_path)
    CountingLlm.calls = 0
    root = tmp_path / "interrupted"
    database = databases(root)
    prepare(database)
    crash_after(monkeypatch, owner, name)
    with pytest.raises(Crash):
        approve(database, root)
    left = outcome(database, root)
    assert left["threads"] == [] and left["entry"] is None
    assert left["stage"] is None and left["proposals"] == []
    assert left["archive"] == []  # a rolled-back approval has no summary file
    approve(database, root)
    assert CountingLlm.calls == 2  # the model is asked again
    assert outcome(database, root) == reference


def test_a_crash_after_the_commit_keeps_the_approval_and_repairs_the_file(
    databases, tmp_path, monkeypatch
):
    reference = expected(databases, tmp_path)
    CountingLlm.calls = 0
    root = tmp_path / "interrupted"
    database = databases(root)
    prepare(database)

    def died(*args, **kwargs):
        raise OSError("the process died before the file")

    monkeypatch.setattr(summary_review, "write_summary", died)
    approve(database, root)
    monkeypatch.undo()
    left = outcome(database, root)
    assert left["stage"] == "APPLIED" and left["archive"] == []
    assert restore_summaries(SummaryJournal(database), root / "archive") == 1
    approve(database, root)  # already applied: nothing is asked or written
    assert CountingLlm.calls == 1
    assert outcome(database, root) == reference
    assert restore_summaries(SummaryJournal(database), root / "archive") == 0


def test_a_replay_after_the_approval_changes_nothing(databases, tmp_path):
    database = databases(tmp_path)
    prepare(database)
    approve(database, tmp_path)
    before = outcome(database, tmp_path)
    CountingLlm.calls = 0
    approve(database, tmp_path)
    assert CountingLlm.calls == 0
    assert outcome(database, tmp_path) == before
