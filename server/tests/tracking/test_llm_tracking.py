"""Every LLM call is recorded with the prompt version it used, and the gate stops the lane.

A prompt's version is the hash of its body: registering the same body again
keeps one version and its first sighting, editing the body adds a new one. A
call record must name a registered version. The daily cap counts the calls
that took a slot of the caller's local day, except the ones refused for a
limit. The gate backoff counts the rate limits since the last success. Closing the LLM gate stops the jobs that call the
LLM (``llm`` and ``wiki`` lanes) from being claimed while other lanes keep
running. Reopening it requeues the jobs held for the gate, and only those: a
job the LLM policy refused stays held, so a reopened gate never sends input the
policy blocked. Opening or closing the gate is announced once as ``llm.gate``
with the new state only; closing a closed gate again (a later ``resume_at``)
is not a change.
"""

import hashlib
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from weaver.tracking.llm import LlmCall, LlmCalls, LlmGate, PromptVersions, gate_status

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
        LlmCalls(uow.conn).start(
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
        id=recorded.id,
        month="2026-11",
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
        LlmCalls(uow.conn).start(
            call(prompt_id="loom.summary", prompt_version="not-registered")
        )


def test_the_daily_count_is_the_slots_of_the_local_day_not_refused(database):
    with database.uow() as uow:
        calls = LlmCalls(uow.conn)
        for outcome in ("succeeded", "timeout", "pending", "rate_limited"):
            calls.start(call(outcome=outcome, cli_day="2026-11-30"))
        calls.start(call(outcome="usage_limited", cli_day="2026-11-30"))
        calls.start(call(outcome="succeeded", cli_day="2026-12-01"))
        calls.start(call(outcome="succeeded"))  # an API call takes no slot

    with database.connection() as conn:
        assert LlmCalls(conn).cli_calls_on("2026-11-30") == 3
        assert LlmCalls(conn).cli_timeouts_on("2026-11-30") == 1


def test_the_backoff_counts_rate_limits_since_the_last_success(database):
    with database.uow() as uow:
        calls = LlmCalls(uow.conn)
        for outcome in ("rate_limited", "succeeded", "rate_limited", "timeout"):
            calls.start(call(outcome=outcome))
        calls.start(call(outcome="rate_limited"))

    with database.connection() as conn:
        assert LlmCalls(conn).rate_limits_since_success() == 2
    with database.uow() as uow:
        LlmCalls(uow.conn).start(call(outcome="succeeded"))
    with database.connection() as conn:
        assert LlmCalls(conn).rate_limits_since_success() == 0


def claim_kinds(database, worker):
    with database.uow() as uow:
        found = uow.jobs.claim(worker)
    return None if found is None else found.kind


def test_a_closed_gate_stops_the_llm_and_wiki_lanes_only(database, db_clock):
    resume_at = T0 + timedelta(hours=5)
    with database.uow() as uow:
        uow.jobs.enqueue("summarize", lane="llm")
        uow.jobs.enqueue("wiki.compile", lane="wiki")
        uow.jobs.enqueue("digest.build")
        LlmGate(uow).close("usage limit", resume_at=resume_at)

    assert claim_kinds(database, "w1") == "digest.build"
    assert claim_kinds(database, "w2") is None
    with database.connection() as conn:
        status = gate_status(conn)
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
        LlmGate(uow).close("usage limit")
        uow.jobs.hold(job_id, "w1", reason="gate", detail="usage limit")
    db_clock.advance(hours=5)

    with database.uow() as uow:
        assert LlmGate(uow).reopen() == 1

    with database.connection() as conn:
        status = gate_status(conn)
    assert (status.state, status.reason, status.updated_at) == (
        "open",
        None,
        T0 + timedelta(hours=5),
    )
    assert claim_kinds(database, "w2") == "summarize"


def running(database, kind, lane):
    with database.uow() as uow:
        job_id = uow.jobs.enqueue(kind, lane=lane).id
    with database.uow() as uow:
        assert uow.jobs.claim("w1", kinds=[kind]).id == job_id
    return job_id


def hold(database, job_id, reason):
    with database.uow() as uow:
        uow.jobs.hold(job_id, "w1", reason=reason, detail=reason)


def close_gate(database):
    with database.uow() as uow:
        LlmGate(uow).close("usage limit")


def job_state(database, job_id):
    with database.connection() as conn:
        row = conn.execute(
            "SELECT state, hold_reason FROM job WHERE id = %s", (job_id,)
        ).fetchone()
    return row["state"], row["hold_reason"]


def test_reopening_the_gate_never_releases_a_job_the_policy_held(database):
    refused = running(database, "summarize", "llm")
    hold(database, refused, "policy")
    close_gate(database)

    with database.uow() as uow:
        assert LlmGate(uow).reopen() == 0

    assert job_state(database, refused) == ("held", "policy")
    assert claim_kinds(database, "w2") is None


def test_reopening_the_gate_releases_gate_holds_in_every_lane(database):
    summary = running(database, "summarize", "llm")
    wiki = running(database, "wiki.compile", "wiki")
    paused = running(database, "digest.build", "default")
    close_gate(database)
    hold(database, summary, "gate")
    hold(database, wiki, "gate")
    hold(database, paused, "manual")

    with database.uow() as uow:
        assert LlmGate(uow).reopen() == 2

    assert job_state(database, summary) == ("queued", None)
    assert job_state(database, wiki) == ("queued", None)
    assert job_state(database, paused) == ("held", "manual")


def gate_events(database):
    with database.connection() as conn:
        rows = conn.execute(
            "SELECT subject_id, payload FROM outbox_event WHERE topic = 'llm.gate'"
            " ORDER BY seq"
        ).fetchall()
    return [(row["subject_id"], row["payload"]) for row in rows]


def test_opening_and_closing_the_gate_are_announced_once_each(database):
    with database.uow() as uow:
        LlmGate(uow).close("usage limit: GATEMARK provider text")
    with database.uow() as uow:
        LlmGate(uow).close("usage limit", resume_at=T0 + timedelta(hours=1))
    with database.uow() as uow:
        LlmGate(uow).reopen()
    with database.uow() as uow:
        LlmGate(uow).reopen()  # already open

    assert gate_events(database) == [
        (None, {"state": "closed"}),
        (None, {"state": "open"}),
    ]


def test_a_rolled_back_gate_change_is_not_announced(database):
    with pytest.raises(RuntimeError), database.uow() as uow:
        LlmGate(uow).close("usage limit")
        raise RuntimeError("rolled back")

    assert gate_events(database) == []
