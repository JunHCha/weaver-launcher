"""Option A: only the newest undecided correction of a Space-day stays reviewable.

Synthetic provenance/packages only; no LLM, Webex or user vault.
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from weaver.db.database import Database
from weaver.jobs.worker import Defer
from weaver.loom.summary import Draft
from weaver.loom.summary_state import SummaryState
from weaver.mobile.feed import FeedProducer
from weaver.mobile.reviews import ReviewService
from weaver.mobile.store import MobileStore
from weaver.runtime.summary import SummaryCorrectionLedger
from weaver.schema import ReviewPackage
from weaver.spinner.webex import WebexMessageRef, WebexProvenance, WebexProvenanceStore
from weaver.webex.review_rule import (
    CorrectionCase,
    ReviewEveryCorrection,
    SupersedeUnreviewedCorrections,
)
from weaver.work.sources import SUMMARIZE, SourceWork

from .mobile.helpers import verdict
from .work.helpers import queued_job

NOW = datetime(2026, 11, 20, tzinfo=UTC).isoformat()
DAY = "2026-11-19"


def sid(revision: int, part: int = 0) -> str:
    return f"src_01ARZ3NDEKTSV4RRFFQ69G5F{revision}{part}"


def provenance(revision: int, messages: list[str], *, part: int = 0, space="S"):
    return WebexProvenance(
        source_id=sid(revision, part),
        sha256="0" * 64,
        instance_id="i",
        space_id=space,
        day=DAY,
        part=part,
        revision=revision,
        messages=[
            WebexMessageRef(message_id=m, segment_id=f"s{n}")
            for n, m in enumerate(messages, 1)
        ],
    )


def package(source_id: str) -> ReviewPackage:
    return ReviewPackage.model_validate(
        {
            "schema_version": 2,
            "package_id": "pkg_" + source_id,
            "source_id": source_id,
            "revision": 1,
            "title": "합성",
            "source_text": "본문",
            "source_type": "webex",
            "draft_body": "초안",
            "questions": [],
            "stage": "검토",
            "stage_times": {"검토": NOW},
        }
    )


class World:
    def __init__(self, root: Path, database: Database) -> None:
        self.root = root
        self.database = database
        self.state = SummaryState(database, root / "state", spinner=None)
        self.webex = WebexProvenanceStore(database)
        self.store = MobileStore(database)
        self.reviews = ReviewService(self.state, self.store, database=database)
        self.feed = FeedProducer(self.store, self.reviews, None, lambda: 0)

    def add(self, value: WebexProvenance, *, packaged: bool = True) -> None:
        self.webex.save(value)
        if packaged:
            self.state.save_package(package(value.source_id), "script")

    def decide(self, source: WebexProvenance):
        rule = SupersedeUnreviewedCorrections(
            SummaryCorrectionLedger(self.webex, self.state)
        )
        return rule.decide(
            CorrectionCase(
                source.source_id,
                source.space_id,
                source.day,
                source.part,
                source.revision,
                None,
            )
        )

    def waiting(self) -> set[str]:
        return {p.source_id for p in self.reviews.open_packages()}

    def verdict_received(self, source_id: str) -> None:
        self.state.receive_review("pkg_" + source_id, 1, "{}", "{}")


@pytest.fixture
def world(tmp_path: Path, database: Database) -> World:
    return World(tmp_path, database)


def work(world: World, drafts: object = None) -> SourceWork:
    source = SimpleNamespace(
        channel="webex",
        hints=SimpleNamespace(counterpart=None),
        occurred_at=None,
        captured_at=datetime(2026, 11, 20, tzinfo=UTC),
    )
    return SourceWork(
        world.database,
        SimpleNamespace(  # type: ignore[arg-type]
            get=lambda sid: SimpleNamespace(source_id=sid, **vars(source))
        ),
        SimpleNamespace(spin=lambda source: SimpleNamespace(text="t")),  # type: ignore[arg-type]
        drafts or SimpleNamespace(state=world.state),  # type: ignore[arg-type]
        world.root,
        "anthropic",
        policy=SimpleNamespace(check=lambda _: None),  # type: ignore[arg-type]
        webex=world.webex,
    )


def run(world: World, value: WebexProvenance):
    """Summarize one correction Source through the real job handler, fake Loom."""
    created: list[str] = []

    class Drafts:
        state = world.state

        def draft(self, source_id, *args, **kwargs):
            created.append(source_id)
            return Draft(package(source_id), "script", None, None, False)

    handler = work(world, Drafts())
    try:
        commit = handler.summarize(
            queued_job(world.database, SUMMARIZE, value.source_id)
        )
    except Defer:
        return "waiting_llm", created
    with world.database.uow() as uow:
        commit(uow)
    return "done", created


def test_default_rule_with_a_journal_is_option_a(world: World) -> None:
    assert isinstance(work(world).correction_rule, SupersedeUnreviewedCorrections)
    baseline = SourceWork(
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        world.root,
        "anthropic",
    )
    assert isinstance(baseline.correction_rule, ReviewEveryCorrection)


def test_two_unreviewed_corrections_leave_only_the_newest_waiting(world: World) -> None:
    original = provenance(0, ["m1", "m2"])
    older = provenance(1, ["m1"])
    newer = provenance(2, ["m1", "m3"])
    world.add(original)
    world.add(older)
    assert world.waiting() == {sid(0), sid(1)}
    world.feed.reconcile()  # the phone already saw both pages
    # The newer correction is processed: its page appears, the older one is retired.
    world.webex.save(newer)
    outcome, created = run(world, newer)
    assert outcome == "done" and created == [sid(2)]
    assert world.waiting() == {sid(0), sid(2)}  # the original is never replaced
    assert world.state.superseded_sources() == {sid(1): sid(2)}
    # Nothing is deleted: package, provenance and Source records remain.
    assert world.state.load_package("pkg_" + sid(1), 1)[0].source_id == sid(1)
    assert world.webex.get(sid(1)) is not None
    # The phone feed turns the retired review into a tombstone.
    world.feed.reconcile()
    assert {
        k[1]: v.op for k, v in world.store.feed_current().items() if k[0] == "review"
    } == {
        "pkg_" + sid(0): "upsert",
        "pkg_" + sid(2): "upsert",
        "pkg_" + sid(1): "tombstone",
    }


def test_every_unreviewed_older_correction_is_retired_not_only_the_first(
    world: World,
) -> None:
    original = provenance(0, ["m1"])
    world.add(original)
    for revision in (1, 2, 3):
        world.add(provenance(revision, ["m1"]))
    assert world.waiting() == {sid(0), sid(1), sid(2), sid(3)}
    newest = provenance(4, ["m1"])
    world.webex.save(newest)
    assert set(world.decide(newest).supersedes) >= {sid(1), sid(2), sid(3)}
    outcome, created = run(world, newest)
    assert (outcome, created) == ("done", [sid(4)])
    assert world.waiting() == {sid(0), sid(4)}
    assert world.state.superseded_sources() == {
        sid(1): sid(4),
        sid(2): sid(4),
        sid(3): sid(4),
    }


def test_older_correction_processed_after_the_newer_one_is_never_reviewed(
    world: World,
) -> None:
    world.add(provenance(2, ["m1"]))
    older = provenance(1, ["m1"])
    world.webex.save(older)
    outcome, created = run(world, older)
    assert (outcome, created) == ("done", [])  # final, no page was created
    assert world.state.superseded_sources() == {sid(1): sid(2)}
    assert run(world, older) == ("done", [])  # idempotent on a retry


def test_a_correction_with_a_received_verdict_is_kept(world: World) -> None:
    older = provenance(1, ["m1"])
    world.add(older)
    world.verdict_received(sid(1))  # approval/review in flight
    newer = provenance(2, ["m1"])
    world.webex.save(newer)
    outcome, created = run(world, newer)
    assert (outcome, created) == ("done", [sid(2)])
    assert world.state.superseded_sources() == {}
    assert sid(1) in world.waiting()  # not PRUNED: it is still undecided
    assert not world.state.supersede(sid(1), sid(2))  # and refuses directly
    assert world.decide(older).action == "review"


def test_original_revision_zero_is_never_superseded(world: World) -> None:
    original = provenance(0, ["m1"])
    world.add(original)
    world.add(provenance(1, ["m1"]))
    assert world.decide(original).action == "review"
    assert not [s for s in world.state.superseded_sources() if s == sid(0)]


def test_superseded_state_survives_a_restart_and_blocks_a_verdict(
    database, world: World, tmp_path: Path
) -> None:
    from weaver.mobile.errors import ApiError

    world.add(provenance(1, ["m1"]))
    world.add(provenance(2, ["m1"]))
    assert world.state.supersede(sid(1), sid(2))
    reopened = World(tmp_path, database)  # new process, same state
    assert reopened.state.superseded_sources() == {sid(1): sid(2)}
    assert reopened.waiting() == {sid(2)}
    with pytest.raises(ApiError) as caught:
        reopened.reviews.submit(
            "dev",
            "pkg_" + sid(1),
            1,
            None,
            json.dumps(verdict("pkg_" + sid(1), 1)).encode(),
        )
    assert (caught.value.status, caught.value.args[0]) == (409, "review_superseded")


def test_a_correction_carrying_other_messages_is_not_dropped(world: World) -> None:
    older = provenance(1, ["m3"])  # a late message that the newer one lacks
    world.add(older)
    newer = provenance(2, ["m1"])
    world.webex.save(newer)
    outcome, created = run(world, newer)
    assert (outcome, created) == ("done", [sid(2)])
    assert world.state.superseded_sources() == {}
    assert world.waiting() == {sid(1), sid(2)}


def test_other_spaces_and_days_and_parts_are_independent(world: World) -> None:
    world.add(provenance(1, ["m1"], space="OTHER"))
    first = provenance(2, ["m1"], part=0)
    second = provenance(2, ["m2"], part=1)  # two parts of the newest revision
    world.add(first)
    world.add(second)
    assert world.decide(first).action == "review"
    assert world.decide(second).action == "review"
    assert world.state.superseded_sources() == {}


def test_a_superseded_review_becomes_a_feed_tombstone(world: World) -> None:
    from weaver.mobile.feed import FeedProducer

    feed = FeedProducer(world.store, world.reviews, None, lambda: 0)
    world.add(provenance(1, ["m1"]))
    world.add(provenance(2, ["m1"]))
    feed.reconcile()
    reviews = lambda: {  # noqa: E731
        k[1]: v.op for k, v in world.store.feed_current().items() if k[0] == "review"
    }
    assert reviews() == {"pkg_" + sid(1): "upsert", "pkg_" + sid(2): "upsert"}
    assert world.state.supersede(sid(1), sid(2))
    feed.reconcile()
    assert reviews() == {"pkg_" + sid(1): "tombstone", "pkg_" + sid(2): "upsert"}
