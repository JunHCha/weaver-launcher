"""LLM accounting is the ``llm_call`` rows, survives restarts, and a dry run never changes it.

Each call is one row: the month's reservations and charges, the subscription
CLI daily cap, the day's timeouts (and the Wiki pause they cause) and the
policy holds are all read back from PostgreSQL, so a new ``Ledger`` over the
same database sees everything an earlier one wrote. A call the provider refused
for a limit gives its daily slot back. A call left ``pending`` by a dead
process keeps its reservation and its slot, and the next start closes it as
``abandoned`` once it is older than any live call can be. A dry-run ``MemoryLedger`` starts from the same totals and
enforces the same caps, but whatever it records disappears with it.
"""

from datetime import UTC, datetime, timedelta

import pytest

from weaver.llm.errors import BudgetExceeded, WikiTimeoutBudgetExceeded
from weaver.llm.ledger import NANO_USD, Ledger, MemoryLedger, longest_call

DAY = "2026-11-30"


def cli_call(ledger, day=DAY, cap=100, *, status, wiki=False):
    """One subscription CLI call the way the clients record it."""
    record = {"status": "pending", "task": "loom.summary", "backend": "codex_cli"}
    call = ledger.reserve(record, 0)
    assert ledger.take_daily_call(day, cap, wiki=wiki, call_id=call)
    record |= {"status": status, "cli_day": day, "daily_cap": cap}
    ledger.finish(call, record, 0)
    return call


def test_daily_cap_and_records_survive_a_restart(database):
    first = Ledger(database)
    call = first.reserve({"status": "pending", "task": "loom.summary"}, 5)
    assert first.take_daily_call(DAY, 2, call_id=call)
    first.finish(call, {"status": "ok", "task": "loom.summary"}, 3)

    restarted = Ledger(database)

    assert restarted.take_daily_call(DAY, 2)
    assert not restarted.take_daily_call(DAY, 2)
    [record] = restarted.records()  # the untracked slot is not a call
    assert record["task"] == "loom.summary"
    assert record["status"] == "ok"
    assert record["cli_day"] == DAY
    assert record["budget_held_usd"] == 3 / NANO_USD
    assert restarted.month_total("2026-11") == 3


@pytest.mark.parametrize("refusal", ["rate_limited", "usage_limited"])
def test_a_limit_refusal_returns_its_daily_slot(database, refusal):
    ledger = Ledger(database)
    cli_call(ledger, cap=1, status=refusal)

    assert ledger.daily_calls(DAY) == 0
    assert ledger.take_daily_call(DAY, 1)


@pytest.mark.parametrize(
    "outcome", ["succeeded", "timeout", "schema_mismatch", "backend_error"]
)
def test_any_other_outcome_keeps_its_daily_slot(database, outcome):
    ledger = Ledger(database)
    cli_call(ledger, cap=1, status=outcome)

    assert ledger.daily_calls(DAY) == 1
    assert not ledger.take_daily_call(DAY, 1)


def test_a_call_refused_at_the_cap_takes_no_slot(database):
    ledger = Ledger(database)
    cli_call(ledger, cap=1, status="succeeded")
    record = {"status": "pending", "task": "loom.summary", "backend": "codex_cli"}
    call = ledger.reserve(record, 0)

    assert not ledger.take_daily_call(DAY, 1, call_id=call)
    ledger.finish(call, record | {"status": "usage_limited"}, 0)

    assert ledger.daily_calls(DAY) == 1
    assert ledger.records()[-1]["status"] == "usage_limited"


def test_the_daily_cap_counts_the_callers_local_day(database):
    ledger = Ledger(database)
    cli_call(ledger, "2026-11-30", cap=1, status="succeeded")

    # Another local day is another allowance, whatever the server clock says.
    assert ledger.take_daily_call("2026-12-01", 1)
    assert not ledger.take_daily_call("2026-11-30", 1)


def test_the_budget_month_is_the_utc_calendar_month(database, db_clock):
    ledger = Ledger(database, warn_usd=1, stop_usd=1)
    # 2026-12-01 08:59 in Seoul is still November in UTC.
    db_clock.now = datetime(2026, 11, 30, 23, 59, tzinfo=UTC)
    ledger.reserve({"status": "pending"}, NANO_USD)
    with pytest.raises(BudgetExceeded):
        ledger.reserve({"status": "pending"}, 1)

    db_clock.now = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    ledger.reserve({"status": "pending"}, NANO_USD)

    assert ledger.month_total("2026-11") == NANO_USD
    assert ledger.month_total("2026-12") == NANO_USD


def test_monthly_stop_counts_reservations_of_every_client(database):
    ledger = Ledger(database, warn_usd=1, stop_usd=1)
    Ledger(database, warn_usd=1, stop_usd=1).reserve({"status": "pending"}, NANO_USD)

    with pytest.raises(BudgetExceeded):
        ledger.reserve({"status": "pending"}, 1)
    assert [record["status"] for record in ledger.records()] == [
        "pending",
        "budget_exceeded",
    ]


def test_wiki_pauses_after_half_the_cap_in_timeouts(database):
    ledger = Ledger(database)
    for _ in range(2):
        cli_call(ledger, cap=4, status="timeout")

    assert not ledger.wiki_available(DAY, 4)
    assert Ledger(database).wiki_available(DAY, 5)
    with pytest.raises(WikiTimeoutBudgetExceeded):
        ledger.take_daily_call(DAY, 4, wiki=True)
    assert ledger.take_daily_call(DAY, 4)  # other work keeps its allowance


def test_the_wiki_pause_is_logged_once_a_day_across_restarts(database, caplog):
    ledger = Ledger(database)
    for _ in range(3):
        cli_call(ledger, cap=4, status="timeout")
    Ledger(database).wiki_available(DAY, 4)
    cli_call(Ledger(database), cap=4, status="timeout")

    assert caplog.text.count("daily timeout allowance reached") == 1
    cli_call(ledger, "2026-12-01", cap=2, status="timeout")
    assert caplog.text.count("daily timeout allowance reached") == 2


def test_a_dead_calls_pending_row_counts_and_is_abandoned_at_startup(
    database, db_clock
):
    crashed = Ledger(database)
    record = {"status": "pending", "task": "loom.summary", "backend": "codex_cli"}
    call = crashed.reserve(record, 7)
    assert crashed.take_daily_call(DAY, 2, call_id=call)
    # The process dies here: no finish.

    db_clock.advance(minutes=5)
    restarted = Ledger(database)
    assert restarted.daily_calls(DAY) == 1
    assert restarted.month_total("2026-11") == 7

    assert restarted.close_abandoned(timedelta(minutes=10)) == 0  # may be alive
    assert restarted.close_abandoned(timedelta(minutes=4)) == 1

    [record] = restarted.records()
    assert record["status"] == "abandoned"
    assert restarted.daily_calls(DAY) == 1
    assert restarted.month_total("2026-11") == 7
    assert restarted.close_abandoned() == 0


def test_a_call_still_running_at_startup_reports_its_real_outcome(database, db_clock):
    ledger = Ledger(database)
    record = {"status": "pending", "task": "loom.summary", "backend": "codex_cli"}
    call = ledger.reserve(record, 0)
    db_clock.advance(seconds=1)
    Ledger(database).close_abandoned()

    ledger.finish(call, record | {"status": "succeeded"}, 0)

    assert [r["status"] for r in ledger.records()] == ["succeeded"]


def test_dry_run_starts_from_saved_totals_and_never_persists(database):
    ledger = Ledger(database)
    call = ledger.reserve({"status": "pending", "task": "saved"}, 0)
    assert ledger.take_daily_call(DAY, 2, call_id=call)
    ledger.policy_block(frozenset({"call"}))

    memory = MemoryLedger(database)
    assert memory.take_daily_call(DAY, 2)
    assert not memory.take_daily_call(DAY, 2)
    memory.reserve({"status": "pending", "task": "preview"}, 0)
    memory.policy_block(frozenset({"webex"}))
    memory.close_abandoned()
    assert [record["task"] for record in memory.records()] == ["saved", "preview"]
    memory.close()

    assert [(r["task"], r["status"]) for r in ledger.records()] == [
        ("saved", "pending")
    ]
    assert [sid for sid, _ in ledger.policy_backlog()] == ["call"]
    assert ledger.take_daily_call(DAY, 2)


def test_policy_resume_accepts_only_the_reviewed_hold(database, db_clock):
    ledger = Ledger(database)
    ledger.policy_block(frozenset({"call"}))
    reviewed = ledger.policy_backlog()
    assert reviewed == [("call", db_clock().isoformat())]

    ledger.policy_resume(reviewed)

    assert ledger.policy_backlog() == []
    with pytest.raises(ValueError, match="changed"):
        ledger.policy_resume(reviewed)


def test_provider_text_with_nul_or_nan_is_still_recorded(database):
    ledger = Ledger(database)
    call = ledger.reserve({"status": "pending"}, 0)
    ledger.finish(
        call, {"status": "failed", "detail": "bad\x00byte", "elapsed": float("nan")}, 0
    )

    (record,) = ledger.records()
    assert record["detail"] == "bad�byte"
    assert record["elapsed"] == "nan"


def test_a_record_reads_back_as_the_client_wrote_it(database):
    ledger = Ledger(database)
    record = {
        "task": "loom.summary",
        "backend": "claude_cli",
        "model": "claude-sonnet-5-5",
        "daily_cap": 100,
        "started_at": "2026-11-30T01:02:03.456789+00:00",
        "status": "pending",
        "elapsed_seconds": 0.0,
        "attempts": 0,
        "usage": [],
        "cost_usd": None,
        "cost_source": "unavailable",
        "attempt_records": [],
    }
    call = ledger.reserve(record, 0)
    assert ledger.take_daily_call(DAY, 100, call_id=call)
    record |= {
        "status": "succeeded",
        "cli_day": DAY,
        "attempts": 1,
        "elapsed_seconds": 2.5,
        "usage": [{"input_tokens": 1200, "output_tokens": 30}],
        "attempt_records": [{"status": "end_turn", "usage": None}],
    }
    ledger.finish(call, record, 0)

    assert ledger.records() == [record]


def test_a_call_can_stay_pending_for_its_longest_deadline():
    # The CLI's overall deadline (default four hours), the API's 120 s,
    # plus a minute for killing the process and writing the record.
    assert longest_call(14400) == timedelta(hours=4, minutes=1)
    assert longest_call(60) == timedelta(seconds=180)
