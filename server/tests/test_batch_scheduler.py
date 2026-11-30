"""Backlog recovery batches eligible Sources by channel and preserves retry state."""

import json
import threading
from dataclasses import dataclass
from pathlib import Path

import pytest

from weaver.llm.errors import (
    AuthenticationError,
    BudgetExceeded,
    InsufficientCredit,
    InvalidJson,
    LlmError,
    LlmTimeout,
    MissingOutput,
    RateLimited,
    Refusal,
    SchemaMismatch,
    TransientError,
    UsageLimited,
)
from weaver.llm.policy import PolicyBlocked
from weaver.loom.summary_batch import BatchItem, BatchResult, BatchSource
from weaver.runtime.gate import LlmGate, LlmStatus, LlmUnavailable
from weaver.runtime.ledger import RuntimeLedger
from weaver.runtime.loop import Runtime


@dataclass
class Source:
    source_id: str
    channel: str


class Feed:
    def __init__(self, sources):
        self.sources = sources

    def source_rows(self, exclude=()):
        return [
            (s.source_id, json.dumps(s.__dict__))
            for s in self.sources
            if s.source_id not in exclude
        ]


class Processor:
    def __init__(self):
        self.batches = []
        self.singles = []
        self.excluded = set()
        self.failure = None
        self.failed = set()

    def prepare_batch(self, source):
        return (
            None
            if source.source_id in self.excluded
            else BatchSource(source.source_id, "원문")
        )

    def process(self, source, stop):
        self.singles.append(source.source_id)
        return "done"

    def process_batch(self, sources, prepared, stop, on_result, on_save_failure):
        self.batches.append([s.source_id for s in sources])
        if self.failure:
            raise self.failure()
        ids = {s.source_id for s in sources}
        failed = ids & self.failed
        whole = len(failed) > len(ids) / 2
        accepted = (
            {}
            if whole
            else {
                sid: BatchItem(
                    source_id=sid,
                    script="원문",
                    body="요약",
                    questions=[],
                    segments=[],
                    evidence_quote="충분히 긴 합성 근거 문장입니다",
                )
                for sid in ids - failed
            }
        )
        result = BatchResult(accepted, frozenset(ids if whole else failed), whole)
        on_result(result)
        return result


class Scanner:
    def scan_once(self):
        pass


def make_runtime(
    database, tmp_path, sources, processor, minimum=5, backend="claude_cli"
):
    gate = LlmGate(lambda: LlmStatus(True, "ok"))
    return Runtime(
        state_root=tmp_path,
        scanner=Scanner(),
        sources=Feed(sources),
        decode=lambda raw: Source(**json.loads(raw)),
        processor=processor,
        ledger=RuntimeLedger(database),
        gate=gate,
        interval=60,
        batch_processor=processor,
        batch_min_backlog=minimum,
        batch_max_sources=5,
        llm_backend=backend,
        clock=lambda: 1795900000,
    )


def test_threshold_and_disabled_mode(databases, tmp_path: Path) -> None:
    for minimum, count, expected in [(5, 4, 0), (5, 5, 1), (0, 5, 0)]:
        processor = Processor()
        root = tmp_path / str(minimum) / str(count)
        root.mkdir(parents=True)
        runtime = make_runtime(
            databases(root),
            root,
            [Source(str(i), "call") for i in range(count)],
            processor,
            minimum,
        )
        runtime._process_sources(threading.Event())
        assert len(processor.batches) == expected
        assert len(processor.singles) == (0 if expected else count)


def test_channel_separation_exclusions_and_backlog_scale(
    databases, tmp_path: Path
) -> None:
    processor = Processor()
    processor.excluded.add("0")
    sources = [Source(str(i), "call") for i in range(37)] + [
        Source("m" + str(i), "share_text") for i in range(5)
    ]
    runtime = make_runtime(databases(tmp_path), tmp_path, sources, processor)
    runtime._process_sources(threading.Event())
    assert len(processor.batches) == 8
    assert all(
        all(s.startswith("m") for s in batch)
        or all(not s.startswith("m") for s in batch)
        for batch in processor.batches
    )
    assert processor.singles == ["0", "36"]


def test_failed_item_falls_back_once_and_is_not_rebatched_after_restart(
    databases,
    tmp_path: Path,
) -> None:
    processor = Processor()
    processor.failed = {"0"}
    sources = [Source(str(i), "call") for i in range(5)]
    runtime = make_runtime(databases(tmp_path), tmp_path, sources, processor)
    runtime._process_sources(threading.Event())
    assert processor.singles == ["0"]
    assert runtime.ledger.batch_fallback_ids() == {"0"}
    assert runtime.ledger.counts() == {"done": 5}
    assert RuntimeLedger(databases(tmp_path)).batch_fallback_ids() == {"0"}


def test_majority_lineage_failures_return_every_source_to_single_path(
    databases,
    tmp_path: Path,
) -> None:
    processor = Processor()
    processor.failed = {"0", "1", "2"}
    runtime = make_runtime(
        databases(tmp_path),
        tmp_path,
        [Source(str(i), "call") for i in range(5)],
        processor,
    )
    runtime._process_sources(threading.Event())
    assert processor.singles == [str(i) for i in range(5)]
    assert runtime.ledger.batch_fallback_ids() == {str(i) for i in range(5)}


def test_whole_failures_fall_back_and_pause_after_two_batches(
    databases, tmp_path: Path
) -> None:
    processor = Processor()
    processor.failure = InvalidJson
    runtime = make_runtime(
        databases(tmp_path),
        tmp_path,
        [Source(str(i), "call") for i in range(15)],
        processor,
    )
    runtime._process_sources(threading.Event())
    assert len(processor.batches) == 2
    assert len(processor.singles) == 15
    assert runtime.ledger.batch_paused("2026-11-29")
    assert len(runtime.ledger.batch_fallback_ids()) == 10


def test_batch_failure_does_not_consume_source_retry_allowance(
    databases, tmp_path: Path
) -> None:
    processor = Processor()
    processor.failure = InvalidJson
    runtime = make_runtime(
        databases(tmp_path),
        tmp_path,
        [Source(str(i), "call") for i in range(5)],
        processor,
    )
    runtime.ledger.record("0", "retry", attempts=2, contract_failures=1)
    runtime._process_batches(
        runtime.feed.source_rows(), runtime.ledger.progress(), threading.Event()
    )
    progress = runtime.ledger.progress()
    assert progress["0"].attempts == 2
    assert progress["0"].contract_failures == 1
    assert set(progress) == {"0"}


def test_limits_keep_batch_and_attempt_allowance(databases, tmp_path: Path) -> None:
    for error in (UsageLimited, RateLimited):
        root = tmp_path / error.__name__
        root.mkdir()
        processor = Processor()
        processor.failure = error
        runtime = make_runtime(
            databases(root), root, [Source(str(i), "call") for i in range(5)], processor
        )
        runtime._process_sources(threading.Event())
        assert len(processor.batches) == 1
        assert processor.singles == []
        assert not runtime.gate.available
        assert runtime.ledger.batch_fallback_ids() == set()
        assert all(
            p.attempts == 0 and p.contract_failures == 0
            for p in runtime.ledger.progress().values()
        )


@pytest.mark.parametrize(
    "error",
    [
        LlmError,
        Refusal,
        TransientError,
        InvalidJson,
        SchemaMismatch,
        MissingOutput,
        LlmTimeout,
        OSError,
        ValueError,
    ],
)
def test_other_batch_errors_fall_back_without_repeating(
    databases, tmp_path: Path, error
) -> None:
    processor = Processor()
    processor.failure = error
    runtime = make_runtime(
        databases(tmp_path),
        tmp_path,
        [Source(str(i), "call") for i in range(5)],
        processor,
    )
    for _ in range(3):
        runtime._process_sources(threading.Event())
    assert len(processor.batches) == 1
    assert len(processor.singles) == 5
    assert len(runtime.ledger.batch_fallback_ids()) == 5


@pytest.mark.parametrize(
    "error", [AuthenticationError, BudgetExceeded, InsufficientCredit, LlmUnavailable]
)
def test_gate_errors_wait_without_repeating_batch(
    databases, tmp_path: Path, error
) -> None:
    processor = Processor()
    processor.failure = error
    runtime = make_runtime(
        databases(tmp_path),
        tmp_path,
        [Source(str(i), "call") for i in range(5)],
        processor,
    )
    for _ in range(3):
        runtime._process_sources(threading.Event())
    assert len(processor.batches) == 1
    assert processor.singles == []
    assert runtime.ledger.counts() == {"waiting_llm": 5}


def test_policy_blocked_at_batch_call_returns_to_individual_checks(
    databases,
    tmp_path: Path,
) -> None:
    processor = Processor()
    processor.failure = PolicyBlocked
    runtime = make_runtime(
        databases(tmp_path),
        tmp_path,
        [Source(str(i), "call") for i in range(5)],
        processor,
    )
    for _ in range(3):
        runtime._process_sources(threading.Event())
    assert len(processor.batches) == 1
    assert len(processor.singles) == 5
    assert runtime.ledger.batch_fallback_ids() == {str(i) for i in range(5)}


def test_api_backend_does_not_batch(databases, tmp_path: Path) -> None:
    processor = Processor()
    runtime = make_runtime(
        databases(tmp_path),
        tmp_path,
        [Source(str(i), "call") for i in range(5)],
        processor,
        backend="anthropic",
    )
    runtime._process_sources(threading.Event())
    assert processor.batches == []
    assert len(processor.singles) == 5


def test_rate_limit_from_non_subscription_backend_records_retry_backoff(
    databases,
    tmp_path: Path,
) -> None:
    processor = Processor()
    runtime = make_runtime(
        databases(tmp_path),
        tmp_path,
        [Source(str(i), "call") for i in range(5)],
        processor,
    )

    def limit_during_call(sources, prepared, stop, on_result, on_save_failure):
        processor.batches.append([source.source_id for source in sources])
        runtime._subscription_cli = False
        raise RateLimited()

    processor.process_batch = limit_during_call
    for _ in range(3):
        runtime._process_sources(threading.Event())
    assert len(processor.batches) == 1
    assert runtime.ledger.counts() == {"retry": 5}
    assert all(
        value.next_attempt_at > runtime.clock()
        for value in runtime.ledger.progress().values()
    )


def test_daily_pause_resets_at_configured_timezone_boundary(
    databases, tmp_path: Path
) -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    processor = Processor()
    runtime = make_runtime(
        databases(tmp_path),
        tmp_path,
        [Source(str(i), "call") for i in range(5)],
        processor,
    )
    day = "2026-11-29"
    runtime.ledger.record_batch_result(day, frozenset(), whole_failure=True)
    runtime.ledger.record_batch_result(day, frozenset(), whole_failure=True)
    runtime.clock = lambda: datetime(
        2026, 11, 29, 23, 59, tzinfo=ZoneInfo("Asia/Seoul")
    ).timestamp()
    runtime._process_batches(runtime.feed.source_rows(), {}, threading.Event())
    assert processor.batches == []
    runtime.clock = lambda: datetime(
        2026, 11, 30, 0, 0, tzinfo=ZoneInfo("Asia/Seoul")
    ).timestamp()
    runtime._process_batches(runtime.feed.source_rows(), {}, threading.Event())
    assert len(processor.batches) == 1
