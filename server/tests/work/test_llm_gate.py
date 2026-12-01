"""The LLM gate lives in the database and is decided just before each call.

While the gate is closed no LLM call is made at all: the ``llm`` and ``wiki``
lanes are not claimed and a job claimed just before it closed is held instead
of calling. A rate limit of the subscription
CLI closes it for 5 minutes, doubling per rate limit since the last
successful call as ``llm_call`` records them (a restart keeps the step, a
success resets it). Reopening the gate releases only jobs held for the gate:
a Source the policy holds stays held until ``policy-backlog --resume``, and
its job then checks the policy again. One process mutex keeps the ``llm``
lane (summaries, approvals) and the ``wiki`` lane from calling at the same
time.
"""

import threading
from datetime import timedelta

import pytest
from server.tests.harness.loop import decide, open_packages, start
from server.tests.work.helpers import (
    advance,
    gate,
    jobs,
    open_policy,
    packages,
    rig,
    send,
    source_row,
    stages,
)
from typer.testing import CliRunner

from weaver.app import _policy_backlog, cli
from weaver.jobs.worker import Worker
from weaver.llm.errors import RateLimited, UsageLimited
from weaver.llm.ledger import Ledger
from weaver.llm.policy import LedgerBacklog, LlmPolicy, provenance_scope
from weaver.tracking.llm import LlmGate
from weaver.work.assemble import Plugins
from weaver.work.followups import enqueue_wiki
from weaver.work.gate import GATE_PROBE, LlmStatus, gate_watcher, settle_probe
from weaver.work.sources import SUMMARIZE


class Wiki:
    """The Wiki's pass (``WikiJob.run``) as the ``wiki.compile`` job runs it."""

    def __init__(self, run):
        self.run = run

    def settles_at(self):
        return None


def close(database, reason="usage_limited", seconds=3600):
    with database.uow() as uow:
        LlmGate(uow.conn, uow.clock).close(
            reason, resume_at=uow.clock() + timedelta(seconds=seconds)
        )


def test_while_the_gate_is_closed_no_llm_call_is_made(database, tmp_path):
    config, server, llm = rig(database, tmp_path)
    wiki = []
    server.services.wiki.wiki = Wiki(lambda: wiki.append(1))
    close(database)
    with database.uow() as uow:
        enqueue_wiki(uow)
    source = send(config, database)
    for _ in range(3):
        advance(database, 60)
        server.tick()
    # Text is still interpreted locally; the summary waits for the gate.
    assert ("interpret", "done") in stages(database, source.source_id)
    [job] = jobs(database, SUMMARIZE)
    assert job["state"] == "queued" and job["attempts"] == 0
    assert llm.calls == [] and wiki == []


def test_a_job_claimed_just_before_the_gate_closed_is_held_without_calling(
    database, tmp_path
):
    config, server, llm = rig(database, tmp_path)
    send(config, database)
    while not jobs(database, SUMMARIZE):
        server.worker.run_once()
    with database.uow() as uow:
        job = uow.jobs.claim(server.worker.worker_id, kinds=[SUMMARIZE])
    assert job is not None
    close(database)  # another lane hit the limit meanwhile
    server.worker._execute(job)
    [held] = jobs(database, SUMMARIZE)
    assert (held["state"], held["hold_reason"], held["attempts"]) == ("held", "gate", 0)
    assert llm.calls == []


def test_the_probe_reopens_the_gate_and_releases_gate_holds_only(database, tmp_path):
    config, server, llm = rig(database, tmp_path, backend="claude_cli")
    llm.fail(UsageLimited())
    first = send(config, database, "첫째 합성", n=1)
    server.drain()
    assert jobs(database, SUMMARIZE)[0]["hold_reason"] == "gate"
    with database.uow() as uow:
        uow.jobs.enqueue("held.policy", source_id="other")
        uow.conn.execute(
            "UPDATE job SET state = 'held', hold_reason = 'policy'"
            " WHERE kind = 'held.policy'"
        )
    advance(database, 3599)
    server.tick()
    assert gate(database)["state"] == "closed"  # not due: no probe yet
    advance(database, 1)
    ran = server.tick()
    assert GATE_PROBE in [job.kind for job in ran]
    assert gate(database)["state"] == "open"
    assert source_row(database, first.source_id)["status"] == "done"
    assert [j["state"] for j in jobs(database, "held.policy")] == ["held"]


def test_a_probe_that_fails_closes_the_gate_for_another_minute(database):
    close(database, "rate_limited", 300)
    database.clock.advance(seconds=300)
    with database.uow() as uow:
        assert gate_watcher(uow)  # due: a probe is registered
    with database.uow() as uow:
        settle_probe(uow, LlmStatus(False, "claude_not_logged_in"))
    current = gate(database)
    assert (current["state"], current["reason"]) == ("closed", "claude_not_logged_in")
    assert current["resume_at"] - database.clock() == timedelta(seconds=60)
    with database.uow() as uow:
        assert gate_watcher(uow) == []


def test_a_worker_start_applies_the_probe_at_once(database, tmp_path):
    close(database, "usage_limited", 3600)
    config, server, llm = rig(database, tmp_path)  # injected: available
    assert gate(database)["state"] == "open"  # a restart retries at once
    from server.tests.harness.loop import write_config

    (tmp_path / "other").mkdir()
    other = write_config(tmp_path / "other", '\n[llm]\nbackend = "anthropic"\n')
    start(other, database, Plugins(policy=open_policy()), environ={})
    current = gate(database)
    assert (current["state"], current["reason"]) == ("closed", "api_key_env_unset")


def test_rate_limit_backoff_continues_across_restarts_and_resets_on_success(
    database, tmp_path
):
    config, server, llm = rig(database, tmp_path, backend="claude_cli")
    llm.fail(RateLimited(), RateLimited(), RateLimited())

    def wait():
        return (gate(database)["resume_at"] - database.clock()).total_seconds()

    send(config, database)
    server.drain()
    assert wait() == 300
    advance(database, 300)
    server.tick()  # the probe reopens; the held job is rate limited again
    assert wait() == 600
    # A restart (a new worker, no memory) continues from llm_call.
    restarted = start(config, database, Plugins(client=llm, policy=open_policy()))
    assert gate(database)["state"] == "open"  # the start-up probe retries at once
    restarted.drain()
    assert wait() == 1200
    advance(database, 1200)
    restarted.tick()  # succeeds now
    assert gate(database)["state"] == "open"
    llm.fail(RateLimited())
    send(config, database, "둘째 합성", n=2)
    restarted.drain()
    assert wait() == 300  # the success reset the step


def test_an_api_rate_limit_does_not_close_the_gate(database, tmp_path):
    config, server, llm = rig(database, tmp_path, backend="anthropic")
    llm.fail(RateLimited())
    send(config, database)
    server.drain()
    assert gate(database)["state"] == "open"


class ClosedOrigin:
    """A Source whose origin is closed (e.g. an excluded Webex Space)."""

    def __init__(self):
        self.closed = True

    def resolve(self, source_id):
        return ("webex", None) if self.closed else ("share_text", None)


def policy_rig(database, tmp_path):
    origin = ClosedOrigin()
    policy = LlmPolicy(
        origin,
        shared_sources=lambda: (),
        webex_present=lambda: False,
        backlog=LedgerBacklog(Ledger(database)),
    )
    config, server, llm = rig(database, tmp_path, policy=policy)
    return config, server, llm, origin


def test_a_policy_hold_outlives_the_gate_reopening(database, tmp_path):
    config, server, llm, origin = policy_rig(database, tmp_path)
    source = send(config, database)
    server.drain()
    [job] = jobs(database, SUMMARIZE)
    assert (job["state"], job["hold_reason"]) == ("held", "policy")
    assert source_row(database, source.source_id)["status"] == "waiting_llm"
    close(database, seconds=0)
    advance(database, 1)
    server.tick()  # probe: gate reopens, the policy hold stays
    assert gate(database)["state"] == "open"
    assert jobs(database, SUMMARIZE)[0]["state"] == "held"
    assert llm.calls == []


def test_resuming_the_policy_backlog_checks_the_policy_again(database, tmp_path):
    config, server, llm, origin = policy_rig(database, tmp_path)
    source = send(config, database)
    server.drain()
    ledger = Ledger(database)
    reviewed = ledger.policy_backlog()
    # Resumed while the origin is still closed: the job runs, checks the
    # policy again and is held again; nothing is sent.
    ledger.policy_resume(reviewed)
    with database.uow() as uow:
        assert uow.jobs.resume_held("policy", source_ids=[source.source_id]) == 1
    server.drain()
    assert jobs(database, SUMMARIZE)[0]["state"] == "held" and llm.calls == []
    # Opened now (the Space is no longer excluded): resuming sends it.
    origin.closed = False
    ledger.policy_resume(ledger.policy_backlog())
    with database.uow() as uow:
        uow.jobs.resume_held("policy", source_ids=[source.source_id])
    server.drain()
    assert packages(database, source.source_id) == 1
    assert llm.calls == ["loom.summary"]


def test_policy_backlog_resume_releases_the_selected_jobs(database, tmp_path, capsys):
    config, server, llm, origin = policy_rig(database, tmp_path)
    source = send(config, database)
    server.drain()
    origin.closed = False
    import weaver.llm.policy_archive as archive

    original = archive.configured_policy
    archive.configured_policy = lambda *_: open_policy()  # type: ignore[assignment]
    try:
        _policy_backlog(
            config, database, Ledger(database), [source.source_id], True, True
        )
    finally:
        archive.configured_policy = original  # type: ignore[assignment]
    assert '"jobs": 1' in capsys.readouterr().out
    server.drain()
    assert packages(database, source.source_id) == 1


def test_a_transient_policy_refusal_is_evaluated_again(database, tmp_path):
    class Flaky:
        def __init__(self):
            self.failures = 1

        def resolve(self, source_id):
            if self.failures:
                self.failures -= 1
                raise OSError("resolver unavailable")
            return ("share_text", None)

    policy = LlmPolicy(Flaky(), shared_sources=lambda: (), webex_present=lambda: False)
    config, server, llm = rig(database, tmp_path, policy=policy)
    source = send(config, database)
    server.drain()
    [job] = jobs(database, SUMMARIZE)
    assert (job["state"], job["attempts"]) == ("queued", 0)  # deferred, not held
    advance(database, 60)
    server.tick()
    assert packages(database, source.source_id) == 1


@pytest.mark.parametrize("llm_job", ["source.summarize", "review.apply"])
def test_the_llm_and_wiki_lanes_never_call_at_once(database, tmp_path, llm_job):
    config, server, llm = rig(database, tmp_path)
    send(config, database)
    if llm_job == "review.apply":
        server.drain()
        [package] = open_packages(config, database)
        decide(config, database, package)
    else:
        while not jobs(database, SUMMARIZE):
            server.worker.run_once()
    task = "loom.approve" if llm_job == "review.apply" else "loom.summary"
    entered, release = threading.Event(), threading.Event()

    def block():
        if llm.calls[-1] == task and not entered.is_set():
            entered.set()
            assert release.wait(10)

    llm.during = block

    def wiki():
        with provenance_scope(["synthetic"]):
            server.services.llm.generate_text(
                "wiki.compile_batch", "s", '{"script": "x"}'
            )

    server.services.wiki.wiki = Wiki(wiki)
    worker = Worker(database, poll_interval=0.05, worker_id="lanes")
    server.services.register(worker)
    lanes = threading.Thread(target=worker.run, daemon=True)
    lanes.start()
    try:
        assert entered.wait(10)  # the llm lane is inside its call
        with database.uow() as uow:
            enqueue_wiki(uow)
        assert wait_for(lambda: running(database, "wiki.compile"))
        assert "wiki.compile_batch" not in llm.calls  # it waits for the mutex
        release.set()
        assert wait_for(lambda: "wiki.compile_batch" in llm.calls)
    finally:
        release.set()
        worker.stop()
        lanes.join(10)
    assert not llm.overlapped
    assert llm.calls.index(task) < llm.calls.index("wiki.compile_batch")


def running(database, kind):
    return any(j["state"] == "running" for j in jobs(database, kind))


def wait_for(condition, seconds=10.0):
    import time

    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def test_cli_policy_backlog_without_selection_resumes_nothing(database, tmp_path):
    config, server, llm, origin = policy_rig(database, tmp_path)
    send(config, database)
    server.drain()
    result = CliRunner().invoke(
        cli,
        ["policy-backlog", "--config", str(config.config_file), "--resume", "--yes"],
        env={"WEAVER_DATABASE_URL": database.url},
    )
    assert result.exit_code == 2
    assert jobs(database, SUMMARIZE)[0]["state"] == "held"


def test_a_limit_a_caller_swallows_still_closes_the_gate_for_an_hour(
    database, tmp_path
):
    config, server, llm = rig(database, tmp_path, backend="claude_cli")
    llm.fail(UsageLimited())
    try:
        with provenance_scope(["synthetic"]):
            server.services.llm.generate_text("loom.approve", "s", "{}")
    except UsageLimited:
        pass  # a caller that handles the error itself
    current = gate(database)
    assert (current["state"], current["reason"]) == ("closed", "usage_limited")
    assert current["resume_at"] - database.clock() == timedelta(hours=1)


def test_a_call_waiting_for_the_mutex_is_not_made_if_the_gate_closed_meanwhile(
    database, tmp_path
):
    from weaver.work.gate import LlmUnavailable

    config, server, llm = rig(database, tmp_path)
    gated = server.services.llm
    waiting = threading.Event()

    class Mutex:
        """The process mutex, telling the test when a caller waits for it."""

        def __init__(self):
            self.lock = threading.Lock()

        def __enter__(self):
            waiting.set()
            self.lock.acquire()

        def __exit__(self, *_):
            self.lock.release()

    gated.mutex = Mutex()  # type: ignore[assignment]
    outcome: list[BaseException | str] = []

    def wiki():
        try:
            with provenance_scope(["synthetic"]):
                outcome.append(gated.generate_text("wiki.compile_batch", "s", "{}"))
        except BaseException as error:
            outcome.append(error)

    gated.mutex.lock.acquire()  # another call holds the mutex
    caller = threading.Thread(target=wiki, daemon=True)
    caller.start()
    try:
        assert waiting.wait(10)  # past the first gate read, waiting for the mutex
        close(database)  # that other call hit the limit
    finally:
        gated.mutex.lock.release()
    caller.join(10)
    assert len(outcome) == 1 and isinstance(outcome[0], LlmUnavailable)
    assert llm.calls == []


def test_at_the_daily_cap_each_hourly_probe_ends_without_a_provider_call(
    database, tmp_path
):
    config, server, llm = rig(database, tmp_path, backend="claude_cli")
    llm.cap = 1
    send(config, database, "첫째 합성", n=1)
    server.drain()
    second = send(config, database, "둘째 합성", n=2)
    server.drain()
    for _ in range(3):
        current = gate(database)
        assert (current["state"], current["reason"]) == ("closed", "usage_limited")
        assert current["resume_at"] - database.clock() == timedelta(hours=1)
        advance(database, 3600)
        # The probe reopens the gate, the held summary tries its call, the
        # ledger refuses it before the provider and the gate closes again.
        ran = [job.kind for job in server.tick()]
        assert ran.count(GATE_PROBE) == 1 and ran.count(SUMMARIZE) == 1
    assert llm.sent == ["loom.summary"]  # the provider saw the first call only
    [_, held] = jobs(database, SUMMARIZE)
    assert (held["state"], held["hold_reason"], held["attempts"]) == ("held", "gate", 0)
    assert source_row(database, second.source_id)["status"] == "waiting_llm"


def test_the_worker_reopens_a_due_gate_while_the_scheduler_is_down(database, tmp_path):
    config, server, llm = rig(database, tmp_path, backend="claude_cli")
    llm.fail(UsageLimited())
    source = send(config, database)
    server.drain()
    assert gate(database)["state"] == "closed"
    advance(database, 3600)
    # No scheduler tick: the worker's supervising loop runs the same watcher.
    first = server.worker.watch()
    assert server.worker.watch() == first  # registered once (deduplicated)
    assert [job["id"] for job in jobs(database, GATE_PROBE)] == first
    server.drain()
    assert gate(database)["state"] == "open"
    assert packages(database, source.source_id) == 1


def test_a_summary_the_gate_released_resumes_its_attempt_and_its_start(
    database, tmp_path
):
    """Each reopening runs the held job again: the same attempt runs on, its
    start stays the first one, and its duration covers the whole wait."""
    from weaver.tracking.stages import StageRuns

    config, server, llm = rig(database, tmp_path, backend="claude_cli")
    llm.fail(RateLimited(), RateLimited())
    sid = send(config, database).source_id

    def summarize_runs():
        with database.uow() as uow:
            found = StageRuns(uow.conn, uow.clock).for_source(sid)
        return [run for run in found if run.stage == "summarize"]

    server.drain()
    [first] = summarize_runs()
    assert (first.attempt, first.state, first.error_code) == (1, "held", "rate_limited")
    assert first.started_at is not None
    advance(database, 300)
    server.tick()  # the probe reopens; the held job is rate limited again
    [again] = summarize_runs()
    assert (again.attempt, again.state, again.started_at) == (
        1,
        "held",
        first.started_at,
    )
    advance(database, 600)
    server.tick()  # succeeds now
    [run] = summarize_runs()
    assert (run.attempt, run.state, run.started_at, run.error_code) == (
        1,
        "done",
        first.started_at,
        None,
    )
    assert run.finished_at - run.started_at >= timedelta(seconds=900)
    assert llm.calls == ["loom.summary"] * 3
