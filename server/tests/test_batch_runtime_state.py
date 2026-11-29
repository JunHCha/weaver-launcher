"""Batch fallback and daily pauses survive runtime restarts."""

from pathlib import Path

from weaver.runtime.ledger import RuntimeLedger


def test_batch_fallback_and_daily_pause_survive_restart(tmp_path: Path) -> None:
    path = tmp_path / "runtime.sqlite3"
    ledger = RuntimeLedger(path)
    ledger.record_batch_result("2026-11-29", frozenset({"a"}), whole_failure=True)
    assert not RuntimeLedger(path).batch_paused("2026-11-29")
    ledger.record_batch_result("2026-11-29", frozenset({"b"}), whole_failure=True)
    restored = RuntimeLedger(path)
    assert restored.batch_fallback_ids() == {"a", "b"}
    assert restored.batch_paused("2026-11-29")
    assert not restored.batch_paused("2026-11-30")


def test_success_breaks_consecutive_whole_failure_streak(tmp_path: Path) -> None:
    ledger = RuntimeLedger(tmp_path / "runtime.sqlite3")
    ledger.record_batch_result("2026-11-29", frozenset({"a"}), whole_failure=True)
    ledger.record_batch_result("2026-11-29", frozenset({"b"}), whole_failure=False)
    ledger.record_batch_result("2026-11-29", frozenset({"c"}), whole_failure=True)
    assert not ledger.batch_paused("2026-11-29")
    assert ledger.batch_fallback_ids() == {"a", "b", "c"}


def test_inflight_results_fall_back_if_process_stops_before_saving(
    tmp_path: Path,
) -> None:
    path = tmp_path / "runtime.sqlite3"
    ledger = RuntimeLedger(path)
    ledger.record_batch_result(
        "2026-11-29",
        frozenset({"a"}),
        whole_failure=False,
        pending=frozenset({"a", "b"}),
    )
    assert RuntimeLedger(path).batch_fallback_ids() == {"a", "b"}
    ledger.clear_batch_fallback(frozenset({"b"}))
    assert RuntimeLedger(path).batch_fallback_ids() == {"a"}
