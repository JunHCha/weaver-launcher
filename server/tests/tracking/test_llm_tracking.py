"""Every LLM call is recorded with the prompt version it used, and the gate stops the lane.

A prompt's version is the hash of its body: registering the same body again
keeps one version and its first sighting, editing the body adds a new one. A
call record must name a registered version. The daily cap counts the calls
started within the local day. Closing the LLM gate stops ``llm`` jobs from
being claimed (other lanes keep running), and reopening it requeues the
``llm`` jobs that were held while it was closed.
"""

import hashlib
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg
import pytest

from weaver.tracking.llm import LlmCall, LlmCalls, LlmGate, PromptVersions

T0 = datetime(2026, 11, 30, 0, 0, tzinfo=UTC)
BODY = "Summarize the meeting in Korean.\n"
BODY_HASH = hashlib.sha256(BODY.encode()).hexdigest()


def register(database, body=BODY, **options):
    with database.uow() as uow:
        return PromptVersions(uow.conn, uow.clock).register(
            "loom.summary",
            body,
            path="server/src/weaver/loom/prompts.py",
            symbol="SUMMARY_PROMPT",
            **options,
        )


def call(**fields):
    base = {
        "purpose": "summary",
        "backend": "claude_cli",
        "outcome": "ok",
        "started_at": T0,
    }
    return LlmCall(**(base | fields))


def test_a_prompt_version_is_the_hash_of_its_body(database):
    assert register(database, inputs=["context", "tags", "source"]) == BODY_HASH

    with database.connection() as conn:
        [version] = PromptVersions(conn, database.clock).all()
    assert (version.prompt_id, version.version, version.inputs) == (
        "loom.summary",
        BODY_HASH,
        ["context", "tags", "source"],
    )


def test_registering_an_unchanged_prompt_keeps_its_first_sighting(database, db_clock):
    register(database)
    db_clock.advance(days=1)
    register(database)

    with database.connection() as conn:
        versions = PromptVersions(conn, database.clock).all()
    assert [(v.version, v.first_seen_at) for v in versions] == [(BODY_HASH, T0)]


def test_editing_a_prompt_adds_a_new_version(database, db_clock):
    register(database)
    db_clock.advance(days=1)
    edited = register(database, body=BODY + "Keep it short.\n")

    with database.connection() as conn:
        versions = PromptVersions(conn, database.clock).all()
    assert [v.version for v in versions] == [BODY_HASH, edited]
    assert edited != BODY_HASH


def test_a_call_is_recorded_with_its_source_stage_and_prompt_version(database):
    version = register(database)
    with database.uow() as uow:
        job_id = uow.jobs.enqueue("summarize", lane="llm", source_id="src-1").id
        LlmCalls(uow.conn).record(
            call(
                job_id=job_id,
                source_id="src-1",
                stage="summarize",
                model="sonnet",
                prompt_id="loom.summary",
                prompt_version=version,
                input_tokens=1200,
                output_tokens=300,
                duration_ms=8100,
            )
        )

    with database.connection() as conn:
        [recorded] = LlmCalls(conn).for_source("src-1")
    assert recorded == call(
        job_id=job_id,
        source_id="src-1",
        stage="summarize",
        model="sonnet",
        prompt_id="loom.summary",
        prompt_version=version,
        input_tokens=1200,
        output_tokens=300,
        duration_ms=8100,
    )


def test_a_call_naming_an_unregistered_prompt_version_is_refused(database):
    with pytest.raises(psycopg.errors.ForeignKeyViolation), database.uow() as uow:
        LlmCalls(uow.conn).record(
            call(prompt_id="loom.summary", prompt_version="not-registered")
        )


def test_the_daily_count_uses_the_local_day(database):
    seoul = ZoneInfo("Asia/Seoul")
    with database.uow() as uow:
        calls = LlmCalls(uow.conn)
        # 2026-11-30 in Seoul runs from 11-29 15:00 to 11-30 15:00 UTC.
        for started in ("2026-11-29T14:59", "2026-11-29T15:00", "2026-11-30T14:59"):
            calls.record(call(started_at=datetime.fromisoformat(started + "+00:00")))
        calls.record(call(started_at=datetime(2026, 11, 30, 15, 0, tzinfo=UTC)))

    with database.connection() as conn:
        assert LlmCalls(conn).count_on(date(2026, 11, 30), seoul) == 2


def claim_kinds(database, worker):
    with database.uow() as uow:
        found = uow.jobs.claim(worker)
    return None if found is None else found.kind


def test_a_closed_gate_stops_the_llm_lane_only(database, db_clock):
    resume_at = T0 + timedelta(hours=5)
    with database.uow() as uow:
        uow.jobs.enqueue("summarize", lane="llm")
        uow.jobs.enqueue("digest.build")
        LlmGate(uow.conn, uow.clock).close("usage limit", resume_at=resume_at)

    assert claim_kinds(database, "w1") == "digest.build"
    assert claim_kinds(database, "w2") is None
    with database.connection() as conn:
        status = LlmGate(conn, database.clock).status()
    assert (status.state, status.reason, status.resume_at) == (
        "closed",
        "usage limit",
        resume_at,
    )


def test_reopening_the_gate_requeues_held_llm_jobs(database, db_clock):
    with database.uow() as uow:
        job_id = uow.jobs.enqueue("summarize", lane="llm").id
    with database.uow() as uow:
        uow.jobs.claim("w1")
        uow.jobs.hold(job_id, "w1", "usage limit")
        LlmGate(uow.conn, uow.clock).close("usage limit")
    db_clock.advance(hours=5)

    with database.uow() as uow:
        assert LlmGate(uow.conn, uow.clock).reopen() == 1

    with database.connection() as conn:
        status = LlmGate(conn, database.clock).status()
    assert (status.state, status.reason, status.updated_at) == (
        "open",
        None,
        T0 + timedelta(hours=5),
    )
    assert claim_kinds(database, "w2") == "summarize"
