"""LLM accounting survives restarts, and a dry run never changes it.

Reservations, the subscription CLI daily cap, timeouts and policy holds live in
PostgreSQL: a new ``Ledger`` over the same database sees everything an earlier
one wrote. A dry-run ``MemoryLedger`` starts from the same totals and enforces
the same caps, but whatever it records disappears with it.
"""

import pytest

from weaver.llm.errors import BudgetExceeded
from weaver.llm.ledger import NANO_USD, Ledger, MemoryLedger

DAY = "2026-11-30"


def test_daily_refund_restores_capacity(database):
    ledger = Ledger(database)
    assert ledger.take_daily_call(DAY, 1)
    ledger.refund_daily_call(DAY)
    assert ledger.take_daily_call(DAY, 1)


def test_daily_cap_and_records_survive_a_restart(database):
    first = Ledger(database)
    assert first.take_daily_call(DAY, 2)
    call = first.reserve({"status": "pending", "task": "loom.summary"}, 5)
    first.finish(call, {"status": "ok", "task": "loom.summary"}, 3)

    restarted = Ledger(database)

    assert restarted.take_daily_call(DAY, 2)
    assert not restarted.take_daily_call(DAY, 2)
    assert restarted.records() == [
        {"status": "ok", "task": "loom.summary", "budget_held_usd": 3 / NANO_USD}
    ]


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
        assert ledger.take_daily_call(DAY, 4)
        call = ledger.reserve({"status": "pending"}, 0)
        ledger.finish(call, {"status": "timeout", "cli_day": DAY}, 0)

    assert not ledger.wiki_available(DAY, 4)
    assert Ledger(database).wiki_available(DAY, 5)


def test_dry_run_starts_from_saved_totals_and_never_persists(database):
    ledger = Ledger(database)
    assert ledger.take_daily_call(DAY, 2)
    ledger.reserve({"status": "pending", "task": "saved"}, 0)
    ledger.policy_block(frozenset({"call"}))

    memory = MemoryLedger(database)
    assert memory.take_daily_call(DAY, 2)
    assert not memory.take_daily_call(DAY, 2)
    memory.reserve({"status": "pending", "task": "preview"}, 0)
    memory.policy_block(frozenset({"webex"}))
    assert [record["task"] for record in memory.records()] == ["saved", "preview"]
    memory.close()

    assert [record["task"] for record in ledger.records()] == ["saved"]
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
