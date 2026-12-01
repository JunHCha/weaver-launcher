"""Durable journal for summary drafts and review decisions (``summary_*``).

The journal lives in PostgreSQL. Each method is its own transaction (or joins
a Unit of Work); writes hold the ``summary`` store lock. A review row is
``RECEIVED`` once the person's Verdict is recorded and ``APPLIED`` once its
dictionary entries, Fabric Threads and summary were written in the same Unit
of Work as the row (``weaver.work.reviews``); nothing is half applied.
"""

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import TypeAdapter

from weaver.db.conn import Conn
from weaver.db.database import Database, UnitOfWork
from weaver.db.store import Store, storable
from weaver.schema import ReviewPackage
from weaver.schema.models import Timestamp

logger = logging.getLogger(__name__)

type Stage = Literal["RECEIVED", "APPLIED"]


@dataclass(frozen=True)
class SourceReference:
    occurred_at: datetime
    is_fallback: bool = False


@dataclass(frozen=True)
class ReviewRecord:
    """A received Verdict and what applying it wrote (serialized ``Prepared``:
    only the reception time while ``RECEIVED``)."""

    package_id: str
    revision: int
    verdict: str
    prepared: str
    stage: Stage


@dataclass(frozen=True)
class AppliedReview:
    """An applied review joined with its package."""

    package_id: str
    package: str
    script: str
    verdict: str
    prepared: str


class SpinnerSources(Protocol):
    """Spinner's recorded Sources (``weaver.spinner.pipeline.SpinnerResults``)."""

    def sources_for(self, source_id: str) -> list[str]: ...


def _review(row: Mapping[str, Any]) -> ReviewRecord:
    return ReviewRecord(
        str(row["id"]),
        int(row["revision"]),
        str(row["verdict"]),
        str(row["prepared"]),
        "APPLIED" if row["stage"] == "APPLIED" else "RECEIVED",
    )


class SummaryJournal(Store):
    """Packages, review decisions and their bookkeeping rows."""

    lock_name = "summary"

    # ---- packages --------------------------------------------------------------

    def save_package(
        self,
        package: ReviewPackage,
        script: str,
        contact_name: str | None = None,
        *,
        source_occurred_at: datetime | None = None,
        source_time_is_fallback: bool = False,
    ) -> None:
        """Persist an immutable revision, rejecting conflicting snapshots."""
        script = storable(script)
        with self._write() as conn:
            if source_occurred_at is not None:
                timestamp = TypeAdapter(Timestamp).validate_python(source_occurred_at)
                row = conn.execute(
                    "SELECT occurred_at, is_fallback FROM summary_source_time"
                    " WHERE id=%s",
                    (package.package_id,),
                ).fetchone()
                if row and (
                    datetime.fromisoformat(row["occurred_at"]) != timestamp
                    or row["is_fallback"] != source_time_is_fallback
                ):
                    raise ValueError("conflicting source reference time")
                conn.execute(
                    "INSERT INTO summary_source_time (id, occurred_at, is_fallback)"
                    " VALUES (%s, %s, %s) ON CONFLICT (id) DO NOTHING",
                    (
                        package.package_id,
                        timestamp.isoformat(),
                        source_time_is_fallback,
                    ),
                )
            if contact_name:
                conn.execute(
                    "INSERT INTO summary_contact (id, name) VALUES (%s, %s)"
                    " ON CONFLICT (id) DO NOTHING",
                    (package.package_id, storable(contact_name)),
                )
            row = conn.execute(
                "SELECT package, script FROM summary_package"
                " WHERE id=%s AND revision=%s",
                (package.package_id, package.revision),
            ).fetchone()
            if row is not None and (
                ReviewPackage.model_validate_json(row["package"]) != package
                or row["script"] != script
            ):
                raise ValueError("conflicting package revision")
            conn.execute(
                "INSERT INTO summary_package (id, revision, package, script,"
                " created_at) VALUES (%s, %s, %s, %s, %s)"
                " ON CONFLICT (id, revision) DO NOTHING",
                (
                    package.package_id,
                    package.revision,
                    package.model_dump_json(),
                    script,
                    self.clock(),
                ),
            )

    def link_summary_call(self, package_id: str, revision: int, job_id: int) -> None:
        """Record on the revision the summary call that drafted it: the newest
        successful summary call of ``job_id`` (for a batch member, the batch
        job's one call). Nothing is recorded when the job made none."""
        with self._write() as conn:
            conn.execute(
                "UPDATE summary_package SET llm_call_id = (SELECT max(id)"
                " FROM llm_call WHERE job_id = %s AND stage = 'summarize'"
                " AND outcome = 'succeeded'"
                " AND purpose IN ('loom.summary', 'loom.summary_batch'))"
                " WHERE id = %s AND revision = %s AND llm_call_id IS NULL",
                (job_id, package_id, revision),
            )

    def load_package(self, package_id: str, revision: int) -> tuple[ReviewPackage, str]:
        """Load the exact draft and Script after a restart."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT package, script FROM summary_package"
                " WHERE id=%s AND revision=%s",
                (package_id, revision),
            ).fetchone()
        if row is None:
            raise ValueError("unknown package revision")
        return ReviewPackage.model_validate_json(row["package"]), str(row["script"])

    def latest_revision(self, package_id: str) -> int | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT max(revision) AS revision FROM summary_package WHERE id=%s",
                (package_id,),
            ).fetchone()
        return None if row is None or row["revision"] is None else int(row["revision"])

    def first_revisions(self) -> list[ReviewPackage]:
        """Revision 1 of every package, in the order they were saved."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT package FROM summary_package WHERE revision=1 ORDER BY row_id"
            ).fetchall()
        return [ReviewPackage.model_validate_json(row["package"]) for row in rows]

    def packages_newest_first(self) -> list[ReviewPackage]:
        """Every package revision, highest revision first."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT package FROM summary_package ORDER BY revision DESC, row_id"
            ).fetchall()
        return [ReviewPackage.model_validate_json(row["package"]) for row in rows]

    def latest_package_for(self, source_id: str) -> ReviewPackage | None:
        """The highest revision of the Source's package (the first package
        saved for it when several exist)."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT package FROM summary_package"
                " WHERE (package::jsonb ->> 'source_id') = %s"
                " ORDER BY revision DESC, row_id LIMIT 1",
                (source_id,),
            ).fetchone()
        return (
            None if row is None else ReviewPackage.model_validate_json(row["package"])
        )

    def package_rows(self) -> list[tuple[int, str]]:
        """(row_id, package JSON) of every revision, unvalidated, in save order.

        For readers that must report damaged rows instead of failing on them.
        """
        with self._read() as conn:
            rows = conn.execute(
                "SELECT row_id, package FROM summary_package ORDER BY row_id"
            ).fetchall()
        return [(int(row["row_id"]), str(row["package"])) for row in rows]

    def open_packages(self) -> list[ReviewPackage]:
        """Latest revision of each package whose review is not yet applied.

        A received (not yet applied) review stays listed, as it always did
        until its side effects were written: the phone's list and its change
        feed drop a review when it is applied (a rejection: at once).
        """
        with self._read() as conn:
            rows = conn.execute(
                "SELECT p.package FROM summary_package p"
                " JOIN (SELECT id, max(revision) AS r FROM summary_package"
                "  GROUP BY id) m ON p.id = m.id AND p.revision = m.r"
                " LEFT JOIN summary_review v"
                "  ON v.id = p.id AND v.revision = p.revision"
                " WHERE v.stage IS NULL OR v.stage != 'APPLIED'"
                ' ORDER BY p.id COLLATE "C"'
            ).fetchall()
        return [ReviewPackage.model_validate_json(row["package"]) for row in rows]

    # ---- optional package metadata ------------------------------------------------

    def contact(self, package_id: str) -> str | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT name FROM summary_contact WHERE id=%s", (package_id,)
            ).fetchone()
        return None if row is None else str(row["name"])

    def source_time(self, package_id: str) -> tuple[str, bool] | None:
        """The recorded Source time (as given) and whether it is a fallback."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT occurred_at, is_fallback FROM summary_source_time WHERE id=%s",
                (package_id,),
            ).fetchone()
        return (
            None if row is None else (str(row["occurred_at"]), bool(row["is_fallback"]))
        )

    # ---- reviews -----------------------------------------------------------------

    def contact_name(self, package_id: str, source_id: str) -> str | None:
        """The package's recorded contact (``SummaryState`` adds Spinner's)."""
        return read_contact_name(self._source, package_id, source_id)

    def review(self, package_id: str, revision: int) -> ReviewRecord | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT id, revision, verdict, prepared, stage FROM summary_review"
                " WHERE id=%s AND revision=%s",
                (package_id, revision),
            ).fetchone()
        return None if row is None else _review(row)

    def reviews(self, stage: Stage) -> list[ReviewRecord]:
        """Reviews at ``stage`` in the order their Verdicts were received."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT id, revision, verdict, prepared, stage FROM summary_review"
                " WHERE stage=%s ORDER BY row_id",
                (stage,),
            ).fetchall()
        return [_review(row) for row in rows]

    def receive_review(
        self, package_id: str, revision: int, verdict: str, prepared: str
    ) -> None:
        """Record a Verdict (stage RECEIVED); ``prepared`` holds its reception time."""
        with self._write() as conn:
            conn.execute(
                "INSERT INTO summary_review (id, revision, verdict, prepared, stage)"
                " VALUES (%s, %s, %s, %s, 'RECEIVED')",
                (package_id, revision, verdict, prepared),
            )

    def forget_received(self, package_id: str, revision: int) -> bool:
        """Drop a RECEIVED Verdict whose revision was replaced before it was
        applied (the phone reviews the new revision); True if one was dropped."""
        with self._write() as conn:
            return (
                conn.execute(
                    "DELETE FROM summary_review WHERE id=%s AND revision=%s"
                    " AND stage='RECEIVED'",
                    (package_id, revision),
                ).rowcount
                > 0
            )

    def record_applied(
        self, package_id: str, revision: int, verdict: str, prepared: str
    ) -> None:
        """Mark a review APPLIED with what applying it wrote (inserting the row
        when the Verdict was never received separately, as a rejection)."""
        with self._write() as conn:
            conn.execute(
                "INSERT INTO summary_review (id, revision, verdict, prepared, stage)"
                " VALUES (%s, %s, %s, %s, 'APPLIED') ON CONFLICT (id, revision)"
                " DO UPDATE SET prepared=excluded.prepared, stage='APPLIED'"
                " WHERE summary_review.stage = 'RECEIVED'"
                " AND summary_review.verdict = excluded.verdict",
                (package_id, revision, verdict, prepared),
            )

    def link_apply(self, package_id: str, revision: int, job_id: int) -> None:
        """Record on an applied review the ``review.apply`` job that applied it
        and that job's newest successful extraction call (``approve`` stage)."""
        with self._write() as conn:
            conn.execute(
                "UPDATE summary_review SET apply_job_id = %s,"
                " apply_llm_call_id = (SELECT max(id) FROM llm_call"
                "  WHERE job_id = %s AND stage = 'approve'"
                "  AND outcome = 'succeeded')"
                " WHERE id = %s AND revision = %s AND stage = 'APPLIED'",
                (job_id, job_id, package_id, revision),
            )

    def review_received(self, source_id: str) -> bool:
        """True once a Verdict was accepted for any package of this Source."""
        with self._read() as conn:
            return _review_received(conn, source_id)

    def approved_packages(self) -> list[ReviewPackage]:
        """Packages of received or applied reviews whose Verdict approves or
        edits them. Only those packages are parsed: a damaged rejected
        package is ignored, a damaged approved one (or Verdict) raises."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT p.package, r.verdict FROM summary_package p"
                " JOIN summary_review r ON p.id=r.id AND p.revision=r.revision"
                " WHERE r.stage IN ('RECEIVED', 'APPLIED') ORDER BY r.row_id"
            ).fetchall()
        return [
            ReviewPackage.model_validate_json(row["package"])
            for row in rows
            if json.loads(row["verdict"]).get("action") in ("approve", "edit")
        ]

    def applied_reviews(self) -> list[AppliedReview]:
        """Applied reviews with their packages, highest revision first."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT p.id, p.package, p.script, r.verdict, r.prepared"
                " FROM summary_package p JOIN summary_review r"
                " ON p.id=r.id AND p.revision=r.revision WHERE r.stage='APPLIED'"
                ' ORDER BY p.revision DESC, p.id COLLATE "C"'
            ).fetchall()
        return [
            AppliedReview(
                str(row["id"]),
                str(row["package"]),
                str(row["script"]),
                str(row["verdict"]),
                str(row["prepared"]),
            )
            for row in rows
        ]

    # ---- supersession -------------------------------------------------------------

    def superseded_sources(self) -> dict[str, str]:
        """Source ID -> the Source that replaced its pending review (persistent)."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT source_id, by_source_id FROM summary_superseded_source"
                " ORDER BY row_id"
            ).fetchall()
        return {str(row["source_id"]): str(row["by_source_id"]) for row in rows}

    def _supersede(self, source_id: str, by_source_id: str) -> bool:
        with self._write() as conn:
            if _review_received(conn, source_id):
                return False
            conn.execute(
                "INSERT INTO summary_superseded_source (source_id, by_source_id)"
                " VALUES (%s, %s) ON CONFLICT (source_id) DO NOTHING",
                (source_id, by_source_id),
            )
        return True

    def fingerprint_rows(self) -> list[tuple[object, ...]]:
        """Every journal row at one point in time."""
        tables = (
            ("summary_package", "id, revision, package, script", "id, revision"),
            ("summary_source_time", "id, occurred_at, is_fallback", "id"),
            ("summary_contact", "id, name", "id"),
            (
                "summary_review",
                "id, revision, verdict, prepared, stage",
                "id, revision",
            ),
            ("summary_superseded_source", "source_id, by_source_id", "source_id"),
        )
        result: list[tuple[object, ...]] = []
        with self._snapshot() as conn:
            for table, columns, key in tables:
                order = ", ".join(
                    column if column == "revision" else f'{column} COLLATE "C"'
                    for column in key.split(", ")
                )
                result.extend(
                    (table, *row.values())
                    for row in conn.execute(
                        f"SELECT {columns} FROM {table} ORDER BY {order}"
                    ).fetchall()
                )
        return result


def _review_received(conn: Conn, source_id: str) -> bool:
    rows = conn.execute(
        "SELECT p.package FROM summary_package p JOIN summary_review r"
        " ON r.id=p.id AND r.revision=p.revision"
    ).fetchall()
    return any(
        ReviewPackage.model_validate_json(row["package"]).source_id == source_id
        for row in rows
    )


class SummaryState(SummaryJournal):
    """The journal with the Spinner fallbacks of legacy packages.

    ``spinner`` lets legacy packages recover the archived hint and source time
    that Spinner recorded; ``None`` consults only this journal. ``root`` (the
    state directory) is created when given, as it always was.
    """

    def __init__(
        self,
        source: Database | UnitOfWork,
        root: Path | None = None,
        *,
        spinner: SpinnerSources | None,
    ) -> None:
        super().__init__(source)
        if root is not None:
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.spinner = spinner

    def supersede(self, source_id: str, by_source_id: str) -> bool:
        """Take a not-yet-decided review out of the waiting list.

        Refused (False) once a Verdict was received, so an approved or in-flight
        review is never replaced. Idempotent; the Source, its package and the
        archive stay untouched. The check and the write share one transaction
        under the ``summary`` lock, as recording a Verdict does.
        """
        return self._supersede(source_id, by_source_id)

    def contact_name(self, package_id: str, source_id: str) -> str | None:
        return read_contact_name(
            self._source, package_id, source_id, spinner=self.spinner
        )

    def source_reference(self, package: ReviewPackage) -> "SourceReference":
        return read_source_reference(self._source, package, spinner=self.spinner)


def read_contact_name(
    source: Database | UnitOfWork,
    package_id: str,
    source_id: str,
    *,
    spinner: SpinnerSources | None = None,
) -> str | None:
    """Read optional metadata; legacy packages can recover Spinner's archived hint."""
    stored = SummaryJournal(source).contact(package_id)
    if stored:
        return stored
    if spinner is None:
        return None
    for raw in spinner.sources_for(source_id):
        value = json.loads(raw)
        counterpart = value.get("hints", {}).get("counterpart")
        if isinstance(counterpart, str) and counterpart.strip():
            return counterpart
    return None


def read_source_reference(
    source: Database | UnitOfWork,
    package: ReviewPackage,
    *,
    spinner: SpinnerSources | None = None,
) -> SourceReference:
    """Recover immutable source time, never the current processing clock.

    Source metadata in Spinner retains captured_at when occurrence is unknown.
    Old/imported packages without Source metadata use their earliest stage time.
    """
    stored = SummaryJournal(source).source_time(package.package_id)
    if stored is not None:
        return SourceReference(
            TypeAdapter(Timestamp).validate_python(stored[0]), stored[1]
        )
    if spinner is not None:
        for raw in spinner.sources_for(package.source_id):
            value = json.loads(raw)
            timestamp = value.get("occurred_at") or value.get("captured_at")
            if timestamp is not None:
                return SourceReference(
                    TypeAdapter(Timestamp).validate_python(timestamp),
                    value.get("occurred_at") is None,
                )
    if not package.stage_times:
        raise ValueError("missing source reference time")
    logger.warning("using estimated source time from review stages")
    return SourceReference(min(package.stage_times.values()), True)


def read_source_occurred_at(
    source: Database | UnitOfWork,
    package: ReviewPackage,
    *,
    spinner: SpinnerSources | None = None,
) -> datetime:
    """Compatibility accessor for callers that only need the timestamp."""
    return read_source_reference(source, package, spinner=spinner).occurred_at
