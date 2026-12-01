"""The old loop's maintenance keeps its rhythm on the worker's LegacyTick.

Until approvals, the Wiki, Actions and alerts become jobs (PR-6), one thread
of the worker runs them as the 5-second loop did: each task on its own
interval, the progress publisher first, a failing pass delayed exponentially
(at most five minutes); the Wiki only while the gate is open, backing off on
timeouts and (API backend) closing the gate on rate limits, both reset by a
success; nothing a task logs repeats source text.
"""

import logging
from datetime import timedelta

import pytest
from server.tests.work.helpers import gate

from weaver.llm.errors import LlmTimeout, RateLimited, WikiTimeoutBudgetExceeded
from weaver.tracking.llm import LlmGate
from weaver.work.gate import close_gate, gate_is_open
from weaver.work.legacy import LegacyTick, MaintenanceTask


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Publisher:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls = 0

    def publish(self) -> None:
        self.calls += 1
        if self.error is not None:
            raise self.error


def legacy(database, tasks, *, publisher=None, subscription=False, clock=None):
    return LegacyTick(
        publisher=publisher or Publisher(),
        tasks=tasks,
        gate_open=lambda: gate_is_open(database),
        close_gate=lambda reason, delay: close_gate(database, reason, delay),
        subscription=subscription,
        interval=5.0,
        clock=clock or Clock(),
    )


def test_each_task_runs_on_its_own_interval(database):
    calls = []
    clock = Clock()
    tick = legacy(
        database, [MaintenanceTask("purge", 12.0, lambda: calls.append(1))], clock=clock
    )
    for _ in range(5):  # passes at t=0,5,10,15,20: due at 0 and 15
        tick.tick()
        clock.now += 5
    assert len(calls) == 2


def test_a_failing_pass_backs_off_exponentially_up_to_five_minutes(database):
    tick = legacy(database, [], publisher=Publisher(RuntimeError("원문")))
    assert [tick.tick() for _ in range(8)] == [10, 20, 40, 80, 160, 300, 300, 300]
    tick.publisher = Publisher()
    assert tick.tick() == 5.0 and tick.consecutive_failures == 0


def test_the_wiki_waits_while_the_gate_is_closed(database):
    runs = []
    tick = legacy(database, [MaintenanceTask("wiki", 0, lambda: runs.append(1))])
    with database.uow() as uow:
        LlmGate(uow.conn, uow.clock).close("usage_limited")
    tick.tick()
    assert runs == []
    with database.uow() as uow:
        LlmGate(uow.conn, uow.clock).reopen()
    tick.tick()
    assert runs == [1]


def test_wiki_timeouts_back_off_grow_cap_and_reset_on_success(database):
    clock = Clock()
    outcomes = [LlmTimeout()] * 14 + [None, LlmTimeout()]

    def run():
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome

    tick = legacy(database, [MaintenanceTask("wiki", 1.0, run)], clock=clock)
    waits = []
    for _ in range(14):
        tick.tick()
        waits.append(tick._wiki_timeout_until - clock.now)
        clock.now = tick._wiki_timeout_until
    assert waits[:3] == [2, 4, 8]
    assert waits[-1] == 3600  # capped at an hour
    tick.tick()  # success
    assert tick._wiki_timeout_until == 0.0
    clock.now += 1
    tick.tick()
    assert tick._wiki_timeout_until - clock.now == 2  # the streak starts over


def test_an_api_wiki_rate_limit_closes_the_gate_with_a_growing_wait(database):
    def limited():
        raise RateLimited()

    clock = Clock()
    tick = legacy(database, [MaintenanceTask("wiki", 0, limited)], clock=clock)
    waits = []
    for _ in range(6):
        tick.tick()
        current = gate(database)
        assert (current["state"], current["reason"]) == ("closed", "rate_limited")
        waits.append((current["resume_at"] - database.clock()).total_seconds())
        with database.uow() as uow:
            LlmGate(uow.conn, uow.clock).reopen()
    assert waits == [300, 600, 1200, 2400, 3600, 3600]
    tick.tasks = [MaintenanceTask("wiki", 0, lambda: None)]
    tick.tick()  # a success resets the count
    tick.tasks = [MaintenanceTask("wiki", 0, limited)]
    tick.tick()
    assert gate(database)["resume_at"] - database.clock() == timedelta(seconds=300)


def test_a_subscription_wiki_rate_limit_is_left_to_the_gated_client(database):
    def limited():
        raise RateLimited()  # GatedLlm closed the gate already (from llm_call)

    tick = legacy(database, [MaintenanceTask("wiki", 0, limited)], subscription=True)
    tick.tick()
    assert gate(database)["state"] == "open"


def test_the_daily_wiki_timeout_allowance_keeps_the_gate_and_other_tasks(database):
    calls = []

    def paused():
        raise WikiTimeoutBudgetExceeded()

    tick = legacy(
        database,
        [
            MaintenanceTask("wiki", 0, paused),
            MaintenanceTask("actions", 0, lambda: calls.append(1)),
        ],
    )
    tick.tick()
    assert gate(database)["state"] == "open" and calls == [1]


@pytest.mark.parametrize("error", [ValueError("합성 비밀"), OSError("합성 비밀")])
def test_a_task_failure_is_logged_by_type_only(database, caplog, error):
    def broken():
        raise error

    tick = legacy(database, [MaintenanceTask("actions", 0, broken)])
    with caplog.at_level(logging.INFO):
        assert tick.tick() == 5.0
    assert "합성 비밀" not in caplog.text
    assert type(error).__name__ in caplog.text


def test_the_thread_stops_on_the_stop_event(database):
    import threading

    tick = legacy(database, [])
    stop = threading.Event()
    thread = tick.start(stop)
    stop.set()
    assert tick.join(5) and not thread.is_alive()
