"""Review packages and Verdicts over HTTP (``summary_review`` + operations)."""

import hashlib
import json
from dataclasses import dataclass

from pydantic import ValidationError

from weaver.db.database import Database, UnitOfWork
from weaver.loom.summary_state import SummaryJournal, SummaryState
from weaver.schema import ReviewPackage, Verdict
from weaver.work.reviews import (
    locks_for,
    record_verdict,
    verdict_key,
    verdict_operation,
)

from .errors import ApiError
from .store import MobileStore, Operation, canonical, content_hash


def etag(package: ReviewPackage) -> str:
    return '"' + hashlib.sha256(package.model_dump_json().encode()).hexdigest() + '"'


@dataclass(frozen=True)
class ReviewEntry:
    package: ReviewPackage

    @property
    def summary(self) -> dict[str, object]:
        p = self.package
        return {
            "package_id": p.package_id,
            "revision": p.revision,
            "source_id": p.source_id,
            "title": p.title,
            "source_type": p.source_type,
            "stage": p.stage,
            "etag": etag(p),
        }


class ReviewService:
    """Review packages and Verdicts of the phone API.

    ``submit`` records a Verdict in one Unit of Work (``weaver.work.reviews``):
    an approval or edit is queued for the worker's ``review.apply`` (202,
    ``queued``), a rejection is finished in the request (200, ``applied``).
    """

    def __init__(
        self,
        state: SummaryState,
        store: MobileStore,
        *,
        database: Database,
        failure_limit: int = 5,
    ) -> None:
        self.state = state
        self.store = store
        self.database = database
        self.failure_limit = failure_limit

    def open_packages(self) -> list[ReviewPackage]:
        """Latest revision of each package whose review is not yet applied."""
        packages = self.state.open_packages()
        superseded = self.state.superseded_sources()
        # A superseded review leaves the waiting list; the feed turns it into a
        # tombstone exactly like a closed review.
        return [p for p in packages if p.source_id not in superseded]

    def latest_rev(self, package_id: str) -> int | None:
        return self.state.latest_revision(package_id)

    def package(self, package_id: str, revision: int) -> ReviewPackage:
        try:
            return self.state.load_package(package_id, revision)[0]
        except ValueError:
            raise ApiError(404, "package_not_found") from None

    def operation(self, operation_id: str) -> Operation | None:
        """The operation as the phone sees it (a queued approval's job says
        why it waits)."""
        operation = self.store.operation(operation_id)
        if operation is None:
            return None
        return verdict_operation(self.database, operation)

    def submit(
        self,
        device_id: str,
        package_id: str,
        revision: int,
        if_match: str | None,
        raw: bytes,
    ) -> tuple[Operation, bool]:
        """Record one Verdict; return its operation and whether it is new.

        Same ``(package_id, revision)`` and content returns the same operation
        (retry after a lost answer, adopted by a re-paired phone); other content
        is a conflict.
        """
        if len(raw) > 1 << 20:
            raise ApiError(413, "too_large")
        try:
            verdict = Verdict.model_validate_json(raw)
        except ValidationError:
            raise ApiError(422, "invalid_verdict") from None
        if (verdict.package_id, verdict.revision) != (package_id, revision):
            raise ApiError(422, "id_mismatch")
        with self.database.uow() as uow:
            uow.lock_stores(*locks_for(verdict))
            store = MobileStore(uow)
            operation, created = self._record(uow, store, device_id, verdict, if_match)
            current = store.operation(operation.operation_id)
            assert current is not None
        return verdict_operation(self.database, current), created

    def _record(
        self,
        uow: UnitOfWork,
        store: MobileStore,
        device_id: str,
        verdict: Verdict,
        if_match: str | None,
    ) -> tuple[Operation, bool]:
        package_id, revision = verdict.package_id, verdict.revision
        key = verdict_key(package_id, revision)
        digest = content_hash(canonical(verdict.model_dump(mode="json")))
        existing = store.find_operation("verdict", key)
        if existing is not None:
            if existing.content_hash != digest:
                raise ApiError(409, "verdict_conflict")
            return store.adopt(existing, device_id), False
        journal = SummaryJournal(uow)
        latest = journal.latest_revision(package_id)
        if latest is None or revision > latest:
            raise ApiError(404, "package_not_found")
        if revision < latest:
            raise ApiError(412, "stale_revision", extra={"current_revision": latest})
        try:
            package = journal.load_package(package_id, revision)[0]
        except ValueError:
            raise ApiError(404, "package_not_found") from None
        if package.source_id in journal.superseded_sources():
            raise ApiError(409, "review_superseded")
        if if_match is None:
            raise ApiError(428, "if_match_required")
        if if_match != etag(package):
            raise ApiError(412, "etag_mismatch", extra={"current_revision": latest})
        recorded = journal.review(package_id, revision)
        if recorded is not None and json.loads(recorded.verdict) != verdict.model_dump(
            mode="json"
        ):
            # A different decision was already recorded.
            raise ApiError(409, "verdict_conflict")
        operation, created = store.enqueue(
            "verdict",
            device_id,
            key,
            digest,
            package_id,
            revision,
            verdict.model_dump_json(),
        )
        record_verdict(
            uow, package, verdict, operation, failure_limit=self.failure_limit
        )
        return operation, created
