"""The pipeline dashboard shows where every Source is, read from the real tables.

``GET /api/pipeline/*`` answers on the web app with the contract's models
(``weaver.web.pipeline_models``, which forbid extra fields): the summary counts
Sources by their newest attempt per stage, verdicts by where they are, jobs and
the LLM gate; the Source list is newest first, filtered on the current attempt
(a retried Source stands at its retry, not at the failure before it), with a
total and cursors that neither skip nor repeat a Source when new ones arrive
between pages; a title is only ever the LLM's, never a draft's first line or a
placeholder; a Source's trace shows each attempt's times, length
and error code, its jobs, its real LLM calls (with whether the prompt version
is the current code's), its batch and its review revisions; a Thread's lineage
goes back through its verdicts and the calls that extracted it, exactly when the
review names it and honestly (``none``, no time) for imported history, and to
Wiki pages only once the Wiki has read the Thread; prompts
list every registered template with its versions. Bodies (the Source's text,
Script, drafts, verdict inputs, the approved summary) leave only through
``/content``, which needs the page's session token and is never cached; the
opened Thread's own record is the one other place its content appears. No
response carries a failure text. Unknown filters, unreadable cursors and limits
out of range are 422.

Real PostgreSQL stores and the real worker; a scripted model at the provider.
"""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from server.tests.harness.loop import decide, open_packages, write_config
from server.tests.work.helpers import advance, rig, send

from weaver.fabric import FabricStore
from weaver.llm.prompts import REGISTRY
from weaver.loom.summary_review import Prepared
from weaver.loom.summary_state import SummaryJournal
from weaver.schema import ReviewPackage, ThreadDraft, Verdict
from weaver.tracking.llm import LlmCall, LlmCalls, LlmGate, PromptVersions
from weaver.tracking.llm import prompt_version_of as version_of
from weaver.tracking.stages import StageRuns
from weaver.web import create_app
from weaver.web import pipeline_models as contract
from weaver.work.reviews import APPLY, apply_key

T0 = datetime(2026, 11, 30, tzinfo=UTC)


def client_for(config, database):
    return TestClient(create_app(config, database), base_url="http://127.0.0.1")


def read(client, path, model, **params):
    response = client.get(path, params=params)
    assert response.status_code == 200, (path, response.text)
    return model.model_validate(response.json())


def page_ids(page):
    return [row.source_id for row in page.items]


@pytest.fixture
def server(database, tmp_path):
    config, worker, llm = rig(database, tmp_path)
    return config, worker, llm, client_for(config, database)


def captured(config, database, count, *, first=1):
    return [
        send(
            config,
            database,
            f"합성 회의 메모 {n}번: 검색 시안을 금요일에 검토하기로 했다.",
            n=n,
        ).source_id
        for n in range(first, first + count)
    ]


# ---- summary ---------------------------------------------------------------------


def test_the_summary_counts_sources_by_their_newest_attempt_and_verdicts_by_place(
    server, database
):
    config, worker, llm, client = server
    captured(config, database, 3)
    worker.drain()
    first, *_ = open_packages(config, database)
    decide(config, database, first)
    worker.drain()

    summary = read(client, "/api/pipeline/summary", contract.PipelineSummary)
    stages = {s.key: s.counts for s in summary.stages}
    assert [s.key for s in summary.stages] == [s.key for s in contract.STAGE_TABLE]
    assert stages["collect"].done == 3
    assert stages["summarize"].done == 3
    assert (stages["review"].waiting, stages["review"].done) == (2, 1)
    assert stages["approve"].done == 1 and stages["fabric"].done == 1
    assert summary.flows.reviews_open == 2
    assert summary.flows.verdicts == contract.VerdictCounts(
        received=0, applying=0, held=0, stopped=0, applied=1
    )
    assert summary.threads_total == 1
    [recent] = summary.recent_threads
    assert recent.source_id == first.source_id and recent.kind == "결정"
    assert summary.gate.state == "open" and summary.gate.reason_code is None
    assert summary.worker.state == "stopped"  # no worker holds the worker lock
    assert summary.jobs.failed_24h == 0


def test_a_closed_gate_shows_its_reason_as_a_code_never_as_a_message(server, database):
    config, worker, llm, client = server
    with database.uow() as uow:
        LlmGate(uow).close("usage_limited", resume_at=uow.clock() + timedelta(hours=1))
    gate = read(client, "/api/pipeline/summary", contract.PipelineSummary).gate
    assert (gate.state, gate.reason_code) == ("closed", "usage_limited")
    assert gate.resume_at is not None
    with database.uow() as uow:
        LlmGate(uow).close("The provider said: GATEMARK quota exhausted")
    response = client.get("/api/pipeline/summary")
    assert response.json()["gate"]["reason_code"] == "unavailable"
    assert "GATEMARK" not in response.text


# ---- the Source list -------------------------------------------------------------


def test_sources_are_listed_newest_first_with_a_total(server, database):
    config, worker, llm, client = server
    ids = captured(config, database, 3)
    page = read(client, "/api/pipeline/sources", contract.SourcePage)
    assert page_ids(page) == ids[::-1]
    assert (page.total, page.next_cursor) == (3, None)
    row = page.items[0]
    assert row.channel == "share_text" and row.captured_at is not None
    assert row.current is not None
    assert (row.current.stage, row.current.state) == ("interpret", "waiting")
    assert row.stages.collect == "done" and row.stages.summarize is None
    assert (row.attempts, row.thread_count, row.llm_calls) == (1, 0, 0)


def test_pages_neither_skip_nor_repeat_when_sources_arrive_between_them(
    server, database
):
    config, worker, llm, client = server
    ids = captured(config, database, 5)
    first = read(client, "/api/pipeline/sources", contract.SourcePage, limit=2)
    assert page_ids(first) == [ids[4], ids[3]] and first.total == 5
    late = captured(config, database, 2, first=6)  # newer than every page
    second = read(
        client,
        "/api/pipeline/sources",
        contract.SourcePage,
        limit=2,
        cursor=first.next_cursor,
    )
    third = read(
        client,
        "/api/pipeline/sources",
        contract.SourcePage,
        limit=2,
        cursor=second.next_cursor,
    )
    assert page_ids(second) == [ids[2], ids[1]]
    assert page_ids(third) == [ids[0]] and third.next_cursor is None
    assert second.total == third.total == 7
    assert set(late).isdisjoint(page_ids(second) + page_ids(third))


def test_filters_match_the_current_stage_and_its_newest_attempt(server, database):
    config, worker, llm, client = server
    waiting, held, failed, retried = captured(config, database, 4)
    with database.uow() as uow:
        stages = StageRuns(uow)
        stages.held(held, "interpret", code="policy_blocked")
        stages.start(failed, "interpret")
        stages.failed(failed, "interpret", code="ValueError")
        stages.start(retried, "interpret")
        stages.failed(retried, "interpret", code="TimeoutError")
        stages.start(retried, "interpret")  # a new attempt runs

    def ids(**params):
        page = read(client, "/api/pipeline/sources", contract.SourcePage, **params)
        assert page.total == len(page.items)
        return set(page_ids(page))

    assert ids(stage="interpret", state=["failed", "held"]) == {held, failed}
    assert ids(state="waiting") == {waiting}
    assert ids(stage="interpret", state="running") == {retried}
    assert ids(stage="collect") == set()  # every Source is past collect
    assert ids(stage="interpret") == {waiting, held, failed, retried}
    blocked = read(
        client, "/api/pipeline/sources", contract.SourcePage, state=["failed", "held"]
    )
    codes = {row.source_id: (row.error_code, row.attempts) for row in blocked.items}
    assert codes == {held: ("policy_blocked", 1), failed: ("ValueError", 1)}


def test_a_retried_source_stands_at_its_retry_not_at_the_stage_that_failed(
    server, database
):
    config, worker, llm, client = server
    retried, stuck = captured(config, database, 2)
    with database.uow() as uow:
        stages = StageRuns(uow)
        for sid in (retried, stuck):
            stages.start(sid, "interpret")
            stages.done(sid, "interpret")
            stages.start(sid, "summarize")
            stages.failed(sid, "summarize", code="TimeoutError")
        # What `weaver sources retry` does: a new interpret attempt, every
        # earlier row kept.
        stages.waiting(retried, "interpret")

    rows = {
        row.source_id: row
        for row in read(client, "/api/pipeline/sources", contract.SourcePage).items
    }
    current = rows[retried].current
    assert current is not None
    assert (current.stage, current.state) == ("interpret", "waiting")
    assert rows[retried].error_code is None
    assert rows[retried].stages.summarize == "failed"  # its history stays
    assert rows[stuck].current is not None
    assert (rows[stuck].current.stage, rows[stuck].current.state) == (
        "summarize",
        "failed",
    )
    failed = read(
        client,
        "/api/pipeline/sources",
        contract.SourcePage,
        stage="summarize",
        state="failed",
    )
    assert page_ids(failed) == [stuck] and failed.total == 1
    summary = read(client, "/api/pipeline/summary", contract.PipelineSummary)
    counts = {s.key: s.counts for s in summary.stages}
    assert counts["summarize"].failed == 1  # the stuck one only, as listed
    assert (counts["interpret"].waiting, counts["interpret"].done) == (1, 1)


def test_worker_last_seen_is_the_heartbeat_of_a_running_job(server, database):
    *_, client = server
    with database.uow() as uow:
        uow.jobs.enqueue("wiki.compile")
        claimed = uow.jobs.claim("seed", kinds=["wiki.compile"])
        assert claimed is not None
    worker = read(client, "/api/pipeline/summary", contract.PipelineSummary).worker
    assert worker.running_jobs == 1 and worker.last_seen_at is not None
    with database.uow() as uow:
        uow.jobs.complete(claimed.id, "seed")
    worker = read(client, "/api/pipeline/summary", contract.PipelineSummary).worker
    assert worker.running_jobs == 0 and worker.last_seen_at is None


@pytest.mark.parametrize(
    "path",
    [
        "/api/pipeline/sources?stage=unknown",
        "/api/pipeline/sources?state=unknown",
        "/api/pipeline/sources?state=failed&state=late",
        "/api/pipeline/sources?cursor=not-a-cursor",
        "/api/pipeline/sources?cursor=djE6MTA",  # a verdict list's cursor
        "/api/pipeline/sources?limit=0",
        "/api/pipeline/sources?limit=201",
        "/api/pipeline/verdicts?state=decided",
        "/api/pipeline/verdicts?cursor=czE6MTA",  # a Source list's cursor
        "/api/pipeline/verdicts?limit=1000",
    ],
)
def test_unknown_filters_unreadable_cursors_and_limits_out_of_range_are_422(
    server, path
):
    *_, client = server
    assert client.get(path).status_code == 422


def test_unknown_sources_prompts_and_threads_are_404(server):
    *_, client = server
    for path in (
        "/api/pipeline/sources/src_unknown",
        "/api/pipeline/prompts/not.a.prompt",
        "/api/pipeline/threads/thr_unknown",
    ):
        assert client.get(path).status_code == 404, path


# ---- a Source's trace -----------------------------------------------------------------


def test_a_trace_shows_each_attempt_with_its_times_length_and_error_code(
    server, database
):
    config, worker, llm, client = server
    [sid] = captured(config, database, 1)
    llm.fail(RuntimeError("FAILMARK connection reset by the provider"))
    worker.drain()
    advance(database, 3600)  # past the retry's backoff
    worker.drain()

    response = client.get(f"/api/pipeline/sources/{sid}")
    assert "FAILMARK" not in response.text
    trace = contract.SourceTrace.model_validate(response.json())
    stages = {s.key: s for s in trace.stages}
    assert [s.key for s in trace.stages] == [s.key for s in contract.STAGE_TABLE]
    first, second = stages["summarize"].attempts
    assert (first.state, first.error_code) == ("failed", "RuntimeError")
    assert (second.state, second.error_code) == ("done", None)
    assert first.duration_ms == 0 and second.started_at > first.finished_at
    assert stages["review"].state == "waiting" and not stages["wiki"].attempts
    summarize = [j for j in trace.jobs if j.kind == "source.summarize"]
    assert [(j.state, j.attempts, j.error_type) for j in summarize] == [
        ("succeeded", 2, None)
    ]
    assert [(c.purpose, c.outcome, c.stage) for c in trace.llm_calls] == [
        ("loom.summary", "backend_error", "summarize"),
        ("loom.summary", "succeeded", "summarize"),
    ]
    assert not trace.source.imported and trace.batch is None
    assert trace.review is not None and trace.review.open
    [revision] = trace.review.revisions
    assert revision.created_at is not None and revision.verdict is None


def test_a_call_says_whether_its_prompt_version_is_the_current_code(server, database):
    config, worker, llm, client = server
    [sid] = captured(config, database, 1)
    spec = next(s for s in REGISTRY if s.prompt_id == "loom.summary")
    current = version_of(spec.template())
    with database.uow() as uow:
        versions = PromptVersions(uow.conn, uow.clock)
        for version in ("0" * 64, current):
            versions.add("loom.summary", version, path=spec.path, symbol=spec.symbol)
        for version in ("0" * 64, current):
            LlmCalls(uow.conn).start(
                LlmCall(
                    purpose="loom.summary",
                    backend="anthropic",
                    outcome="succeeded",
                    started_at=uow.clock(),
                    source_id=sid,
                    stage="summarize",
                    prompt_id="loom.summary",
                    prompt_version=version,
                )
            )
    trace = read(client, f"/api/pipeline/sources/{sid}", contract.SourceTrace)
    assert [c.prompt_current for c in trace.llm_calls] == [False, True]


def test_a_batched_source_points_at_the_batch_call_that_summarized_it(
    database, tmp_path
):
    config, worker, llm = rig(database, tmp_path, backend="claude_cli")
    client = client_for(config, database)
    ids = captured(config, database, 5)
    worker.drain()
    assert len(llm.batches) == 1

    rows = read(client, "/api/pipeline/sources", contract.SourcePage).items
    batched = {row.source_id for row in rows if row.batched}
    [lead] = set(ids) - batched
    member = next(iter(batched))
    trace = read(client, f"/api/pipeline/sources/{member}", contract.SourceTrace)
    assert trace.batch is not None
    assert trace.batch.lead_source_id == lead
    assert sorted(trace.batch.member_source_ids) == sorted(ids)
    [call] = [c for c in trace.llm_calls if c.id == trace.batch.llm_call_id]
    assert (call.purpose, call.source_id) == ("loom.summary_batch", lead)
    lead_trace = read(client, f"/api/pipeline/sources/{lead}", contract.SourceTrace)
    assert lead_trace.batch == trace.batch


# ---- verdicts ------------------------------------------------------------------------


def test_verdicts_are_placed_by_their_review_and_apply_job(server, database):
    config, worker, llm, client = server
    captured(config, database, 5)
    worker.drain()
    applied, received, held, stopped, applying = sorted(
        open_packages(config, database), key=lambda p: p.source_id
    )
    decide(config, database, applied)
    worker.drain()
    for package in (held, stopped, applying, received):
        decide(config, database, package)
    with database.uow() as uow:
        jobs = uow.jobs
        claimed = jobs.claim("w", kinds=[APPLY])
        assert claimed is not None and claimed.source_id == held.source_id
        jobs.hold(claimed.id, "w", reason="policy", detail="synthetic")
        claimed = jobs.claim("w", kinds=[APPLY])
        assert claimed is not None and claimed.source_id == stopped.source_id
        jobs.fail(claimed.id, "w", "RuntimeError: FAILMARK", retry=False)
        claimed = jobs.claim("w", kinds=[APPLY])
        assert claimed is not None and claimed.source_id == applying.source_id

    expected = {
        "applied": applied,
        "received": received,
        "held": held,
        "stopped": stopped,
        "applying": applying,
    }
    for state, package in expected.items():
        page = read(client, "/api/pipeline/verdicts", contract.VerdictPage, state=state)
        [row] = page.items
        assert (row.package_id, row.state, page.total) == (package.package_id, state, 1)
        assert row.received_at is not None and row.operation_id is not None
    stuck = read(client, "/api/pipeline/verdicts", contract.VerdictPage, state="held")
    assert stuck.items[0].hold_reason == "policy"
    done = read(client, "/api/pipeline/verdicts", contract.VerdictPage, state="applied")
    assert done.items[0].applied_at is not None and done.items[0].thread_count == 1
    summary = read(client, "/api/pipeline/summary", contract.PipelineSummary)
    assert summary.flows.verdicts == contract.VerdictCounts(
        received=1, applying=1, held=1, stopped=1, applied=1
    )
    response = client.get("/api/pipeline/verdicts", params={"state": "stopped"})
    assert "FAILMARK" not in response.text
    assert response.json()["items"][0]["job"]["error_type"] == "RuntimeError"


def test_verdict_pages_are_newest_first_and_continue_by_cursor(server, database):
    config, worker, llm, client = server
    captured(config, database, 3)
    worker.drain()
    packages = open_packages(config, database)
    for package in packages:
        decide(config, database, package)
    first = read(client, "/api/pipeline/verdicts", contract.VerdictPage, limit=2)
    rest = read(
        client,
        "/api/pipeline/verdicts",
        contract.VerdictPage,
        limit=2,
        cursor=first.next_cursor,
    )
    order = [row.package_id for row in first.items + rest.items]
    assert order == [p.package_id for p in packages][::-1]
    assert first.total == rest.total == 3 and rest.next_cursor is None


def test_a_verdict_that_cannot_be_read_is_left_out_and_breaks_no_view(server, database):
    config, worker, llm, client = server
    [sid] = captured(config, database, 1)
    worker.drain()
    [package] = open_packages(config, database)
    with database.uow() as uow:
        uow.conn.execute(
            "INSERT INTO summary_review (id, revision, verdict, prepared, stage)"
            " VALUES (%s, %s, 'not json', '{}', 'APPLIED')",
            (package.package_id, package.revision),
        )
    trace = read(client, f"/api/pipeline/sources/{sid}", contract.SourceTrace)
    assert trace.review is not None and not trace.review.open
    [revision] = trace.review.revisions
    assert revision.verdict is None
    page = read(client, "/api/pipeline/verdicts", contract.VerdictPage)
    assert (page.items, page.total) == ([], 0)
    flows = read(client, "/api/pipeline/summary", contract.PipelineSummary).flows
    assert flows.verdicts.applied == 0


# ---- lineage ---------------------------------------------------------------------------


def edges(detail):
    return {(e.from_id, e.to_id, e.kind) for e in detail.lineage.edges}


def kinds(detail):
    return [n.kind for n in detail.lineage.nodes]


def test_an_approved_thread_traces_back_to_its_verdict_and_both_calls(server, database):
    config, worker, llm, client = server
    [sid] = captured(config, database, 1)
    worker.drain()
    [package] = open_packages(config, database)
    decide(config, database, package)
    worker.drain()
    [thread] = read(
        client, "/api/pipeline/summary", contract.PipelineSummary
    ).recent_threads

    detail = read(
        client, f"/api/pipeline/threads/{thread.thread_id}", contract.ThreadDetail
    )
    assert detail.origin == "approval"
    assert detail.confidence == contract.LineageConfidence(
        review="exact", llm_call="exact"
    )
    nodes = {n.id: n for n in detail.lineage.nodes}
    calls = [n for n in detail.lineage.nodes if n.kind == "llm_call"]
    assert [n.label for n in calls] == ["loom.summary", "loom.approve"]
    summary_call, approve_call = (n.id for n in calls)
    pid = package.package_id
    assert edges(detail) == {
        (f"source:{sid}", f"script:{sid}", "interpreted"),
        (f"script:{sid}", summary_call, "summarized"),
        (summary_call, f"package_revision:{pid}:1", "summarized"),
        (f"package_revision:{pid}:1", f"verdict:{pid}:1", "decided"),
        (f"verdict:{pid}:1", approve_call, "extracted"),
        (approve_call, f"thread:{thread.thread_id}", "recorded"),
    }
    verdict = nodes[f"verdict:{pid}:1"]
    assert (verdict.label, verdict.state, verdict.source_id) == ("승인", "applied", sid)
    assert verdict.at is not None and nodes[f"package_revision:{pid}:1"].at is not None
    assert detail.thread.content  # the opened Thread's own record


def seed_review_chain(database, sid):
    """A review edited at revision 1 (with feedback, which made revision 2)
    and approved at revision 2, written by the stores as the applier did."""
    pid = "pkg_" + "c" * 32

    def package(revision):
        return ReviewPackage(
            schema_version=2,
            package_id=pid,
            source_id=sid,
            revision=revision,
            title="합성 검토",
            source_text="합성 원문",
            source_type="share_text",
            draft_body=f"합성 초안 {revision}",
            questions=[],
            stage="검토",
            stage_times={"검토": T0},
        )

    def call(uow, job, stage, purpose):
        return LlmCalls(uow.conn).start(
            LlmCall(
                purpose=purpose,
                backend="anthropic",
                outcome="succeeded",
                started_at=uow.clock(),
                job_id=job,
                source_id=sid,
                stage=stage,
            )
        )

    def applied_job(uow, revision):
        job = uow.jobs.enqueue(
            APPLY, source_id=sid, lane="llm", dedupe_key=apply_key(pid, revision)
        ).id
        claimed = uow.jobs.claim("seed", kinds=[APPLY])
        assert claimed is not None and claimed.id == job
        uow.jobs.complete(job, "seed")
        return job

    threads = [
        ThreadDraft(
            thread_id=f"thr_{n:064d}",
            kind=kind,
            content=f"합성 사실 {n}",
            occurred_at=T0,
            recorded_at=T0,
            tags=[],
            field=None,
            value=None,
            source_id=sid,
            actor="ai_approved",
            direction="받음" if kind == "요청" else None,
            resolves=None,
            retracts=None,
            correction=None,
        )
        for n, kind in ((1, "요청"), (2, "결정"))
    ]
    with database.uow() as uow:
        journal = SummaryJournal(uow)
        summarize = uow.jobs.enqueue("source.summarize", source_id=sid).id
        journal.save_package(package(1), "합성 Script")
        summary_call = call(uow, summarize, "summarize", "loom.summary")
        journal.link_summary_call(pid, 1, summarize)
        first = applied_job(uow, 1)
        edit_call = call(uow, first, "approve", "loom.approve")
        edit = Verdict(
            schema_version=2,
            package_id=pid,
            revision=1,
            action="edit",
            answers=["합성 답변"],
            edited_body="합성 편집",
            feedback="합성 피드백",
        )
        journal.record_applied(
            pid,
            1,
            edit.model_dump_json(),
            Prepared(received_at=T0, package=package(2)).model_dump_json(),
        )
        journal.link_apply(pid, 1, first)
        journal.save_package(package(2), "합성 Script")
        second = applied_job(uow, 2)
        approve_call = call(uow, second, "approve", "loom.approve")
        FabricStore(uow).append(threads)
        approve = edit.model_copy(
            update={"revision": 2, "action": "approve", "edited_body": None}
        )
        journal.record_applied(
            pid,
            2,
            approve.model_dump_json(),
            Prepared(received_at=T0, threads=threads).model_dump_json(),
        )
        journal.link_apply(pid, 2, second)
    return pid, [t.thread_id for t in threads], (summary_call, edit_call, approve_call)


def test_a_thread_of_a_two_revision_review_traces_both_verdicts_exactly(
    server, database
):
    config, worker, llm, client = server
    [sid] = captured(config, database, 1)
    pid, (request, decision), (summary, edit, approve) = seed_review_chain(
        database, sid
    )
    detail = read(client, f"/api/pipeline/threads/{decision}", contract.ThreadDetail)
    assert detail.origin == "approval"
    assert detail.confidence == contract.LineageConfidence(
        review="exact", llm_call="exact"
    )
    rev1, rev2 = f"package_revision:{pid}:1", f"package_revision:{pid}:2"
    v1, v2 = f"verdict:{pid}:1", f"verdict:{pid}:2"
    assert edges(detail) == {
        (f"source:{sid}", f"llm_call:{summary}", "summarized"),
        (f"llm_call:{summary}", rev1, "summarized"),
        (rev1, v1, "decided"),
        (v1, f"llm_call:{edit}", "extracted"),
        (f"llm_call:{edit}", rev2, "revised"),
        (rev2, v2, "decided"),
        (v2, f"llm_call:{approve}", "extracted"),
        (f"llm_call:{approve}", f"thread:{request}", "recorded"),
        (f"llm_call:{approve}", f"thread:{decision}", "recorded"),
    }
    labels = {n.id: n.label for n in detail.lineage.nodes}
    assert (labels[v1], labels[v2], labels[rev2]) == ("편집", "승인", "revision 2")

    trace = read(client, f"/api/pipeline/sources/{sid}", contract.SourceTrace)
    assert trace.review is not None and not trace.review.open
    first, second = trace.review.revisions
    assert first.verdict is not None and first.verdict.edited
    assert first.verdict.has_feedback and first.verdict.received_at is not None
    assert second.verdict is not None and second.verdict.action == "approve"
    assert first.created_at is not None and second.created_at is not None


def test_imported_history_is_traced_without_calls_times_or_jobs(server, database):
    config, worker, llm, client = server
    sid, pid, thread_id = "src_0" + "J" * 25, "pkg_" + "i" * 32, "thr_" + "9" * 64
    draft = ThreadDraft(
        thread_id=thread_id,
        kind="결정",
        content="지난달 합성 결정",
        occurred_at=T0,
        recorded_at=T0,
        tags=[],
        field=None,
        value=None,
        source_id=sid,
        actor="ai_approved",
        direction=None,
        resolves=None,
        retracts=None,
        correction=None,
    )
    package = {
        "schema_version": 2,
        "package_id": pid,
        "source_id": sid,
        "revision": 1,
        "title": "지난달 회의",
        "draft_body": "옛 초안",
        "questions": [],
        "stage": "검토",
        "stage_times": {},
    }
    verdict = {
        "schema_version": 2,
        "package_id": pid,
        "revision": 1,
        "action": "approve",
        "answers": [],
        "edited_body": None,
        "feedback": None,
    }
    # What `weaver db import-sqlite` writes: rows without jobs, start times,
    # reception times or links.
    with database.uow() as uow:
        conn = uow.conn
        conn.execute(
            "INSERT INTO archive_source (source_id, sha256, payload_ref, channel,"
            " source_json) VALUES (%s, %s, 'payloads/x', 'call', '{}')",
            (sid, "f" * 64),
        )
        for stage in ("summarize", "review", "approve", "fabric"):
            conn.execute(
                "INSERT INTO pipeline_stage_run (source_id, stage, attempt, state,"
                " finished_at, updated_at) VALUES (%s, %s, 1, 'done', %s, %s)",
                (sid, stage, T0, T0),
            )
        conn.execute(
            "INSERT INTO summary_package (id, revision, package, script)"
            " VALUES (%s, 1, %s, '옛 Script')",
            (pid, json.dumps(package)),
        )
        conn.execute(
            "INSERT INTO summary_review (id, revision, verdict, prepared, stage)"
            " VALUES (%s, 1, %s, %s, 'APPLIED')",
            (
                pid,
                json.dumps(verdict),
                json.dumps({"threads": [draft.model_dump(mode="json")]}),
            ),
        )
        FabricStore(uow).append([draft])

    trace = read(client, f"/api/pipeline/sources/{sid}", contract.SourceTrace)
    assert trace.source.imported and not trace.jobs and not trace.llm_calls
    assert trace.source.channel == "call" and trace.source.captured_at is None
    [revision] = trace.review.revisions
    assert revision.created_at is None
    assert revision.verdict.received_at is None and revision.verdict.applied_at is None
    detail = read(client, f"/api/pipeline/threads/{thread_id}", contract.ThreadDetail)
    assert detail.origin == "approval"
    assert detail.confidence == contract.LineageConfidence(
        review="exact", llm_call="none"
    )
    assert kinds(detail) == ["source", "package_revision", "verdict", "thread"]
    assert all(n.at is None for n in detail.lineage.nodes if n.kind != "thread")


def test_a_rejection_thread_comes_from_its_verdict_without_a_call(server, database):
    config, worker, llm, client = server
    [sid] = captured(config, database, 1)
    worker.drain()
    [package] = open_packages(config, database)
    decide(config, database, package, action="reject")
    [thread] = read(
        client, "/api/pipeline/summary", contract.PipelineSummary
    ).recent_threads
    detail = read(
        client, f"/api/pipeline/threads/{thread.thread_id}", contract.ThreadDetail
    )
    assert detail.origin == "rejection"
    assert detail.confidence == contract.LineageConfidence(
        review="exact", llm_call="none"
    )
    pid = package.package_id
    assert (f"verdict:{pid}:1", f"thread:{thread.thread_id}", "recorded") in edges(
        detail
    )
    assert "llm_call" not in kinds(detail)[kinds(detail).index("verdict") :]
    verdicts = read(client, "/api/pipeline/verdicts", contract.VerdictPage)
    [row] = verdicts.items
    assert (row.action, row.state, row.job) == ("reject", "applied", None)
    assert row.applied_at == row.received_at is not None


def human(thread_id, **changes):
    data = dict(
        thread_id=thread_id,
        kind="결정",
        content="사람이 쓴 합성 결정",
        occurred_at=T0,
        recorded_at=T0,
        tags=[],
        field=None,
        value=None,
        source_id="src_0" + "H" * 25,
        actor="human",
        direction=None,
        resolves=None,
        retracts=None,
        correction=None,
    )
    return ThreadDraft.model_validate(data | changes)


def test_a_person_s_edit_is_traced_to_the_thread_it_retracts(server, database):
    *_, client = server
    FabricStore(database).append([human("thr_first")])
    FabricStore(database).append([human("thr_second", retracts="thr_first")])
    detail = read(client, "/api/pipeline/threads/thr_second", contract.ThreadDetail)
    assert detail.origin == "human_edit"
    assert detail.confidence == contract.LineageConfidence(review=None, llm_call=None)
    assert edges(detail) == {("thread:thr_second", "thread:thr_first", "retracts")}
    first = read(client, "/api/pipeline/threads/thr_first", contract.ThreadDetail)
    assert edges(first) == edges(detail)


def test_a_thread_s_tags_follow_its_corrections_and_their_retractions(server, database):
    *_, client = server
    correction = {"target": "thr_first", "add": ["합성 추가"], "remove": []}
    FabricStore(database).append(
        [
            human("thr_first", tags=["합성 원래"]),
            human("thr_first_other", tags=["합성 다른"]),
            human("thr_fix", kind="태그정정", correction=correction),
        ]
    )
    detail = read(client, "/api/pipeline/threads/thr_first", contract.ThreadDetail)
    assert detail.thread.tags == ["합성 원래", "합성 추가"]
    assert edges(detail) == {("thread:thr_fix", "thread:thr_first", "retracts")}

    FabricStore(database).append([human("thr_undo", retracts="thr_fix")])
    detail = read(client, "/api/pipeline/threads/thr_first", contract.ThreadDetail)
    assert detail.thread.tags == ["합성 원래"]
    assert edges(detail) == {("thread:thr_fix", "thread:thr_first", "retracts")}


def with_pages(database, sid, *paths):
    """The Source's Wiki pages, as the phone's progress item lists them."""
    pages = [
        {"path": path, "updated_at": T0.isoformat(), "sha256": "a" * 64}
        for path in paths
    ]
    with database.uow() as uow:
        uow.conn.execute(
            "UPDATE pipeline_item SET payload ="
            " jsonb_set(payload::jsonb, '{pages}', %s::jsonb)::text"
            " WHERE source_id = %s",
            (json.dumps(pages), sid),
        )


def wiki_bookmark(database, seq):
    with database.uow() as uow:
        uow.conn.execute(
            "INSERT INTO wiki_compiler_bookmark (scope, seq)"
            " VALUES ('wiki-documents', %s)"
            " ON CONFLICT (scope) DO UPDATE SET seq = excluded.seq",
            (seq,),
        )


def test_only_threads_the_wiki_has_read_are_compiled_into_their_source_s_pages(
    server, database
):
    config, worker, llm, client = server
    [sid] = captured(config, database, 1)
    pid, (request, decision), _ = seed_review_chain(database, sid)
    with_pages(database, sid, "Areas/합성/예산.md")
    page = "wiki_page:Areas/합성/예산.md"

    def compiled():
        detail = read(
            client, f"/api/pipeline/threads/{decision}", contract.ThreadDetail
        )
        return {(f, t) for f, t, kind in edges(detail) if kind == "compiled"}

    assert compiled() == set()  # the Wiki has read nothing yet
    seqs = {
        t.thread_id: t.seq
        for t in read(
            client, f"/api/pipeline/sources/{sid}", contract.SourceTrace
        ).threads
    }
    wiki_bookmark(database, seqs[request])
    assert compiled() == {(f"thread:{request}", page)}
    wiki_bookmark(database, seqs[decision])
    assert compiled() == {(f"thread:{request}", page), (f"thread:{decision}", page)}


def test_an_execution_thread_follows_the_action_of_the_thread_it_executed(
    server, database
):
    *_, client = server
    FabricStore(database).append([human("thr_schedule", kind="기록")])
    FabricStore(database).append(
        [
            human(
                "exe_" + "0" * 32,
                kind="실행",
                actor="system",
                content="calendar.register completed",
                executes="thr_schedule",
                value={
                    "action_id": "act_" + "0" * 32,
                    "action": "calendar.register",
                    "outcome": "completed",
                    "external_id": "synthetic",
                    "error": None,
                },
            )
        ]
    )
    detail = read(
        client, f"/api/pipeline/threads/exe_{'0' * 32}", contract.ThreadDetail
    )
    action = f"action:act_{'0' * 32}"
    assert detail.origin == "execution"
    assert edges(detail) == {
        ("thread:thr_schedule", action, "dispatched"),
        (action, f"thread:exe_{'0' * 32}", "executed"),
    }
    assert {n.label for n in detail.lineage.nodes if n.kind == "action"} == {
        "calendar.register"
    }


# ---- prompts ---------------------------------------------------------------------------


def test_prompts_list_every_registered_prompt_with_its_versions(server, database):
    *_, client = server
    spec = next(s for s in REGISTRY if s.prompt_id == "loom.approve")
    current = version_of(spec.template())
    with database.uow() as uow:
        versions = PromptVersions(uow.conn, uow.clock)
        versions.add("loom.approve", "1" * 64, path=spec.path, symbol=spec.symbol)
        uow.clock.advance(minutes=1)  # type: ignore[attr-defined]
        versions.add("loom.approve", current, path=spec.path, symbol=spec.symbol)
        for version, outcome in (("1" * 64, "timeout"), (current, "succeeded")):
            LlmCalls(uow.conn).start(
                LlmCall(
                    purpose="loom.approve",
                    backend="anthropic",
                    outcome=outcome,
                    started_at=uow.clock(),
                    prompt_id="loom.approve",
                    prompt_version=version,
                    duration_ms=1000,
                )
            )
    listed = read(client, "/api/pipeline/prompts", contract.PromptList)
    assert sorted(p.prompt_id for p in listed.items) == sorted(
        s.prompt_id for s in REGISTRY
    )
    row = next(p for p in listed.items if p.prompt_id == "loom.approve")
    assert (row.stage, row.current_version) == ("approve", current)
    assert [(v.version, v.current, v.calls) for v in row.versions] == [
        (current, True, 1),
        ("1" * 64, False, 1),
    ]
    assert (row.stats.calls, row.stats.failures, row.stats.avg_duration_ms) == (
        2,
        1,
        1000,
    )
    response = client.get("/api/pipeline/prompts/loom.approve")
    assert "\x00" not in response.text
    detail = contract.PromptDetail.model_validate(response.json())
    assert detail.slots == ["dictionary_tag_rules"]
    assert "{{dictionary_tag_rules}}" in detail.template
    assert [c.prompt_current for c in detail.recent_calls] == [True, False]


# ---- the body boundary ------------------------------------------------------------------

SOURCE_MARK = "BODYMARK 합성 원문 표식"
DRAFT_MARK = "DRAFTMARK 합성 요약 초안"


def drafts_with_a_title(llm):
    """The scripted model answers summaries with a title and a marked body
    (a title is shown in lists; the body never is)."""
    answer = llm._call

    def call(task, user, schema):
        result = answer(task, user, schema)
        if task == "loom.summary":
            return result.model_copy(update={"title": "합성 제목", "body": DRAFT_MARK})
        return result

    llm._call = call


def test_bodies_and_failure_texts_leave_only_through_content(server, database):
    config, worker, llm, client = server
    drafts_with_a_title(llm)
    sid = send(config, database, SOURCE_MARK, n=1).source_id
    llm.fail(RuntimeError("FAILMARK connection reset"))
    worker.drain()
    advance(database, 3600)
    worker.drain()
    [package] = open_packages(config, database)
    decide(config, database, package)
    worker.drain()
    trace = read(client, f"/api/pipeline/sources/{sid}", contract.SourceTrace)
    [thread] = trace.threads
    detail = client.get(f"/api/pipeline/threads/{thread.thread_id}").json()
    content_text = detail["thread"]["content"]
    bodies = {
        SOURCE_MARK,  # the Source's text and Script
        DRAFT_MARK,  # the summary draft
        "합성 승인 요약",  # the approved summary
        content_text,  # the Thread's content
        "FAILMARK",  # a failure text
    }
    responses = {
        path: client.get(path).text
        for path in (
            "/api/pipeline/summary",
            "/api/pipeline/sources",
            "/api/pipeline/sources?stage=review&state=done",
            f"/api/pipeline/sources/{sid}",
            "/api/pipeline/prompts",
            "/api/pipeline/prompts/loom.summary",
            "/api/pipeline/verdicts",
        )
    }
    detail_without_record = json.dumps(
        {k: v for k, v in detail.items() if k != "thread"}, ensure_ascii=False
    )
    responses["lineage"] = detail_without_record
    for name, text in responses.items():
        for body in bodies:
            assert body not in text, (name, body)

    token = client.get("/api/session").json()["token"]
    content = client.get(
        f"/api/pipeline/sources/{sid}/content",
        headers={"x-weaver-token": token, "referer": "http://127.0.0.1/pipeline"},
    )
    assert content.status_code == 200
    assert content.headers["cache-control"] == "no-store"
    assert "FAILMARK" not in content.text
    body = contract.SourceContent.model_validate(content.json())
    assert SOURCE_MARK in (body.script or "")
    assert body.revisions[0].draft_body == DRAFT_MARK
    assert trace.source.title == "합성 제목"
    assert body.revisions[0].verdict is not None
    assert body.approved_body is not None and "합성 승인 요약" in body.approved_body


TITLE_MARK = "TITLEMARK 초안 첫 줄"


def test_a_source_without_an_llm_title_has_no_title_rather_than_a_body_line(
    server, database
):
    config, worker, llm, client = server
    answer = llm._call

    def untitled(task, user, schema):
        result = answer(task, user, schema)
        if task == "loom.summary":
            body = f"{TITLE_MARK}\n\n합성 둘째 줄"
            return result.model_copy(update={"title": "", "body": body})
        return result

    llm._call = untitled
    [sid] = captured(config, database, 1)
    before = client.get("/api/pipeline/sources")
    assert before.json()["items"][0]["title"] is None
    assert "수확한 데이터" not in before.text  # the phone item's placeholder

    worker.drain()
    [package] = open_packages(config, database)
    decide(config, database, package)
    worker.drain()
    with database.connection() as conn:
        row = conn.execute(
            "SELECT payload FROM pipeline_item WHERE source_id = %s", (sid,)
        ).fetchone()
    # The phone's item falls back to the draft's first line ...
    assert TITLE_MARK in json.loads(row["payload"])["title"]
    # ... which the dashboard never shows.
    [thread] = read(
        client, f"/api/pipeline/sources/{sid}", contract.SourceTrace
    ).threads
    for path in (
        "/api/pipeline/summary",
        "/api/pipeline/sources",
        f"/api/pipeline/sources/{sid}",
        "/api/pipeline/verdicts",
    ):
        assert TITLE_MARK not in client.get(path).text, path
    assert (
        read(client, "/api/pipeline/sources", contract.SourcePage).items[0].title
        is None
    )
    [verdict] = read(client, "/api/pipeline/verdicts", contract.VerdictPage).items
    assert verdict.title is None
    detail = read(
        client, f"/api/pipeline/threads/{thread.thread_id}", contract.ThreadDetail
    )
    [source] = [n for n in detail.lineage.nodes if n.kind == "source"]
    assert source.label == ""


def test_edited_bodies_feedback_and_answers_leave_only_through_content(
    server, database
):
    config, worker, llm, client = server
    [sid] = captured(config, database, 1)
    pid, thread_ids, _ = seed_review_chain(database, sid)
    bodies = {
        "합성 편집",  # an edit's body
        "합성 피드백",  # feedback
        "합성 답변",  # an answer
        "합성 초안",  # the drafts
        "합성 원문",  # the Source's text in the package
        "합성 Script",
        "합성 사실",  # the Threads' content
    }
    responses = {
        path: client.get(path).text
        for path in (
            "/api/pipeline/summary",
            "/api/pipeline/sources",
            f"/api/pipeline/sources/{sid}",
            "/api/pipeline/verdicts",
            "/api/pipeline/verdicts?state=applied",
        )
    }
    for thread_id in thread_ids:
        detail = client.get(f"/api/pipeline/threads/{thread_id}").json()
        responses[thread_id] = json.dumps(
            {k: v for k, v in detail.items() if k != "thread"}, ensure_ascii=False
        )
    for name, text in responses.items():
        for body in bodies:
            assert body not in text, (name, body)
    verdicts = read(client, "/api/pipeline/verdicts", contract.VerdictPage)
    assert {row.action for row in verdicts.items} == {"edit", "approve"}

    token = client.get("/api/session").json()["token"]
    content = client.get(
        f"/api/pipeline/sources/{sid}/content",
        headers={"x-weaver-token": token, "referer": "http://127.0.0.1/pipeline"},
    )
    first = contract.SourceContent.model_validate(content.json()).revisions[0]
    assert first.verdict is not None
    assert (first.verdict.edited_body, first.verdict.feedback) == (
        "합성 편집",
        "합성 피드백",
    )
    assert first.verdict.answers == ["합성 답변"]


def test_stage_error_codes_and_call_outcomes_never_carry_a_sentence(server, database):
    config, worker, llm, client = server
    [sid] = captured(config, database, 1)
    sentence = "FAILMARK the provider said the quota is gone"
    with database.uow() as uow:
        stages = StageRuns(uow)
        stages.start(sid, "interpret")
        stages.failed(sid, "interpret", code=sentence)
        LlmCalls(uow.conn).start(
            LlmCall(
                purpose="loom.summary",
                backend="anthropic",
                outcome=sentence,
                started_at=uow.clock(),
                source_id=sid,
                stage="summarize",
                prompt_id="loom.summary",
            )
        )
    for path in (
        "/api/pipeline/sources?state=failed",
        f"/api/pipeline/sources/{sid}",
        "/api/pipeline/prompts/loom.summary",
    ):
        assert "FAILMARK" not in client.get(path).text, path
    [row] = read(
        client, "/api/pipeline/sources", contract.SourcePage, state="failed"
    ).items
    assert row.error_code == "error"
    trace = read(client, f"/api/pipeline/sources/{sid}", contract.SourceTrace)
    [call] = trace.llm_calls
    assert call.outcome == "failed"


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"x-weaver-token": "forged", "referer": "http://127.0.0.1/pipeline"},
        {"referer": "http://127.0.0.1/pipeline"},
    ],
)
def test_content_needs_the_page_s_session_token(server, database, headers):
    config, worker, llm, client = server
    [sid] = captured(config, database, 1)
    response = client.get(f"/api/pipeline/sources/{sid}/content", headers=headers)
    assert response.status_code == 403
    assert "합성 회의 메모" not in response.text


def test_content_from_another_origin_is_refused_even_with_the_token(server, database):
    config, worker, llm, client = server
    [sid] = captured(config, database, 1)
    token = client.get("/api/session").json()["token"]
    response = client.get(
        f"/api/pipeline/sources/{sid}/content",
        headers={"x-weaver-token": token, "origin": "http://evil.example"},
    )
    assert response.status_code == 403


def test_the_dashboard_is_served_on_a_fresh_server_without_data(database, tmp_path):
    config = write_config(tmp_path)
    client = client_for(config, database)
    summary = read(client, "/api/pipeline/summary", contract.PipelineSummary)
    assert summary.threads_total == 0 and summary.recent_threads == []
    assert read(client, "/api/pipeline/sources", contract.SourcePage).total == 0
    assert read(client, "/api/pipeline/verdicts", contract.VerdictPage).total == 0
