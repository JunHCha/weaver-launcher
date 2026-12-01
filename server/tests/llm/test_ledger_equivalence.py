"""Limits computed from ``llm_call`` rows equal the old ledger's stored counters.

The stage-2 ``Ledger`` kept a month's reservations on its call rows but the
subscription CLI day count, the day's timeouts and the Wiki pause in separate
counters (``cli_daily``, ``cli_timeouts``, ``cli_wiki_pauses``), refunding a
slot for a rate or usage limit. ``OldLedger`` below transcribes those rules
(``arch/postgres:server/src/weaver/llm/ledger.py`` before ``llm_call``) as a
test-only reference. The same sequence of calls (successes, contract
failures, timeouts, provider limits, cap and Wiki refusals, a crash, across a
local day and a UTC month boundary) goes through both, driven the way the
clients drive them, and after every call both report the same month totals,
day counts, timeouts, Wiki availability and refusals.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Any

import pytest

from weaver.llm.errors import BudgetExceeded, WikiTimeoutBudgetExceeded
from weaver.llm.ledger import NANO_USD, Ledger

CLI = "codex_cli"
API = "anthropic"


class OldLedger:
    """The stored-counter rules, transcribed; no persistence needed here."""

    def __init__(self, clock, stop_usd: float = 20) -> None:
        self.clock = clock
        self.stop_usd = stop_usd
        self.calls: dict[str, tuple[str, int, dict[str, Any]]] = {}
        self.cli_daily: dict[str, int] = {}
        self.cli_timeouts: dict[str, int] = {}
        self.ids = count()

    def reserve(self, record: dict[str, Any], amount: int) -> str:
        month = self.clock().astimezone(UTC).strftime("%Y-%m")
        total = self.month_total(month)
        blocked = total + amount > round(self.stop_usd * NANO_USD)
        if blocked:
            record["status"] = BudgetExceeded.code
        call_id = str(next(self.ids))
        self.calls[call_id] = (month, 0 if blocked else amount, dict(record))
        if blocked:
            raise BudgetExceeded()
        return call_id

    def take_daily_call(self, day: str, limit: int, *, wiki: bool = False) -> bool:
        if wiki and self.cli_timeouts.get(day, 0) * 2 >= limit:
            raise WikiTimeoutBudgetExceeded()
        if self.cli_daily.get(day, 0) >= limit:
            return False
        self.cli_daily[day] = self.cli_daily.get(day, 0) + 1
        return True

    def refund_daily_call(self, day: str) -> None:
        if day in self.cli_daily:
            self.cli_daily[day] = max(self.cli_daily[day] - 1, 0)

    def finish(self, call_id: str, record: dict[str, Any], charge: int) -> None:
        month, _, previous = self.calls[call_id]
        if (
            record.get("status") == "timeout"
            and record.get("cli_day")
            and previous["status"] == "pending"
        ):
            day = record["cli_day"]
            self.cli_timeouts[day] = self.cli_timeouts.get(day, 0) + 1
        self.calls[call_id] = (month, charge, dict(record))

    def wiki_available(self, day: str, limit: int) -> bool:
        return self.cli_timeouts.get(day, 0) * 2 < limit

    def month_total(self, month: str) -> int:
        return sum(c for m, c, _ in self.calls.values() if m == month)

    def daily_calls(self, day: str) -> int:
        return self.cli_daily.get(day, 0)

    def daily_timeouts(self, day: str) -> int:
        return self.cli_timeouts.get(day, 0)


@dataclass(frozen=True)
class Call:
    at: datetime  # the store clock (UTC month)
    backend: str = CLI
    day: str = "2026-11-30"  # the caller's local day
    outcome: str = "succeeded"
    task: str = "loom.summary"
    amount: int = 0
    charge: int = 0
    crash: bool = False
    #: The new ledger marks the call abandoned (a restart) before it finishes.
    abandoned_first: bool = False


def drive(ledger: Any, clock, call: Call, cap: int, *, old: bool) -> str:
    """One call as ClaudeCliClient / AnthropicClient record it; its status."""
    clock.now = call.at
    record: dict[str, Any] = {
        "task": call.task,
        "backend": call.backend,
        "status": "pending",
        "daily_cap": cap,
    }
    try:
        call_id = ledger.reserve(record, call.amount)
    except BudgetExceeded:
        return BudgetExceeded.code
    status = call.outcome
    if call.backend != API:
        try:
            options = {} if old else {"call_id": call_id}
            took = ledger.take_daily_call(
                call.day, cap, wiki=call.task.startswith("wiki."), **options
            )
        except WikiTimeoutBudgetExceeded:
            took, status = False, WikiTimeoutBudgetExceeded.code
        else:
            if not took:
                status = "usage_limited"
        if took:
            if call.crash:
                return "pending"
            record["cli_day"] = call.day
            if old and status in ("rate_limited", "usage_limited"):
                ledger.refund_daily_call(call.day)
            if call.abandoned_first and not old:
                clock.now = call.at + timedelta(seconds=1)
                assert ledger.close_abandoned() == 1
                clock.now = call.at
    record["status"] = status
    ledger.finish(call_id, record, call.charge)
    return status


NOV = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
LAST_NOV = datetime(2026, 11, 30, 23, 59, tzinfo=UTC)
DEC = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
D1, D2 = "2026-11-30", "2026-12-01"

SEQUENCES = {
    "cli_outcomes_and_cap": (
        4,
        [
            Call(NOV),
            Call(NOV, outcome="schema_mismatch"),
            Call(NOV, outcome="rate_limited"),
            Call(NOV, outcome="usage_limited"),
            Call(NOV, outcome="timeout"),
            Call(NOV, outcome="backend_error"),
            Call(NOV),  # the cap is reached: refused, no slot
            Call(NOV, day=D2),  # the next local day has a new allowance
            Call(NOV, day=D2, outcome="rate_limited"),
        ],
    ),
    "timeouts_pause_wiki": (
        4,
        [
            Call(NOV, outcome="timeout"),
            Call(NOV, task="wiki.compile_batch"),
            Call(NOV, outcome="timeout"),
            Call(NOV, task="wiki.compile_batch"),  # paused for the day
            Call(NOV),  # other work still has its slots
            Call(NOV, day=D2, task="wiki.compile_batch"),
        ],
    ),
    "odd_cap_pauses_wiki_at_two_timeouts_of_three": (
        3,
        [
            Call(NOV, outcome="timeout"),
            Call(NOV, task="wiki.compile_batch"),  # 1·2 < 3: Wiki still runs
            Call(NOV, outcome="timeout"),
            Call(NOV, task="wiki.compile_batch"),  # 2·2 ≥ 3: paused
            Call(NOV, day=D2, task="wiki.compile_batch"),
        ],
    ),
    "abandoned_calls_that_finish_later": (
        4,
        [
            Call(NOV, outcome="timeout", abandoned_first=True),
            Call(NOV, outcome="rate_limited", abandoned_first=True),
            Call(NOV, abandoned_first=True),
            Call(NOV, task="wiki.compile_batch"),
            Call(NOV, outcome="timeout", abandoned_first=True),
            Call(NOV, task="wiki.compile_batch"),
        ],
    ),
    "a_crash_keeps_its_slot": (
        2,
        [
            Call(NOV, crash=True),
            Call(NOV),
            Call(NOV),
        ],
    ),
    "budget_across_the_month": (
        2,
        [
            Call(NOV, API, amount=NANO_USD * 10, charge=NANO_USD * 9),
            Call(LAST_NOV, API, amount=NANO_USD * 10, charge=NANO_USD * 10),
            Call(LAST_NOV, API, amount=NANO_USD * 2, charge=NANO_USD),
            Call(DEC, API, amount=NANO_USD * 10, charge=0, outcome="rate_limited"),
            Call(DEC, API, amount=NANO_USD * 20, charge=NANO_USD * 20),
            Call(DEC, API, amount=1),
            Call(DEC, API, amount=NANO_USD, crash=True),
        ],
    ),
}


@pytest.mark.parametrize("name", SEQUENCES)
def test_new_limits_match_the_old_counters_call_by_call(database, db_clock, name):
    cap, sequence = SEQUENCES[name]
    old = OldLedger(db_clock)
    new = Ledger(database)
    for call in sequence:
        expected = drive(old, db_clock, call, cap, old=True)
        assert drive(new, db_clock, call, cap, old=False) == expected, call
        for month in ("2026-11", "2026-12"):
            assert new.month_total(month) == old.month_total(month), (call, month)
        for day in (D1, D2):
            assert new.daily_calls(day) == old.daily_calls(day), (call, day)
            assert new.daily_timeouts(day) == old.daily_timeouts(day), (call, day)
            assert new.wiki_available(day, cap) == old.wiki_available(day, cap)
    new.close_abandoned()
    for day in (D1, D2):
        assert new.daily_calls(day) == old.daily_calls(day)
    for month in ("2026-11", "2026-12"):
        assert new.month_total(month) == old.month_total(month)


def test_the_reference_sequences_reach_every_limit(database, db_clock):
    """The sequences above exercise refusals, not only successes."""
    seen = set()
    for cap, sequence in SEQUENCES.values():
        old = OldLedger(db_clock)
        seen |= {drive(old, db_clock, call, cap, old=True) for call in sequence}
    assert {
        "usage_limited",
        "rate_limited",
        "timeout",
        "wiki_timeout_budget",
        "budget_exceeded",
        "pending",
    } <= seen
