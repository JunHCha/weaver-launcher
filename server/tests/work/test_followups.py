"""What follows a Fabric change, and alerts only for new approvals.

Every Unit of Work that writes the Fabric registers ``wiki.compile`` and
``action.derive`` before it commits (once while they are unfinished), whoever
wrote it; a unit that rolls back registers nothing. Schedule change alerts are
detected by the ``alert.detect`` job an approval registers, for that package
only: approvals committed before (such as those brought over from the old
server) never alert again when the new worker starts. That job is the only
registration an approval makes, so a detection that keeps failing for hours
is still retried until it alerts, once.
"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from weaver.alert import AlertHistory
from weaver.fabric import FabricStore
from weaver.loom.summary_review import Prepared
from weaver.loom.summary_state import SummaryJournal
from weaver.schema import ReviewPackage, ThreadDraft
from weaver.work.followups import (
    ACTION_DERIVE,
    ALERT_DETECT,
    WIKI_COMPILE,
    enqueue_alerts,
    install_followups,
)

from .helpers import rig

SEOUL = ZoneInfo("Asia/Seoul")
SRC1 = "src_01ARZ3NDEKTSV4RRFFQ69G5FA1"
SRC2 = "src_01ARZ3NDEKTSV4RRFFQ69G5FA2"


def queued(database):
    with database.connection() as conn:
        rows = conn.execute(
            "SELECT kind FROM job WHERE state = 'queued' ORDER BY id"
        ).fetchall()
    return [row["kind"] for row in rows]


def draft(key, *, start=None, source="src_01ARZ3NDEKTSV4RRFFQ69G5FAV"):
    when = datetime(2026, 1, 1, 9, tzinfo=SEOUL)
    return ThreadDraft(
        thread_id=key,
        kind="일정" if start else "기록",
        content="주간 회의" if start else key,
        occurred_at=when,
        recorded_at=when,
        tags=["홍길동"],
        field="schedule" if start else None,
        value={"start": start.isoformat(), "end": None, "timezone": "Asia/Seoul"}
        if start
        else None,
        source_id=source,
        actor="ai_approved",
        direction=None,
        resolves=None,
        retracts=None,
        correction=None,
    )


def test_every_fabric_write_registers_the_wiki_and_actions_once(database):
    install_followups(database)
    FabricStore(database).append([draft("thr_1")])
    with database.uow() as uow:
        FabricStore(uow).append([draft("thr_2")])
    assert queued(database) == [WIKI_COMPILE, ACTION_DERIVE]


def test_a_rolled_back_fabric_write_registers_nothing(database):
    install_followups(database)
    with pytest.raises(RuntimeError), database.uow() as uow:
        FabricStore(uow).append([draft("thr_1")])
        raise RuntimeError("the unit fails after the write")
    assert queued(database) == []


def test_a_unit_without_a_fabric_write_registers_nothing(database):
    install_followups(database)
    SummaryJournal(database).save_package(package("pkg_a", SRC1), "원문")
    assert queued(database) == []


def package(package_id, source_id):
    return ReviewPackage.model_validate(
        {
            "schema_version": 2,
            "package_id": package_id,
            "source_id": source_id,
            "revision": 1,
            "title": "합성 검토",
            "source_text": "합성",
            "source_type": "share_text",
            "draft_body": "합성",
            "questions": [],
            "stage": "검토",
            "stage_times": {"검토": "2026-01-01T00:00:00Z"},
        }
    )


def applied(database, package_id, source_id, thread):
    """An approval as the import brings it over: package, Thread, APPLIED."""
    journal = SummaryJournal(database)
    journal.save_package(package(package_id, source_id), "원문")
    FabricStore(database).append([thread])
    summary = {
        "schema_version": 2,
        "summary_id": "a" * 63 + package_id[-1],
        "source_id": source_id,
        "script": "원문",
        "body": "요약",
        "replaces": None,
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    prepared = Prepared.model_validate({"summary": summary, "threads": [thread]})
    journal.record_applied(
        package_id,
        1,
        '{"action": "approve"}',
        prepared.model_dump_json(),
    )


def test_approvals_before_the_switch_never_alert_again(database, tmp_path):
    database.clock.now = datetime(2026, 1, 1, 12, tzinfo=SEOUL)
    start = datetime(2026, 1, 2, 9, tzinfo=SEOUL)
    applied(database, "pkg_1", SRC1, draft("thr_1", start=start, source=SRC1))
    moved = draft("thr_2", start=start + timedelta(hours=2), source=SRC2)
    applied(database, "pkg_2", SRC2, moved)
    # The new worker starts over this state and runs whatever is ready.
    config, server, llm = rig(database, tmp_path)
    server.drain()
    assert AlertHistory(database).bodies(device_id="phone") == []
    # The same approval made now would alert: the job of its package does.
    with database.uow() as uow:
        enqueue_alerts(uow, "pkg_2")
    server.drain()
    [alert] = AlertHistory(database).bodies(device_id="phone")
    assert alert.package_id == "pkg_2"
    assert ALERT_DETECT not in queued(database)


def test_a_detection_failing_for_hours_still_alerts_once(
    database, tmp_path, monkeypatch
):
    from weaver.alert.detector import ScheduleAlertDetector

    database.clock.now = datetime(2026, 1, 1, 12, tzinfo=SEOUL)
    start = datetime(2026, 1, 2, 9, tzinfo=SEOUL)
    applied(database, "pkg_1", SRC1, draft("thr_1", start=start, source=SRC1))
    moved = draft("thr_2", start=start + timedelta(hours=2), source=SRC2)
    applied(database, "pkg_2", SRC2, moved)
    config, server, llm = rig(database, tmp_path)
    server.drain()
    detect = ScheduleAlertDetector.detect
    failures = []

    def flaky(self, *args, **kwargs):
        if len(failures) < 6:  # twice the queue's default attempts
            failures.append(1)
            raise RuntimeError("synthetic alert store outage")
        return detect(self, *args, **kwargs)

    monkeypatch.setattr(ScheduleAlertDetector, "detect", flaky)
    with database.uow() as uow:
        enqueue_alerts(uow, "pkg_2")
    for _ in range(8):
        server.drain()
        database.clock.advance(seconds=3600)
    server.drain()
    [alert] = AlertHistory(database).bodies(device_id="phone")
    assert alert.package_id == "pkg_2" and len(failures) == 6
