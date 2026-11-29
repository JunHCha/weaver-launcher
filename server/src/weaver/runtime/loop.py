"""Resident foreground loop: rescan, process, maintain; one instance per state.

Every tick rescans Courier folders and the archive, so files that arrived
while the process was stopped or the Mac was asleep are recovered without
relying on file-system notifications. A wall-clock gap much longer than the
scheduled wait is reported as a resume. SIGTERM/SIGINT are checked before each
LLM/journal stage: an active CLI is cancelled with its process group; other
stages already running finish. Remaining work is left for the next start,
and interrupted Sources are not recorded as failed.

Failure classes (per Source):
- ValueError (invalid archive row, unsupported input): ``failed`` at once.
- LLM contract violations (InvalidJson, SchemaMismatch, MissingOutput,
  Refusal): retried, ``failed`` after 3.
- AuthenticationError, BudgetExceeded, LlmUnavailable: ``waiting_llm``; the
  LLM gate turns off and is re-probed every minute.
- InsufficientCredit, UsageLimited (subscription allowance or daily call cap
  reached): the same, but re-probed hourly (a restart retries at
  once) so an empty account is not hammered.
- Anything else (RateLimited, TransientError, LlmTimeout, OSError, ...):
  ``retry`` with exponential backoff, ``failed`` after 20 attempts.
  Subscription CLI RateLimited instead waits on the gate with exponential
  backoff (5 minutes to 1 hour), preserving the Source's retry allowance.

Logs carry only opaque IDs, counts and exception type names, never content.
"""

import contextlib
import fcntl
import json
import logging
import os
import signal
import threading
import time
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import FrameType
from typing import Literal, Protocol
from zoneinfo import ZoneInfo

from weaver.courier.atomic import write_bytes_atomic
from weaver.llm.cli import cancel_cli_on_stop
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
    UsageLimited,
    WikiTimeoutBudgetExceeded,
)
from weaver.llm.policy import PolicyBlocked
from weaver.loom.summary_batch import BatchResult, BatchSource

from .gate import Interrupted, LlmGate, LlmUnavailable
from .ledger import Progress, RuntimeLedger

logger = logging.getLogger("weaver.runtime")

type Outcome = Literal["done", "waiting_llm"]

EXIT_ALREADY_RUNNING = 3
MAX_TICK_BACKOFF_SECONDS = 300.0
MAX_RETRY_BACKOFF_SECONDS = 3600.0
MAX_RETRY_ATTEMPTS = 20
MAX_CONTRACT_FAILURES = 3
LLM_RECHECK_SECONDS = 60.0
WIKI_RATE_RECHECK_SECONDS = 300.0
WIKI_RATE_MAX_RECHECK_SECONDS = 3600.0
CREDIT_RECHECK_SECONDS = 3600.0
RESUME_SLACK_SECONDS = 60.0
LOCK_NAME = "weaver.lock"
STATUS_NAME = "runtime-status.json"

_CONTRACT = (InvalidJson, SchemaMismatch, MissingOutput, Refusal)
_LLM_OFF = (
    AuthenticationError,
    BudgetExceeded,
    InsufficientCredit,
    LlmUnavailable,
    UsageLimited,
)
_HOURLY_REASONS = (InsufficientCredit.code, UsageLimited.code)


class AlreadyRunning(Exception):
    """Another process holds this state_root's instance lock."""


class InstanceLock:
    """Non-blocking advisory flock; released by the kernel if the process dies."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def __enter__(self) -> "InstanceLock":
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise AlreadyRunning() from None
        except BaseException:
            os.close(fd)
            raise
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._fd = fd
        return self

    def __exit__(self, *_: object) -> None:
        if self._fd is not None:
            os.close(self._fd)  # releases the flock
            self._fd = None


class Scanner(Protocol):
    def scan_once(self) -> object: ...


class HasSourceId(Protocol):
    @property
    def source_id(self) -> str: ...


class SourceRows(Protocol):
    def source_rows(self, exclude: Collection[str] = ()) -> list[tuple[str, str]]:
        """(source_id, unvalidated JSON) in arrival order, minus ``exclude``."""
        ...


class SourceProcessor[S: HasSourceId](Protocol):
    def process(self, source: S, stop: threading.Event) -> Outcome: ...


class BatchProcessor[S: HasSourceId](Protocol):
    def prepare_batch(self, source: S) -> BatchSource | None: ...

    def process_batch(
        self,
        sources: list[S],
        prepared: list[BatchSource],
        stop: threading.Event,
        on_result: Callable[[BatchResult], None],
        on_save_failure: Callable[[str], None],
    ) -> BatchResult: ...


class TickPublisher(Protocol):
    """Called once per tick after sources were processed."""

    def publish(self) -> None: ...


class NoPublisher:
    def publish(self) -> None:
        return None


@dataclass(frozen=True)
class MaintenanceTask:
    """Periodic job such as the wiki compile; runs at startup, then per interval."""

    name: str
    interval_seconds: float
    run: Callable[[], object]
    allowed: Callable[[], bool] | None = None


@contextlib.contextmanager
def stop_on_signals(stop: threading.Event) -> Iterator[None]:
    def handler(signum: int, _frame: FrameType | None) -> None:
        logger.info("stop requested: %s", signal.Signals(signum).name)
        stop.set()

    previous = {
        sig: signal.signal(sig, handler) for sig in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        yield
    finally:
        for sig, old in previous.items():
            signal.signal(sig, old)


class Runtime[S: HasSourceId]:
    def __init__(
        self,
        *,
        state_root: Path,
        scanner: Scanner,
        sources: SourceRows,
        decode: Callable[[str], S],
        processor: SourceProcessor[S],
        ledger: RuntimeLedger,
        gate: LlmGate,
        interval: float,
        publisher: TickPublisher | None = None,
        maintenance: Sequence[MaintenanceTask] = (),
        clock: Callable[[], float] = time.time,
        wait: Callable[[float], bool] | None = None,
        policy_held: Callable[[frozenset[str]], bool] | None = None,
        llm_backend: str = "anthropic",
        batch_processor: BatchProcessor[S] | None = None,
        batch_min_backlog: int = 0,
        batch_max_sources: int = 5,
        timezone: ZoneInfo | None = None,
    ) -> None:
        if not interval > 0:
            raise ValueError("interval must be positive")
        self.state_root = state_root
        self.scanner = scanner
        self.feed = sources
        self.decode = decode
        self.processor = processor
        self.ledger = ledger
        self.gate = gate
        self.interval = interval
        self.publisher = publisher or NoPublisher()
        self.maintenance = list(maintenance)
        self.clock = clock
        self._wait = wait
        self.policy_held = policy_held
        self._subscription_cli = llm_backend in {"claude_cli", "codex_cli"}
        self.batch_processor = batch_processor
        self.batch_min_backlog = batch_min_backlog
        self.batch_max_sources = batch_max_sources
        self.timezone = timezone or ZoneInfo("Asia/Seoul")
        self._last_limit_reason: str | None = None
        self._last_limit_at: float | None = None
        self._limit_retry_at: float | None = None
        self._subscription_rate_failures = 0
        self._successes_at_limit = gate.successes
        self._limits_noted = 0
        self.resumes = 0
        self.consecutive_failures = 0
        self._last_run: dict[str, float] = {}
        self._last_llm_check: float | None = None
        self._wiki_rate_failures = 0
        self._wiki_timeout_failures = 0
        self._wiki_timeout_until = 0.0
        self._started_at = datetime.now(UTC).isoformat()

    # ---- process lifecycle -----------------------------------------------------

    def serve(self, *, acquire_lock: bool = True) -> int:
        """Run until SIGTERM/SIGINT. Exit code 3 if another instance runs.

        Pass ``acquire_lock=False`` only while already holding InstanceLock
        (the CLI takes it before opening any store).
        """
        lock: contextlib.AbstractContextManager[object] = (
            InstanceLock(self.state_root / LOCK_NAME)
            if acquire_lock
            else contextlib.nullcontext()
        )
        try:
            with lock:
                stop = threading.Event()
                with stop_on_signals(stop):
                    logger.info("weaver started: pid %d", os.getpid())
                    self.run(stop)
                self._write_status("stopped")
                logger.info("weaver stopped")
                return 0
        except AlreadyRunning:
            logger.error("another weaver instance holds the state lock; exiting")
            return EXIT_ALREADY_RUNNING

    def run(self, stop: threading.Event) -> None:
        if not self.gate.available:
            logger.warning("llm stage skipped: %s", self.gate.status.reason)
        wait = self._wait or stop.wait
        expected: float | None = None
        last: float | None = None
        while not stop.is_set():
            now = self.clock()
            if last is not None and expected is not None:
                gap = now - last
                if gap > expected + RESUME_SLACK_SECONDS:
                    self.resumes += 1
                    logger.info("resume detected after %.0fs; rescanning", gap)
            last = now
            delay = self._tick(stop)
            expected = delay
            if wait(delay):
                break

    # ---- one pass ----------------------------------------------------------------

    def _tick(self, stop: threading.Event) -> float:
        with cancel_cli_on_stop(stop):
            return self._tick_running(stop)

    def _tick_running(self, stop: threading.Event) -> float:
        was_available = self.gate.available
        try:
            self._recheck_llm()
            was_available = self.gate.available
            with self._observing_limits():  # Verdicts are applied here
                self.scanner.scan_once()
            self._process_sources(stop)
            if not stop.is_set():
                self.publisher.publish()
                self._run_maintenance()
        except Interrupted:
            return self.interval
        except Exception as error:
            if was_available and not self.gate.available:
                self._last_llm_check = self.clock()
            self.consecutive_failures += 1
            delay = min(
                self.interval * 2.0**self.consecutive_failures,
                MAX_TICK_BACKOFF_SECONDS,
            )
            logger.error(
                "tick failed: %s (consecutive %d, next in %.0fs)",
                type(error).__name__,
                self.consecutive_failures,
                delay,
            )
            self._safe_status("degraded")
            return delay
        if was_available and not self.gate.available:
            self._last_llm_check = self.clock()
        self.consecutive_failures = 0
        self._safe_status("running")
        return self.interval

    def _recheck_llm(self) -> None:
        if self.gate.available:
            return
        now = self.clock()
        recheck = self._llm_recheck_seconds()
        if self._last_llm_check is not None and now - self._last_llm_check < recheck:
            return
        if self._last_llm_check is not None:  # the startup probe already ran
            if self.gate.refresh().available:
                logger.info("llm available again; resuming waiting sources")
        self._last_llm_check = now

    def _llm_recheck_seconds(self) -> float:
        if self._subscription_cli and self.gate.status.reason == RateLimited.code:
            return min(
                WIKI_RATE_RECHECK_SECONDS
                * 2.0 ** min(max(self._subscription_rate_failures - 1, 0), 4),
                WIKI_RATE_MAX_RECHECK_SECONDS,
            )
        recheck = (
            CREDIT_RECHECK_SECONDS
            if self.gate.status.reason in _HOURLY_REASONS
            else LLM_RECHECK_SECONDS
        )
        if self.gate.status.reason == RateLimited.code and self._wiki_rate_failures:
            recheck = min(
                WIKI_RATE_RECHECK_SECONDS * 2 ** min(self._wiki_rate_failures - 1, 4),
                WIKI_RATE_MAX_RECHECK_SECONDS,
            )
        return recheck

    def _process_sources(self, stop: threading.Event) -> None:
        progress = self.ledger.progress()
        rows = self.feed.source_rows(exclude=self.ledger.final_ids())
        batched = self._process_batches(rows, progress, stop)
        for sid, raw in rows:
            if sid in batched:
                continue
            if stop.is_set():
                return
            known = progress.get(sid)
            if known is not None:
                if known.status == "waiting_llm" and not self.gate.available:
                    continue
                if (
                    known.status == "waiting_llm"
                    and self.policy_held is not None
                    and self.policy_held(frozenset({sid}))
                ):
                    continue  # held in the policy backlog until explicitly resumed
                if known.status == "retry" and (
                    known.next_attempt_at is not None
                    and known.next_attempt_at > self.clock()
                ):
                    continue
            self._process_one(sid, raw, known, stop)

    def _process_batches(
        self,
        rows: list[tuple[str, str]],
        progress: dict[str, Progress],
        stop: threading.Event,
    ) -> set[str]:
        processor = self.batch_processor
        day = datetime.fromtimestamp(self.clock(), self.timezone).date().isoformat()
        if (
            processor is None
            or not self._subscription_cli
            or not self.batch_min_backlog
            or not self.gate.available
            or self.ledger.batch_paused(day)
        ):
            return set()
        excluded = self.ledger.batch_fallback_ids()
        groups: dict[str, list[tuple[str, S, BatchSource]]] = {}
        for sid, raw in rows:
            if stop.is_set():
                break
            known = progress.get(sid)
            if sid in excluded or (
                known
                and known.status == "retry"
                and known.next_attempt_at is not None
                and known.next_attempt_at > self.clock()
            ):
                continue
            if (
                known
                and known.status == "waiting_llm"
                and self.policy_held is not None
                and self.policy_held(frozenset({sid}))
            ):
                continue
            try:
                source = self.decode(raw)
                if source.source_id != sid:
                    continue
                channel = getattr(source, "channel", None)
                if not isinstance(channel, str):
                    continue
                prepared = processor.prepare_batch(source)
            except Exception as error:
                logger.warning(
                    "batch preparation failed source=%s reason=%s",
                    sid,
                    type(error).__name__,
                )
                continue  # The normal Source path reports the error.
            if prepared is not None:
                groups.setdefault(channel, []).append((sid, source, prepared))
        completed: set[str] = set()
        for items in groups.values():
            if len(items) < self.batch_min_backlog:
                continue
            for start in range(0, len(items), self.batch_max_sources):
                day = (
                    datetime.fromtimestamp(self.clock(), self.timezone)
                    .date()
                    .isoformat()
                )
                group = items[start : start + self.batch_max_sources]
                if (
                    len(group) < 2
                    or stop.is_set()
                    or not self.gate.available
                    or self.ledger.batch_paused(day)
                ):
                    break
                ids = frozenset(sid for sid, _, _ in group)
                try:
                    result = processor.process_batch(
                        [source for _, source, _ in group],
                        [prepared for _, _, prepared in group],
                        stop,
                        partial(self._record_batch_result, ids),
                        self.ledger.mark_batch_fallback,
                    )
                except Interrupted:
                    return completed | ids
                except (*_LLM_OFF, RateLimited) as error:
                    if isinstance(error, (UsageLimited, RateLimited)):
                        self._note_limit(error.code)
                    if isinstance(error, RateLimited) and not self._subscription_cli:
                        for sid in ids:
                            known = progress.get(sid)
                            attempts = (known.attempts if known else 0) + 1
                            self._retry_or_fail(
                                sid,
                                error,
                                attempts,
                                known.contract_failures if known else 0,
                                attempts >= MAX_RETRY_ATTEMPTS,
                            )
                        return completed | ids
                    self.gate.disable(error.code)
                    self._last_llm_check = self.clock()
                    for sid in ids:
                        known = progress.get(sid)
                        self.ledger.record(
                            sid,
                            "waiting_llm",
                            attempts=known.attempts if known else 0,
                            contract_failures=known.contract_failures if known else 0,
                            error_class=type(error).__name__,
                        )
                    return completed | ids
                except PolicyBlocked:
                    logger.warning(
                        "batch blocked count=%d reason=policy_blocked", len(ids)
                    )
                    for sid in ids:
                        self.ledger.mark_batch_fallback(sid)
                    continue
                except (LlmError, OSError, ValueError) as error:
                    day = (
                        datetime.fromtimestamp(self.clock(), self.timezone)
                        .date()
                        .isoformat()
                    )
                    self.ledger.record_batch_result(day, ids, whole_failure=True)
                    logger.warning(
                        "batch failed count=%d reason=%s",
                        len(ids),
                        type(error).__name__,
                    )
                    for sid in ids:
                        logger.warning(
                            "batch fallback source=%s reason=%s",
                            sid,
                            type(error).__name__,
                        )
                    continue
                self.ledger.clear_batch_fallback(frozenset(result.accepted))
                for sid in result.accepted:
                    known = progress.get(sid)
                    self.ledger.record(
                        sid,
                        "done",
                        attempts=(known.attempts if known else 0) + 1,
                        contract_failures=known.contract_failures if known else 0,
                    )
                    completed.add(sid)
        return completed

    def _record_batch_result(self, ids: frozenset[str], result: BatchResult) -> None:
        day = datetime.fromtimestamp(self.clock(), self.timezone).date().isoformat()
        self.ledger.record_batch_result(
            day, result.failed, whole_failure=result.whole_failure, pending=ids
        )

    def _process_one(
        self, sid: str, raw: str, known: Progress | None, stop: threading.Event
    ) -> None:
        attempts = (known.attempts if known else 0) + 1
        contract = known.contract_failures if known else 0
        try:
            source = self.decode(raw)
            if source.source_id != sid:
                raise ValueError("source_id mismatch")
            outcome = self.processor.process(source, stop)
        except Interrupted:
            return  # stop requested before the next stage; nothing failed
        except PolicyBlocked:
            self.ledger.record(
                sid,
                "waiting_llm",
                attempts=attempts,
                contract_failures=contract,
                error_class="PolicyBlocked",
            )
        except _LLM_OFF as error:
            if isinstance(error, UsageLimited):
                self._note_limit(error.code)
            if self._subscription_cli and (
                isinstance(error, UsageLimited) or self._limited_gate()
            ):
                attempts -= 1
            reason = getattr(error, "code", type(error).__name__)
            if self.gate.available:
                self.gate.disable(reason)
                # Restart the recheck interval from this failure, not from an
                # older recovery, so the wait is honoured (credit: one hour).
                self._last_llm_check = self.clock()
                logger.warning("llm disabled: %s", reason)
            self.ledger.record(
                sid,
                "waiting_llm",
                attempts=attempts,
                contract_failures=contract,
                error_class=type(error).__name__,
            )
        except RateLimited as error:
            self._note_limit(error.code)
            if self._subscription_cli:
                self.gate.disable(error.code)
                self._last_llm_check = self.clock()
                self.ledger.record(
                    sid,
                    "waiting_llm",
                    attempts=attempts - 1,
                    contract_failures=contract,
                    error_class=type(error).__name__,
                )
                logger.warning("llm disabled: %s", error.code)
            else:
                self._retry_or_fail(
                    sid, error, attempts, contract, attempts >= MAX_RETRY_ATTEMPTS
                )
        except _CONTRACT as error:
            contract += 1
            self._retry_or_fail(
                sid, error, attempts, contract, contract >= MAX_CONTRACT_FAILURES
            )
        except ValueError as error:
            self.ledger.record(
                sid,
                "failed",
                attempts=attempts,
                contract_failures=contract,
                error_class=type(error).__name__,
            )
            logger.warning("source failed: %s %s", sid, type(error).__name__)
        except Exception as error:
            self._retry_or_fail(
                sid,
                error,
                attempts,
                contract,
                attempts >= MAX_RETRY_ATTEMPTS,
                timeout_failures=(known.timeout_failures if known else 0) + 1
                if isinstance(error, LlmTimeout)
                else 0,
            )
        else:
            if (
                outcome == "waiting_llm"
                and self._subscription_cli
                and not self.gate.available
                and self._limited_gate()
            ):
                attempts -= 1  # the processor saw the closed gate and did nothing
            self.ledger.record(
                sid, outcome, attempts=attempts, contract_failures=contract
            )
            logger.info("source %s: %s", outcome, sid)

    def _limited_gate(self) -> bool:
        return self.gate.status.reason in (UsageLimited.code, RateLimited.code)

    def _retry_or_fail(
        self,
        sid: str,
        error: Exception,
        attempts: int,
        contract: int,
        give_up: bool,
        timeout_failures: int = 0,
    ) -> None:
        name = type(error).__name__
        if give_up:
            self.ledger.record(
                sid,
                "failed",
                attempts=attempts,
                contract_failures=contract,
                error_class=name,
            )
            logger.warning(
                "source failed after %d attempts: %s %s", attempts, sid, name
            )
            return
        delay = min(
            self.interval * 2.0 ** min(max(timeout_failures, attempts), 20),
            MAX_RETRY_BACKOFF_SECONDS,
        )
        if isinstance(error, RateLimited):
            self._limit_retry_at = self.clock() + delay
        self.ledger.record(
            sid,
            "retry",
            attempts=attempts,
            contract_failures=contract,
            error_class=name,
            next_attempt_at=self.clock() + delay,
            timeout_failures=timeout_failures,
        )
        logger.warning("source retry in %.0fs: %s %s", delay, sid, name)

    def _run_maintenance(self) -> None:
        now = self.clock()
        for task in self.maintenance:
            if task.name == "wiki" and not self.gate.available:
                continue
            if task.allowed is not None and not task.allowed():
                continue
            if task.name == "wiki" and now < self._wiki_timeout_until:
                continue
            last = self._last_run.get(task.name)
            if last is not None and now - last < task.interval_seconds:
                continue
            self._last_run[task.name] = now
            with self._observing_limits():
                try:
                    task.run()
                except Interrupted:
                    return
                except LlmTimeout:
                    if task.name == "wiki":
                        self._wiki_timeout_failures += 1
                        delay = min(
                            task.interval_seconds
                            * 2.0 ** min(self._wiki_timeout_failures, 20),
                            MAX_RETRY_BACKOFF_SECONDS,
                        )
                        self._wiki_timeout_until = self.clock() + delay
                        logger.warning("Wiki timeout; retry in %.0fs", delay)
                    else:
                        logger.warning("maintenance timeout")
                except PolicyBlocked:
                    logger.warning("maintenance waiting: %s policy_blocked", task.name)
                except WikiTimeoutBudgetExceeded:
                    pass  # The CLI guard logs once per day, before reserving a call.
                except (*_LLM_OFF, RateLimited) as error:
                    if isinstance(error, (UsageLimited, RateLimited)):
                        self._note_limit(error.code)
                    if task.name == "wiki":
                        if isinstance(error, RateLimited):
                            self._wiki_rate_failures += 1
                        self.gate.disable(error.code)
                        self._last_llm_check = self.clock()
                    logger.warning("maintenance failed: %s %s", task.name, error.code)
                except Exception as error:
                    reason = (
                        " validation_failed" if isinstance(error, ValueError) else ""
                    )
                    logger.error(
                        "maintenance failed: %s %s%s",
                        task.name,
                        type(error).__name__,
                        reason,
                    )
                else:
                    if task.name == "wiki":
                        self._wiki_rate_failures = 0
                        self._wiki_timeout_failures = 0
                        self._wiki_timeout_until = 0.0

    # ---- status ------------------------------------------------------------------

    @contextlib.contextmanager
    def _observing_limits(self) -> Iterator[None]:
        """Record a limit the block hit but handled without raising it here."""
        hits, noted = self.gate.limits, self._limits_noted
        try:
            yield
        finally:
            if self.gate.limits != hits and self._limits_noted == noted:
                self._note_limit(self.gate.last_limit)

    def _note_limit(self, reason: str) -> None:
        # Store only a stable reason code, never the provider's response text.
        self._limits_noted += 1
        self._last_limit_reason = reason
        self._last_limit_at = self.clock()
        self._limit_retry_at = None
        if self._subscription_cli and reason == RateLimited.code:
            # Only a real call that succeeded since the last 429 resets the backoff.
            if self.gate.successes != self._successes_at_limit:
                self._successes_at_limit = self.gate.successes
                self._subscription_rate_failures = 0
            self._subscription_rate_failures += 1

    @staticmethod
    def _timestamp(value: float | None) -> str | None:
        return (
            datetime.fromtimestamp(value, UTC).isoformat()
            if value is not None
            else None
        )

    def _safe_status(self, state: str) -> None:
        try:
            self._write_status(state)
        except Exception as error:
            logger.error("status write failed: %s", type(error).__name__)

    def _write_status(self, state: str) -> None:
        next_check = self._limit_retry_at
        if not self.gate.available:
            checked_at = (
                self._last_llm_check
                if self._last_llm_check is not None
                else self.clock()
            )
            next_check = checked_at + self._llm_recheck_seconds()
        elif next_check is not None and next_check <= self.clock():
            next_check = None
        status = {
            "state": state,
            "pid": os.getpid(),
            "started_at": self._started_at,
            "updated_at": datetime.now(UTC).isoformat(),
            "llm": {
                "available": self.gate.available,
                "reason": self.gate.status.reason,
                "last_limit_reason": self._last_limit_reason,
                "last_limit_at": self._timestamp(self._last_limit_at),
                "next_recheck_at": self._timestamp(next_check),
            },
            "resumes": self.resumes,
            "consecutive_failures": self.consecutive_failures,
            "sources": self.ledger.counts(),
            "failed": self.ledger.failures(),
        }
        data = json.dumps(status, ensure_ascii=True, indent=2).encode()
        write_bytes_atomic(self.state_root / STATUS_NAME, data)
