"""The Wiki is one ``wiki.compile`` job at a time, registered by what changes it.

Every Fabric write (an approval, a rejection, an edit) registers it, so an
approval reaches the Wiki without waiting for the interval schedule; a change
committed during a pass makes the job run the pass once more; a daily
schedule at 00:01 (Wiki timezone) re-renders the date-dependent pages. The
LLM gate holds it like any LLM job. What the old loop kept in memory lives in
the job and in ``llm_call`` now: a Wiki timeout defers it ``interval * 2^n``
(capped at an hour, ``n`` the timeouts in a row), an API backend's rate limit
closes the gate for 5 minutes doubling per rate limit since the last success,
the day's timeout allowance or the CLI's Wiki pause defers it to the next
local midnight, and a page a person is editing defers it to when the page
settles. A summary file an approval's crash left unwritten is written first.
An approved Source's ``wiki`` stage is done only after a pass that wrote the
Wiki: a pass the policy refused or one that left a page a person is editing
unwritten keeps it waiting, and with the Wiki disabled no stage waits at all.
"""

from dataclasses import replace
from datetime import datetime, time, timedelta

import pytest
from server.tests.harness.loop import decide, open_packages
from server.tests.work.helpers import advance, gate, jobs, rig, send, stages

from weaver.fabric import FabricStore
from weaver.jobs.scheduler import Scheduler
from weaver.llm.errors import LlmTimeout, RateLimited, WikiTimeoutBudgetExceeded
from weaver.llm.policy import PolicyBlocked, provenance_scope
from weaver.schema import ThreadDraft
from weaver.tracking.llm import LlmGate
from weaver.work.assemble import schedules
from weaver.work.followups import WIKI_COMPILE, enqueue_wiki
from weaver.work.wiki import next_midnight


class Wiki:
    """``WikiJob`` at its boundary: ``run`` calls ``body`` (default: nothing)."""

    def __init__(self, body=None):
        self.body = body
        self.runs = 0
        self.ready: float | None = None

    def run(self):
        self.runs += 1
        if self.body is not None:
            self.body(self)

    def settles_at(self):
        return self.ready

    def deferred(self):
        return self.ready is not None


def wired(database, tmp_path, body=None, **options):
    config, server, llm = rig(database, tmp_path, **options)
    wiki = Wiki(body)
    server.services.wiki.wiki = wiki
    server.services.reviews.wiki = True  # as with [wiki] enabled
    server.drain()  # the worker start's own registration
    wiki.runs = 0
    return config, server, llm, wiki


def compile_now(database, server):
    with database.uow() as uow:
        enqueue_wiki(uow)
    server.drain()


def wiki_job(database):
    return [j for j in jobs(database, WIKI_COMPILE) if j["state"] != "succeeded"]


def wait(database):
    [job] = wiki_job(database)
    return (job["run_after"] - database.clock()).total_seconds()


def thread(key):
    now = datetime(2026, 1, 1)
    return ThreadDraft(
        thread_id=key,
        kind="기록",
        content=key,
        occurred_at=now.astimezone(),
        recorded_at=now.astimezone(),
        tags=[],
        field=None,
        value=None,
        source_id="src_01ARZ3NDEKTSV4RRFFQ69G5FAV",
        actor="human",
        direction=None,
        resolves=None,
        retracts=None,
        correction=None,
    )


def test_an_approval_reaches_the_wiki_without_waiting_for_the_schedule(
    database, tmp_path
):
    config, server, llm, wiki = wired(database, tmp_path)
    send(config, database)
    server.drain()
    [package] = open_packages(config, database)
    decide(config, database, package)
    server.drain()  # no clock moved: no schedule is due
    assert wiki.runs == 1


def test_a_change_committed_during_a_pass_runs_the_pass_again(database, tmp_path):
    def approval_meanwhile(wiki):
        if wiki.runs == 1:  # e.g. an approval's commit while the pass runs
            FabricStore(database).append([thread("thr_meanwhile")])

    config, server, llm, wiki = wired(database, tmp_path)
    wiki.body = approval_meanwhile
    compile_now(database, server)
    assert wiki.runs == 2
    assert wiki_job(database) == []  # the registration merged into the pass


def test_the_wiki_waits_while_the_gate_is_closed(database, tmp_path):
    config, server, llm, wiki = wired(database, tmp_path)
    with database.uow() as uow:
        LlmGate(uow.conn, uow.clock).close(
            "usage_limited", resume_at=uow.clock() + timedelta(hours=1)
        )
    compile_now(database, server)
    assert wiki.runs == 0
    with database.uow() as uow:
        LlmGate(uow.conn, uow.clock).reopen()
    server.drain()
    assert wiki.runs == 1


def calling(llm, server):
    def body(wiki):
        with provenance_scope(["synthetic"]):
            server.services.llm.generate_text("wiki.compile_batch", "s", "{}")

    return body


def test_wiki_timeouts_back_off_grow_cap_and_reset_on_success(database, tmp_path):
    config, server, llm, wiki = wired(database, tmp_path)
    wiki.body = calling(llm, server)
    llm.fail(*[LlmTimeout()] * 7)
    waits = []
    compile_now(database, server)
    for _ in range(7):
        waits.append(wait(database))
        advance(database, waits[-1])
        server.drain()
    interval = config.wiki.interval_seconds
    assert waits[:3] == [2 * interval, 4 * interval, 8 * interval]
    assert waits[-2:] == [3600, 3600]  # capped at an hour
    assert wiki_job(database) == []  # the 8th pass succeeded
    llm.fail(LlmTimeout())
    compile_now(database, server)
    assert wait(database) == 2 * interval  # the streak starts over


def test_an_api_wiki_rate_limit_closes_the_gate_with_a_growing_wait(database, tmp_path):
    config, server, llm, wiki = wired(database, tmp_path)
    wiki.body = calling(llm, server)
    waits = []
    for _ in range(3):
        llm.fail(RateLimited())
        compile_now(database, server)
        current = gate(database)
        assert (current["state"], current["reason"]) == ("closed", "rate_limited")
        waits.append((current["resume_at"] - database.clock()).total_seconds())
        with database.uow() as uow:
            LlmGate(uow.conn, uow.clock).reopen()
    assert waits == [300, 600, 1200]
    server.drain()  # the held pass succeeds now: the count starts over
    llm.fail(RateLimited())
    compile_now(database, server)
    assert gate(database)["resume_at"] - database.clock() == timedelta(seconds=300)


def test_a_subscription_wiki_rate_limit_closes_the_gate_once(database, tmp_path):
    config, server, llm, wiki = wired(database, tmp_path, backend="claude_cli")
    wiki.body = calling(llm, server)
    llm.fail(RateLimited())
    compile_now(database, server)
    current = gate(database)
    assert current["state"] == "closed"
    assert current["resume_at"] - database.clock() == timedelta(seconds=300)
    [job] = wiki_job(database)
    assert (job["state"], job["hold_reason"]) == ("held", "gate")


def test_the_used_up_timeout_allowance_waits_for_the_next_day(database, tmp_path):
    def paused(wiki):
        raise WikiTimeoutBudgetExceeded()

    config, server, llm, wiki = wired(database, tmp_path, paused)
    compile_now(database, server)
    assert gate(database)["state"] == "open"
    [job] = wiki_job(database)
    assert job["state"] == "queued"
    assert job["run_after"] == next_midnight(database.clock(), None)


def test_the_paused_wiki_does_not_run_until_the_next_day(database, tmp_path):
    config, server, llm, wiki = wired(database, tmp_path)
    server.services.wiki.available = lambda: False
    compile_now(database, server)
    assert wiki.runs == 0
    [job] = wiki_job(database)
    assert job["run_after"] == next_midnight(database.clock(), None)


def test_a_page_being_edited_brings_the_next_pass_forward(database, tmp_path):
    def editing(wiki):
        wiki.ready = (database.clock() + timedelta(seconds=10)).timestamp()

    config, server, llm, wiki = wired(database, tmp_path)
    wiki.body = editing
    compile_now(database, server)
    assert wiki.runs == 1
    assert wait(database) == pytest.approx(10, abs=1)
    advance(database, 11)
    server.drain()
    assert wiki.runs == 2


def test_the_date_change_registers_a_pass_at_one_minute_past_midnight(
    database, tmp_path
):
    from zoneinfo import ZoneInfo

    config, server, llm = rig(
        database,
        tmp_path,
        extra='\n[wiki]\nenabled = true\ntimezone = "Asia/Seoul"\nsettle_seconds = 0\n',
    )
    zone = ZoneInfo("Asia/Seoul")
    [daily] = [
        s
        for s in schedules(config)
        if s.daily_at is not None and s.kind == WIKI_COMPILE
    ]
    assert (daily.daily_at.at, daily.daily_at.zone, daily.lane, daily.dedupe_key) == (
        time(0, 1),
        zone,
        "wiki",
        WIKI_COMPILE,
    )
    database.clock.now = datetime(2026, 12, 1, 23, 59, tzinfo=zone)
    scheduler = Scheduler(database, [replace(daily, name="date-change")])
    scheduler.register()
    assert scheduler.tick() == []
    advance(database, 120)
    [job_id] = scheduler.tick()
    with database.uow() as uow:
        job = uow.jobs.get(job_id)
    assert (job.kind, job.lane) == (WIKI_COMPILE, "wiki")


def test_a_lost_summary_file_is_written_before_the_pass(
    database, tmp_path, monkeypatch
):
    config, server, llm, wiki = wired(database, tmp_path)
    send(config, database)
    server.drain()
    [package] = open_packages(config, database)
    decide(config, database, package)
    with monkeypatch.context() as patch:
        patch.setattr(
            "weaver.loom.summary_review.write_summary",
            lambda *args: (_ for _ in ()).throw(OSError("lost")),
        )
        server.worker.run_once("llm")
    archive = config.archive_root / "summaries"
    assert list(archive.glob("*/*.json")) == []
    server.drain()
    assert len(list(archive.glob("*/*.json"))) == 1 and wiki.runs == 1


def approved(config, database, server):
    """One Source approved and applied; its ``wiki`` stage is then decided."""
    source = send(config, database)
    server.drain()
    [package] = open_packages(config, database)
    decide(config, database, package)
    server.drain()
    return source


def wiki_stage(database, source):
    return dict(stages(database, source.source_id)).get("wiki")


def test_a_pass_the_policy_refused_keeps_the_wiki_stage_waiting(database, tmp_path):
    def refused(wiki):
        raise PolicyBlocked()  # e.g. a page of an excluded Space

    config, server, llm, wiki = wired(database, tmp_path, refused)
    source = approved(config, database, server)
    assert wiki.runs == 1 and wiki_stage(database, source) == "waiting"
    wiki.body = None
    compile_now(database, server)
    assert wiki_stage(database, source) == "done"


def test_a_pass_that_left_a_page_unwritten_keeps_the_wiki_stage_waiting(
    database, tmp_path
):
    def editing(wiki):
        wiki.ready = (database.clock() + timedelta(seconds=10)).timestamp()

    config, server, llm, wiki = wired(database, tmp_path, editing)
    source = approved(config, database, server)
    assert wiki_stage(database, source) == "waiting"

    def written(wiki):
        wiki.ready = None

    wiki.body = written
    advance(database, 11)
    server.drain()
    assert wiki_stage(database, source) == "done"


def test_with_the_wiki_disabled_no_wiki_stage_waits(database, tmp_path):
    config, server, llm = rig(database, tmp_path)  # [wiki] is disabled by default
    assert server.services.wiki.wiki is None
    source = approved(config, database, server)
    assert ("approve", "done") in stages(database, source.source_id)
    assert wiki_stage(database, source) is None
