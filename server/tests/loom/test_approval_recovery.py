"""An approval interrupted at any commit boundary converges on the next apply.

An approval writes, in order and each in its own transaction: the review
decision (PREPARED), the summary archive file, new dictionary entries, the
Fabric Threads, learned corrections, location proposals, and the APPLIED stage
with its pending review-file projection. A process that
dies after any of them leaves a PREPARED review; applying the same Verdict
again (with the next projection retry) finishes it without another model
call, appends each fact exactly once and ends in the same state as an
uninterrupted approval.
"""

from pathlib import Path

import pytest

import weaver.loom.summary_review as summary_review
from weaver.context import ContextDictionary
from weaver.context.proposals import LocationProposals
from weaver.context.tree import expand
from weaver.fabric import FabricStore, ThreadQuery
from weaver.loom.summary_review import SummaryReview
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
        state_root=root / "state",
        proposals=root / "proposals",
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
    with database.connection() as conn:
        pending = conn.execute(
            "SELECT id, revision FROM summary_pending_projection"
        ).fetchall()
    return {
        "threads": [(t.seq, t.thread_id, t.content, tuple(t.tags)) for t in threads],
        "entry": None if entry is None else (entry.name, entry.misrecognitions),
        "stage": None if review is None else review.stage,
        "archive": sorted(p.name for p in (root / "archive").rglob("*.json")),
        "proposals": [
            (p.path, tuple(p.thread_ids), p.status)
            for p in LocationProposals(database).list()
        ],
        "pending_projections": [tuple(row.values()) for row in pending],
        "review_files": sorted(p.name for p in (root / "proposals").glob("*")),
    }


def crash_after(monkeypatch, owner: object, name: str) -> None:
    original = getattr(owner, name)

    def committed_then_died(*args, **kwargs):
        original(*args, **kwargs)
        monkeypatch.setattr(owner, name, original)
        raise Crash

    monkeypatch.setattr(owner, name, committed_then_died)


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (SummaryJournal, "prepare_review"),
        (summary_review, "write_json_atomic"),
        (ContextDictionary, "add_entry"),
        (FabricStore, "append"),
        (ContextDictionary, "learn"),
        (LocationProposals, "propose"),
        (SummaryJournal, "finish_review"),
    ],
    ids=[
        "prepared",
        "archive",
        "dictionary",
        "fabric",
        "corrections",
        "proposals",
        "applied",
    ],
)
def test_an_interrupted_approval_finishes_once_on_the_next_apply(
    databases, tmp_path, monkeypatch, owner, name
):
    expected_db = databases(tmp_path / "uninterrupted")
    prepare(expected_db)
    approve(expected_db, tmp_path / "uninterrupted")
    expected = outcome(expected_db, tmp_path / "uninterrupted")

    CountingLlm.calls = 0
    root = tmp_path / "interrupted"
    database = databases(root)
    prepare(database)
    crash_after(monkeypatch, owner, name)
    with pytest.raises(Crash):
        approve(database, root)
    approve(database, root)
    # The runtime's review-projection task retries file projections each tick.
    review(database, root).republish()
    assert CountingLlm.calls == 1
    assert outcome(database, root) == expected
    assert expected["stage"] == "APPLIED" and len(expected["threads"]) == 1
    assert len(expected["proposals"]) == 1 and expected["review_files"]


def test_a_replay_after_the_applied_stage_changes_nothing(databases, tmp_path):
    database = databases(tmp_path)
    prepare(database)
    approve(database, tmp_path)
    before = outcome(database, tmp_path)
    CountingLlm.calls = 0
    approve(database, tmp_path)
    assert CountingLlm.calls == 0
    assert outcome(database, tmp_path) == before
